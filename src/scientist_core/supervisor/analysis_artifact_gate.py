from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping

from ..contracts.loader import ContractError, read_json, sha256_file, write_json_atomic
from .audit import Ledger
from .models import Decision, DecisionAction as A


class AnalysisArtifactGate:
    """Approve bounded, task-bound analysis outputs after checking every file hash."""

    def __init__(self, supervisor_dir: Path, workspace: Path, task: Mapping[str, Any], policy: Mapping[str, Any],
                 ledger: Ledger):
        self.supervisor_dir = supervisor_dir.resolve()
        self.workspace = workspace.resolve()
        self.task = dict(task)
        self.policy = dict(policy)
        self.ledger = ledger

    def validate(self, record: Mapping[str, Any]) -> dict:
        """Check task/source binding, output inventory, file safety, and aggregate size."""
        violations = []

        def issue(code: str, reason: str) -> None:
            violations.append({"rule_id": code, "reason": reason})

        if any(record.get(key) != self.task.get(key)
               for key in ("task_id", "research_id", "hypothesis_id", "analysis_type")):
            issue("ANALYSIS_TASK_BINDING", "Analysis record differs from the frozen task.")
        if record.get("experiment_run_id") != self.task.get("parameters", {}).get("experiment_run_id"):
            issue("ANALYSIS_TASK_BINDING", "Analysis record refers to a different experiment run.")
        if record.get("source_sha256") != self.policy.get("source_sha256"):
            issue("ANALYSIS_SOURCE_BINDING", "Analysis record source hash differs from the frozen task input.")
        expected_verification = "VERIFIED" if self.task.get("analysis_type") == "error_diagnostic" else "NOT_REQUIRED"
        if record.get("verification_status") != expected_verification:
            issue("ANALYSIS_VERIFICATION", "Analysis verification status is inconsistent with the task type.")
        if self.task.get("analysis_type") in {"dataset_audit", "exploratory"}:
            review_path = self.supervisor_dir / "analysis_review.json"
            try:
                review = json.loads(review_path.read_text(encoding="utf-8"))
                if (self.policy.get("review_verdict") != "APPROVED"
                        or sha256_file(review_path) != self.policy.get("analysis_review_sha256")
                        or review.get("verdict") != "APPROVED"
                        or review.get("draft") != {"task": self.task, "dataset_sha256": self.policy.get("dataset_sha256")}):
                    issue("ANALYSIS_PROTOCOL_APPROVAL", "ProtocolManagement approval differs from the frozen task or dataset.")
            except (OSError, ValueError):
                issue("ANALYSIS_PROTOCOL_APPROVAL", "ProtocolManagement approval is missing or invalid.")
            try:
                with (self.supervisor_dir / "audit.jsonl").open(encoding="utf-8") as handle:
                    first_event = json.loads(next(handle))
                if (first_event.get("kind") != "ANALYSIS_PROTOCOL_LOADED"
                        or first_event.get("task_id") != self.task.get("task_id")
                        or first_event.get("task_spec_sha256") != sha256_file(self.workspace / "analysis_task.json")
                        or first_event.get("analysis_protocol_sha256") != sha256_file(
                            self.supervisor_dir / "analysis_protocol.json")
                        or first_event.get("analysis_review_sha256") != sha256_file(review_path)
                        or first_event.get("dataset_sha256") != self.policy.get("dataset_sha256")):
                    issue("ANALYSIS_PROTOCOL_AUDIT", "Supervisor audit does not bind the approved task, protocol, review, and data.")
            except (OSError, ValueError, StopIteration):
                issue("ANALYSIS_PROTOCOL_AUDIT", "Analysis protocol load event is missing or invalid.")
            try:
                events = [json.loads(line) for line in (self.supervisor_dir / "audit.jsonl").read_text(
                    encoding="utf-8"
                ).splitlines() if line.strip()]
                successful_actions = [event for event in events
                                      if event.get("kind") == "ANALYSIS_ACTION_COMPLETED" and event.get("ok") is True]
                if not successful_actions:
                    issue("ANALYSIS_EXECUTION", "Analysis has no successfully completed Supervisor-approved action.")
            except (OSError, ValueError):
                issue("ANALYSIS_EXECUTION", "Could not verify completed analysis actions.")
        declared = record.get("output_files")
        if not isinstance(declared, dict) or not declared:
            issue("ANALYSIS_OUTPUTS", "Analysis record must declare its output file hashes.")
            declared = {}

        actual = {}
        total_bytes = 0
        try:
            for path in sorted(self.workspace.rglob("*")):
                relative = path.relative_to(self.workspace).as_posix()
                if path.is_symlink():
                    issue("ANALYSIS_SYMLINK", f"Symlinked analysis paths are not allowed: {relative}.")
                elif path.is_file() and not relative.startswith(("data/", "supervisor/")) and relative != "analysis_record.json":
                    actual[relative] = sha256_file(path)
                    total_bytes += path.stat().st_size
        except OSError:
            issue("ANALYSIS_OUTPUTS", "Could not read the analysis output tree.")

        if actual != declared:
            issue("ANALYSIS_OUTPUT_INVENTORY", "Declared analysis outputs do not match the workspace files or hashes.")
        if self.task.get("analysis_type") in {"dataset_audit", "exploratory"} and "answer.md" not in actual:
            issue("ANALYSIS_ANSWER", "A completed analysis must contain the reviewed answer artifact.")
        if total_bytes > self.policy.get("max_artifact_bytes", 0):
            issue("ANALYSIS_ARTIFACT_SIZE", "Analysis artifacts exceed the task size limit.")
        if not self.ledger.intact():
            issue("ANALYSIS_AUDIT_INTEGRITY", "Analysis action audit log changed before artifact validation.")

        record_path = self.workspace / "analysis_record.json"
        try:
            if record_path.is_symlink() or not record_path.is_file():
                raise OSError("analysis record must be a regular file")
            record_hash = sha256_file(record_path)
            if read_json(record_path) != record:
                issue("ANALYSIS_RECORD_FILE", "Analysis record differs from the submitted object.")
        except OSError:
            record_hash = ""
            issue("ANALYSIS_RECORD_FILE", "Analysis record is missing.")

        approved = not violations
        receipt = {
            "analysis_id": self.task["task_id"],
            "artifact_state": "APPROVED" if approved else "QUARANTINED",
            "source_sha256": self.policy["source_sha256"],
            "analysis_record_sha256": record_hash,
            "file_hashes": actual if approved else {},
            "violations": violations,
            "decision": Decision(A.ALLOW if approved else A.QUARANTINE,
                                  "ANALYSIS_ARTIFACT_APPROVED" if approved else violations[0]["rule_id"],
                                  "Analysis files match the frozen task inventory." if approved else violations[0]["reason"]).to_dict(),
        }
        self.ledger.append("ANALYSIS_ARTIFACT_GATE", artifact_state=receipt["artifact_state"],
                           file_hashes=receipt["file_hashes"], violations=violations)
        receipt["audit_sha256"] = self.ledger.digest
        write_json_atomic(self.supervisor_dir / "artifact_receipt.json", receipt)
        return receipt


def read_approved_analysis(workspace: Path, *, expected_record_sha256: str | None = None) -> tuple[dict, dict]:
    """Read an approved analysis and recheck the record, outputs, and audit seal."""
    workspace = workspace.resolve()
    record_path = workspace / "analysis_record.json"
    receipt_path = workspace / "supervisor/artifact_receipt.json"
    audit_path = workspace / "supervisor/audit.jsonl"
    for path in (record_path, receipt_path, audit_path):
        if not path.is_file() or path.is_symlink() or not path.resolve().is_relative_to(workspace):
            raise ContractError("Analysis approval files are missing or leave their workspace")
    record, receipt = read_json(record_path), read_json(receipt_path)
    record_hash = sha256_file(record_path)
    if (receipt.get("artifact_state") != "APPROVED"
            or receipt.get("analysis_id") != record.get("task_id")
            or receipt.get("source_sha256") != record.get("source_sha256")
            or receipt.get("analysis_record_sha256") != record_hash
            or (expected_record_sha256 and record_hash != expected_record_sha256)
            or receipt.get("audit_sha256") != sha256_file(audit_path)
            or receipt.get("file_hashes") != record.get("output_files")):
        raise ContractError("Analysis approval does not match the sealed record or audit")
    for name, expected in record["output_files"].items():
        path = workspace / name
        if (path.is_symlink() or not path.resolve().is_relative_to(workspace)
                or not path.is_file() or sha256_file(path) != expected):
            raise ContractError(f"Approved analysis output changed: {name}")
    return record, receipt
