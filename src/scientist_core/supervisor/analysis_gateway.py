from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
import time
from typing import Any, Callable, Mapping

from ..contracts.loader import sha256_file
from .analysis_artifact_gate import AnalysisArtifactGate
from .audit import Ledger
from .models import Decision, DecisionAction as A


class AnalysisToolGateway:
    """Policy-check each da-worker action and send approved work to a bounded executor."""

    def __init__(self, workspace: Path, executor: Callable[[dict, Path, dict], Mapping[str, Any]]):
        self.workspace = Path(workspace).resolve()
        self.supervisor_dir = self.workspace / "supervisor"
        self.task_path = self.workspace / "analysis_task.json"
        self.policy_path = self.supervisor_dir / "analysis_protocol.json"
        if not callable(executor):
            raise ValueError("analysis executor must be callable")
        self.executor = executor
        self.task = self._read_object(self.task_path)
        self.policy = self._read_object(self.policy_path)
        self.policy_sha256 = sha256_file(self.policy_path)
        self._verify_bindings()
        self.ledger = Ledger(self.supervisor_dir, resume=(self.supervisor_dir / "audit.jsonl").exists())
        binding = {
            "task_id": self.task["task_id"], "task_spec_sha256": sha256_file(self.task_path),
            "analysis_protocol_sha256": self.policy_sha256,
            "analysis_review_sha256": self.policy.get("analysis_review_sha256"),
            "dataset_sha256": self.policy["dataset_sha256"],
        }
        if self.ledger.sequence == 0:
            self.ledger.append("ANALYSIS_PROTOCOL_LOADED", **binding)
        else:
            first_event = _events(self.ledger.path)[0]
            if first_event.get("kind") != "ANALYSIS_PROTOCOL_LOADED" or any(
                first_event.get(key) != value for key, value in binding.items()
            ):
                raise ValueError("Analysis policy differs from the original audit binding.")

    def execute_analysis_action(self, action: Mapping[str, Any], *, workspace: Path) -> dict:
        """Authorize, execute, and audit one validated Python or registered Skill action."""
        if Path(workspace).resolve() != self.workspace:
            return self._denied("ANALYSIS_WORKSPACE", "The action workspace differs from the frozen task workspace.")
        action_payload = _json_copy(action)
        digest = hashlib.sha256(_canonical_json(action_payload)).hexdigest()
        decision, details = self._precheck(action_payload)
        event_id = f"analysis_action_{self.ledger.sequence + 1:04d}"
        self.ledger.append("ANALYSIS_PRECHECK", event_id=event_id, action_type=details["action_type"],
                           action_sha256=digest, decision=decision.to_dict())
        if decision.action != A.ALLOW:
            return {"ok": False, "exit_code": None, "stdout": "", "stderr": decision.reason,
                    "timed_out": False, "artifact_dir": str(self.workspace / "executions")}
        if not self.ledger.intact():
            decision = Decision(A.DENY, "ANALYSIS_AUDIT_INTEGRITY", "Analysis audit log integrity check failed.")
            return {"ok": False, "exit_code": None, "stdout": "", "stderr": decision.reason,
                    "timed_out": False, "artifact_dir": str(self.workspace / "executions")}

        try:
            result = dict(self.executor(action_payload, self.workspace, self.policy))
            normalized = self._postcheck(result)
        except Exception as error:
            normalized = {"ok": False, "exit_code": None, "stdout": "",
                          "stderr": f"Analysis executor failed: {type(error).__name__}",
                          "timed_out": False, "artifact_dir": str(self.workspace / "executions")}
        self.ledger.append("ANALYSIS_ACTION_COMPLETED", event_id=event_id,
                           action_type=details["action_type"], action_sha256=digest,
                           exit_code=normalized["exit_code"], ok=normalized["ok"],
                           timed_out=normalized["timed_out"],
                           output_sha256=hashlib.sha256(normalized["stdout"].encode("utf-8")).hexdigest())
        return normalized

    def validate_analysis_artifacts(self, record: Mapping[str, Any], workspace: Path) -> dict:
        """Send the complete record and output tree through the Supervisor ArtifactGate."""
        if Path(workspace).resolve() != self.workspace:
            raise ValueError("Artifact workspace differs from the frozen analysis task.")
        self._verify_bindings()
        if not self.ledger.intact():
            raise ValueError("Analysis action audit log integrity check failed.")
        gate = AnalysisArtifactGate(self.supervisor_dir, self.workspace, self.task, self.policy, self.ledger)
        return gate.validate(_json_copy(record))

    def _precheck(self, action: dict) -> tuple[Decision, dict]:
        action_type = action.get("action") if isinstance(action, dict) else None
        details = {"action_type": action_type if isinstance(action_type, str) else "invalid"}
        try:
            self._verify_bindings()
        except (OSError, TypeError, ValueError, KeyError) as error:
            return Decision(A.DENY, "ANALYSIS_PROTOCOL_INTEGRITY", str(error)), details
        requests = sum(1 for event in _events(self.ledger.path) if event.get("kind") == "ANALYSIS_PRECHECK")
        started = sum(1 for event in _events(self.ledger.path) if event.get("kind") == "ANALYSIS_PRECHECK"
                      and event.get("decision", {}).get("action") == A.ALLOW.value)
        if time.time() - self.policy["created_at_epoch"] > self.policy["max_wall_seconds"]:
            return Decision(A.DENY, "ANALYSIS_TIME_BUDGET", "Analysis task wall-clock budget has expired."), details
        if requests >= self.policy["max_actions"] * 3:
            return Decision(A.DENY, "ANALYSIS_REQUEST_BUDGET", "Analysis action request limit is exhausted."), details
        if started >= self.policy["max_actions"]:
            return Decision(A.DENY, "ANALYSIS_ACTION_BUDGET", "Analysis action budget is exhausted."), details
        if action_type == "run_python":
            if (set(action) != {"plan", "action", "code"} or not _nonempty(action.get("plan"))
                    or not isinstance(action.get("code"), str) or not action["code"].strip()
                    or len(action["code"].encode("utf-8")) > self.policy["max_code_bytes"]):
                return Decision(A.DENY, "ANALYSIS_ACTION_SCHEMA", "Python action is malformed or exceeds its source limit."), details
        elif action_type == "run_skill":
            if (set(action) != {"plan", "action", "tool", "arguments"} or not _nonempty(action.get("plan"))
                    or action.get("tool") not in self.policy["allowed_skill_tools"]
                    or not isinstance(action.get("arguments"), dict)):
                return Decision(A.DENY, "ANALYSIS_SKILL_NOT_ALLOWED", "Skill action is malformed or not registered for this task."), details
        else:
            return Decision(A.DENY, "ANALYSIS_ACTION_NOT_ALLOWED", "Only run_python and registered run_skill actions are allowed."), details
        try:
            self._verify_input()
        except (OSError, TypeError, ValueError, KeyError) as error:
            return Decision(A.DENY, "ANALYSIS_INPUT_INTEGRITY", str(error)), details
        return Decision(A.ALLOW, "ANALYSIS_ACTION_ALLOWED", "Action is within the frozen analysis policy."), details

    def _verify_bindings(self) -> None:
        if self._sha(self.policy_path) != self.policy_sha256:
            raise ValueError("Analysis protocol snapshot changed.")
        if self._sha(self.task_path) != self.policy.get("task_spec_sha256"):
            raise ValueError("Frozen analysis task changed.")
        if self.policy.get("task_id") != self.task.get("task_id"):
            raise ValueError("Analysis protocol task ID does not match the frozen task.")
        if self.policy.get("analysis_type") != self.task.get("analysis_type"):
            raise ValueError("Analysis protocol type does not match the frozen task.")
        dataset = self._input_path()
        if _hash_input(dataset) != self.policy.get("dataset_sha256"):
            raise ValueError("Frozen analysis dataset changed.")
        _validate_policy(self.policy)
        if self.task.get("analysis_type") in {"dataset_audit", "exploratory"}:
            review_path = self.supervisor_dir / "analysis_review.json"
            if (self.policy.get("review_verdict") != "APPROVED" or not review_path.is_file()
                    or sha256_file(review_path) != self.policy.get("analysis_review_sha256")):
                raise ValueError("Analysis task has no intact ProtocolManagement approval.")
            review = self._read_object(review_path)
            if (review.get("verdict") != "APPROVED"
                    or review.get("draft") != {"task": self.task, "dataset_sha256": self.policy["dataset_sha256"]}):
                raise ValueError("ProtocolManagement approval differs from the frozen task and dataset.")
            parameters = self.task.get("parameters", {})
            if (self.policy.get("max_actions", 0) > parameters.get("max_actions", 8)
                    or self.policy.get("timeout_seconds", 0) > parameters.get("timeout_seconds", 60)
                    or self.policy.get("max_wall_seconds", 0) > parameters.get("max_wall_seconds", 7200)):
                raise ValueError("Analysis execution limits exceed ProtocolManagement approval.")
        elif (self.policy.get("review_verdict") != "NOT_REQUIRED"
              or self.policy.get("analysis_review_sha256") is not None):
            raise ValueError("ErrorAnalysis must not accept an unrelated generative-analysis approval.")
        if self.task.get("analysis_type") == "error_diagnostic":
            if (self.task.get("parameters", {}).get("experiment_run_id") is None
                    or self.policy.get("verification_status") != "VERIFIED"):
                raise ValueError("Error diagnostics require a Supervisor-verified experiment run.")
            relative = Path(self.policy["verified_source_relpath"])
            if relative.is_absolute() or ".." in relative.parts:
                raise ValueError("Verified run source path must stay inside the task workspace.")
            source_path = self.workspace / relative
            if sha256_file(source_path) != self.policy["verified_source_file_sha256"]:
                raise ValueError("Supervisor-verified source snapshot changed.")
            verified_source = self._read_object(source_path)
            if (verified_source.get("verification_status") != "VERIFIED"
                    or verified_source.get("run_id") != self.task["parameters"]["experiment_run_id"]
                    or verified_source.get("source_sha256") != self.policy["source_sha256"]
                    or verified_source.get("dataset_sha256") != self.policy.get("verified_dataset_sha256")
                    or verified_source.get("dataset_sha256") != self.policy.get("dataset_sha256")
                    or verified_source.get("protocol_sha256") != self.policy.get("verified_protocol_sha256")):
                raise ValueError("Analysis task is not bound to the requested verified experiment run.")
        elif self.policy.get("verification_status") != "NOT_REQUIRED":
            raise ValueError("Dataset audit and exploratory tasks do not accept forged run verification state.")
        elif self.policy.get("source_sha256") != self.policy.get("dataset_sha256"):
            raise ValueError("Analysis task source hash does not match its prepared dataset.")

    def _verify_input(self) -> None:
        dataset = self._input_path()
        if _hash_input(dataset) != self.policy["dataset_sha256"]:
            raise ValueError("Analysis dataset changed after task preparation.")

    def _input_path(self) -> Path:
        relative = Path(self.policy["dataset_relpath"])
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError("Analysis dataset path must stay within the task workspace.")
        path = self.workspace / relative
        if path.is_symlink() or not path.exists() or not (path.is_file() or path.is_dir()):
            raise ValueError("Analysis dataset is missing or unsafe.")
        resolved = path.resolve()
        if not resolved.is_relative_to(self.workspace / "data"):
            raise ValueError("Analysis dataset leaves its frozen data directory.")
        return resolved

    @staticmethod
    def _read_object(path: Path) -> dict:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError(f"Expected JSON object in {path.name}.")
        return data

    @staticmethod
    def _sha(path: Path) -> str:
        return sha256_file(path)

    def _postcheck(self, result: dict) -> dict:
        if (type(result.get("ok")) is not bool or result.get("exit_code") is not None
                and type(result["exit_code"]) is not int or type(result.get("timed_out")) is not bool
                or not isinstance(result.get("stdout"), str) or not isinstance(result.get("stderr"), str)):
            raise ValueError("Analysis executor result is malformed.")
        output_limit = self.policy["max_output_chars"]
        if len(result["stdout"]) > output_limit or len(result["stderr"]) > output_limit:
            raise ValueError("Analysis executor output exceeds its character limit.")
        artifact_dir = Path(result.get("artifact_dir", self.workspace / "executions")).resolve()
        if not artifact_dir.is_relative_to(self.workspace):
            raise ValueError("Analysis execution artifacts left the task workspace.")
        return {"ok": result["ok"], "exit_code": result["exit_code"],
                "stdout": result["stdout"], "stderr": result["stderr"],
                "timed_out": result["timed_out"], "artifact_dir": str(artifact_dir)}

    def _denied(self, rule_id: str, reason: str) -> dict:
        decision = Decision(A.DENY, rule_id, reason)
        self.ledger.append("ANALYSIS_PRECHECK", action_type="invalid", decision=decision.to_dict())
        return {"ok": False, "exit_code": None, "stdout": "", "stderr": reason,
                "timed_out": False, "artifact_dir": str(self.workspace / "executions")}


def _events(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _nonempty(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _canonical_json(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _json_copy(value: Mapping[str, Any]) -> dict:
    return json.loads(json.dumps(value, allow_nan=False))


def _hash_input(path: Path) -> str:
    if path.is_file():
        return sha256_file(path)
    entries = []
    for item in sorted(path.rglob("*")):
        if item.is_symlink():
            raise ValueError("Analysis input directories must not contain symlinks.")
        if item.is_file():
            entries.append((item.relative_to(path).as_posix(), sha256_file(item)))
    return hashlib.sha256(json.dumps(entries, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()


def _validate_policy(policy: dict) -> None:
    if policy.get("schema_version") != 1:
        raise ValueError("Unsupported analysis protocol version.")
    for key, minimum, maximum in (
        ("max_actions", 1, 128), ("max_wall_seconds", 1, 7200),
        ("max_code_bytes", 1, 500_000), ("max_output_chars", 1, 100_000),
        ("max_artifact_bytes", 1, 100_000_000),
    ):
        value = policy.get(key)
        if type(value) is not int or not minimum <= value <= maximum:
            raise ValueError(f"Analysis protocol {key} is outside its supported limit.")
    if type(policy.get("created_at_epoch")) not in (int, float) or not math.isfinite(policy["created_at_epoch"]):
        raise ValueError("Analysis protocol creation time is invalid.")
    if not isinstance(policy.get("allowed_skill_tools"), list) or not all(
        isinstance(name, str) and name for name in policy["allowed_skill_tools"]
    ):
        raise ValueError("Analysis protocol skill allowlist is invalid.")
    if policy.get("verification_status") not in {"VERIFIED", "NOT_REQUIRED"}:
        raise ValueError("Analysis protocol verification status is invalid.")
