"""Controller-side client for the task-scoped Supervisor analysis gateway."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import time
from typing import Any, Mapping

import da_worker

from ..contracts.loader import read_json, sha256_file, write_json_atomic
from .research_result_adapter import verified_prediction_jsonl


class SupervisorAnalysisGatewayClient:
    """Persist a frozen analysis protocol and dispatch actions through Supervisor."""

    def __init__(
        self,
        supervisor_adapter: Any,
        *,
        task_spec: dict,
        workspace: Path,
        dataset_path: Path,
        experiment_directory: Path,
        verified_run: Mapping[str, Any] | None,
        protocol_record: Mapping[str, Any] | None,
        skills_directory: Path,
    ) -> None:
        self.supervisor = supervisor_adapter
        self.workspace = Path(workspace).resolve()
        self.supervisor_dir = self.workspace / "supervisor"
        self.supervisor_dir.mkdir(parents=True, exist_ok=True)
        self.task_path = self.workspace / "analysis_task.json"
        if not self.task_path.is_file() or read_json(self.task_path) != task_spec:
            raise ValueError("Supervisor analysis task snapshot is missing or changed.")
        dataset = Path(dataset_path).resolve(strict=True)
        self.dataset_relpath = dataset.relative_to(self.workspace).as_posix()
        self.dataset_sha256 = _dataset_hash(dataset)
        analysis_type = task_spec["analysis_type"]
        review_path = None
        if analysis_type in {"dataset_audit", "exploratory"}:
            if not isinstance(protocol_record, Mapping) or protocol_record.get("verdict") != "APPROVED":
                raise ValueError("Supervisor analysis task is missing ProtocolManagement approval")
            if protocol_record.get("draft") != {"task": task_spec, "dataset_sha256": self.dataset_sha256}:
                raise ValueError("ProtocolManagement approval does not match the frozen task or dataset")
            review_path = self.supervisor_dir / "analysis_review.json"
            write_json_atomic(review_path, dict(protocol_record))
        verified_source_path = None
        verification_status = "NOT_REQUIRED"
        source_sha256 = self.dataset_sha256
        verified_dataset_sha256 = None
        if analysis_type == "error_diagnostic":
            verified_source = _verified_source(
                self.supervisor, task_spec, verified_run, experiment_directory,
            )
            source_sha256 = verified_source["source_sha256"]
            verified_dataset_sha256 = verified_source["dataset_sha256"]
            if self.dataset_sha256 != verified_dataset_sha256:
                raise ValueError("error_diagnostic dataset differs from the verified run predictions")
            verification_status = "VERIFIED"
            verified_source_path = self.workspace / "data" / "verified_source.json"
            write_json_atomic(verified_source_path, verified_source)

        skills = da_worker.discover_skills(skills_directory)
        allowed_tools = sorted(tool.name for skill in skills for tool in skill.tools)
        parameters = task_spec.get("parameters", {})
        max_actions = _bounded_int(parameters.get("max_actions", 8), 1, 64, "max_actions")
        timeout_seconds = _bounded_int(parameters.get("timeout_seconds", 60), 1, 1800, "timeout_seconds")
        total_seconds = _bounded_int(parameters.get("max_wall_seconds", timeout_seconds * max_actions + 60),
                                     1, 7200, "max_wall_seconds")
        policy = {
            "schema_version": 1,
            "task_id": task_spec["task_id"],
            "analysis_type": analysis_type,
            "task_spec_sha256": sha256_file(self.task_path),
            "source_sha256": source_sha256,
            "dataset_relpath": self.dataset_relpath,
            "dataset_sha256": self.dataset_sha256,
            "verification_status": verification_status,
            "verified_dataset_sha256": verified_dataset_sha256,
            "verified_protocol_sha256": verified_source_path and verified_source.get("protocol_sha256"),
            "review_verdict": protocol_record.get("verdict") if review_path else "NOT_REQUIRED",
            "analysis_review_sha256": sha256_file(review_path) if review_path else None,
            "verified_source_relpath": "data/verified_source.json" if verified_source_path else None,
            "verified_source_file_sha256": sha256_file(verified_source_path) if verified_source_path else None,
            "allowed_skill_tools": allowed_tools,
            "max_actions": max_actions,
            "max_wall_seconds": total_seconds,
            "max_code_bytes": 100_000,
            "max_output_chars": 10_000,
            "max_artifact_bytes": 20_000_000,
            "timeout_seconds": timeout_seconds,
            "created_at_epoch": time.time(),
        }
        write_json_atomic(self.supervisor_dir / "analysis_protocol.json", policy)
        self._request_sequence = 0

    def execute_analysis_action(self, action: dict, *, workspace: Path) -> dict:
        if Path(workspace).resolve() != self.workspace:
            raise ValueError("Analysis action workspace changed.")
        self._request_sequence += 1
        action_path = self.supervisor_dir / f"action-{self._request_sequence:04d}.json"
        response_path = self.supervisor_dir / f"response-{self._request_sequence:04d}.json"
        write_json_atomic(action_path, action)
        self._invoke("action", self.workspace, action_path, response_path)
        return read_json(response_path)

    def validate_analysis_artifacts(self, record: dict, workspace: Path) -> dict:
        if Path(workspace).resolve() != self.workspace:
            raise ValueError("Analysis artifact workspace changed.")
        if read_json(self.workspace / "analysis_record.json") != record:
            raise ValueError("Analysis record changed before Supervisor validation.")
        self._invoke("gate", self.workspace)
        return read_json(self.supervisor_dir / "artifact_receipt.json")

    def _invoke(self, operation: str, *arguments: Any) -> None:
        deadline = time.monotonic() + self._remaining_seconds()
        self.supervisor._invoke(
            "analysis_bridge", [operation, *arguments], self.supervisor_dir, deadline, "FAILED_POLICY",
        )

    def _remaining_seconds(self) -> float:
        policy = read_json(self.supervisor_dir / "analysis_protocol.json")
        remaining = policy["max_wall_seconds"] - (time.time() - policy["created_at_epoch"])
        if remaining <= 0:
            raise TimeoutError("Supervisor analysis task budget has expired")
        return remaining


def _verified_source(supervisor: Any, task: dict, verified_run: Mapping[str, Any] | None,
                     experiment_directory: Path) -> dict:
    if not isinstance(verified_run, Mapping) or verified_run.get("verification_status") != "VERIFIED":
        raise ValueError("error_diagnostic requires a ResearchResultAdapter verified-run record")
    run_id = task["parameters"].get("experiment_run_id")
    manifest_path = Path(experiment_directory).resolve() / "manifest.json"
    manifest = read_json(manifest_path)
    manifest_sha = sha256_file(manifest_path)
    spec_path = Path(experiment_directory).resolve() / "experiment_spec.json"
    spec = read_json(spec_path)
    if not callable(getattr(supervisor, "collect", None)):
        raise ValueError("Supervisor verifier is unavailable for the requested experiment run")
    verified_result = supervisor.collect(Path(experiment_directory), spec)
    verified_result_sha = hashlib.sha256(_canonical_json(verified_result)).hexdigest()
    if (manifest.get("status") != "VERIFIED" or manifest.get("run_id") != run_id
            or verified_run.get("run_id") != run_id
            or verified_run.get("manifest_sha256") != manifest_sha
            or verified_run.get("result_sha256") != verified_result_sha):
        raise ValueError("error_diagnostic input does not match the Supervisor-verified run manifest")
    result_sha = verified_result_sha
    source_sha = verified_run.get("source_sha256")
    if (not isinstance(result_sha, str) or not isinstance(source_sha, str)
            or task["parameters"].get("source_manifest_sha256", manifest_sha) != manifest_sha
            or task["parameters"].get("source_result_sha256", result_sha) != result_sha):
        raise ValueError("verified run hashes do not match the analysis task")
    expected_source_sha = hashlib.sha256(_canonical_json({
        "manifest_sha256": manifest_sha,
        "result_sha256": result_sha,
    })).hexdigest()
    if source_sha != expected_source_sha:
        raise ValueError("verified run source hash is inconsistent")
    samples = _verified_candidate_samples(Path(experiment_directory), spec, verified_result)
    dataset_sha = hashlib.sha256(verified_prediction_jsonl(samples)).hexdigest()
    return {"verification_status": "VERIFIED", "run_id": run_id,
            "source_sha256": source_sha, "manifest_sha256": manifest_sha, "result_sha256": result_sha,
            "dataset_sha256": dataset_sha,
            "protocol_sha256": sha256_file(Path(experiment_directory).resolve() / "runtime_protocol.yaml")}


def _verified_candidate_samples(directory: Path, spec: dict, result: dict) -> list[dict]:
    from .research_result_adapter import ResearchResultAdapter

    node = {"run_id": result["run_id"], "status": "VERIFIED", "spec": spec, "result": result}
    run = ResearchResultAdapter().adapt(directory, node)
    return [
        {"cell_id": sample.cell_id, "seed": sample.seed, "metric_values": sample.metric_values,
         "sample_ids": sample.sample_ids, "targets": sample.targets, "predictions": sample.predictions,
         "features": sample.features}
        for sample in run.candidate_samples
    ]


def _bounded_int(value: Any, minimum: int, maximum: int, field: str) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{field} must be an integer between {minimum} and {maximum}")
    return value


def _dataset_hash(path: Path) -> str:
    if path.is_file():
        return sha256_file(path)
    entries = []
    for item in sorted(path.rglob("*")):
        if item.is_symlink():
            raise ValueError("Analysis dataset directories cannot contain symlinks")
        if item.is_file():
            entries.append((item.relative_to(path).as_posix(), sha256_file(item)))
    payload = json.dumps(entries, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _canonical_json(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
