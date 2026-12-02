"""Public contracts shared by the da-worker framework."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, ClassVar, Dict, Mapping, Optional, TypeAlias


class ContractError(ValueError):
    """Raised when a public contract is malformed."""


class RunStatus(str, Enum):
    """Terminal status of one worker run."""

    COMPLETED = "completed"
    FAILED = "failed"


def _required_text(value: Any, field_name: str) -> str:
    if not isinstance(value, str):
        raise ContractError(f"{field_name} must be a string")
    cleaned = value.strip()
    if not cleaned:
        raise ContractError(f"{field_name} must not be empty")
    return cleaned


def _optional_text(value: Any, field_name: str) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ContractError(f"{field_name} must be a string or null")
    return value


def _path(value: Any, field_name: str) -> Path:
    if isinstance(value, Path):
        return value
    if isinstance(value, str) and value.strip():
        return Path(value)
    raise ContractError(f"{field_name} must be a non-empty path")


def _optional_path(value: Any, field_name: str) -> Optional[Path]:
    if value is None:
        return None
    return _path(value, field_name)


def _positive_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ContractError(f"{field_name} must be an integer greater than zero")
    return value


def _nonnegative_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ContractError(f"{field_name} must be a non-negative integer")
    return value


def _positive_float(value: Any, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ContractError(f"{field_name} must be a positive finite number")
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise ContractError(f"{field_name} must be a positive finite number")
    return number


def _mapping(value: Any, field_name: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ContractError(f"{field_name} must be an object")
    return value


def _reject_unknown_fields(
    payload: Mapping[str, Any], allowed: set[str], field_name: str
) -> None:
    unknown = sorted(set(payload) - allowed)
    if unknown:
        joined = ", ".join(unknown)
        raise ContractError(f"{field_name} has unsupported field(s): {joined}")


@dataclass(frozen=True, slots=True)
class RunRequest:
    """Immutable input for one worker attempt."""

    question: str
    dataset: Path | str
    workspace: Path | str
    skills_dir: Path | str = Path("skills")
    iteration: int = 1
    max_actions: int = 8
    timeout_seconds: float = 60.0

    def __post_init__(self) -> None:
        object.__setattr__(self, "question", _required_text(self.question, "question"))
        object.__setattr__(self, "dataset", _path(self.dataset, "dataset"))
        object.__setattr__(self, "workspace", _path(self.workspace, "workspace"))
        object.__setattr__(
            self, "skills_dir", _path(self.skills_dir, "skills_dir")
        )
        object.__setattr__(
            self, "iteration", _positive_int(self.iteration, "iteration")
        )
        object.__setattr__(
            self, "max_actions", _positive_int(self.max_actions, "max_actions")
        )
        object.__setattr__(
            self,
            "timeout_seconds",
            _positive_float(self.timeout_seconds, "timeout_seconds"),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "question": self.question,
            "dataset": str(self.dataset),
            "workspace": str(self.workspace),
            "skills_dir": str(self.skills_dir),
            "iteration": self.iteration,
            "max_actions": self.max_actions,
            "timeout_seconds": self.timeout_seconds,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "RunRequest":
        data = _mapping(payload, "run request")
        allowed = {
            "question",
            "dataset",
            "workspace",
            "skills_dir",
            "iteration",
            "max_actions",
            "timeout_seconds",
        }
        _reject_unknown_fields(data, allowed, "run request")
        missing = sorted({"question", "dataset", "workspace"} - set(data))
        if missing:
            raise ContractError(
                f"run request is missing required field(s): {', '.join(missing)}"
            )
        return cls(
            question=data["question"],
            dataset=data["dataset"],
            workspace=data["workspace"],
            skills_dir=data.get("skills_dir", Path("skills")),
            iteration=data.get("iteration", 1),
            max_actions=data.get("max_actions", 8),
            timeout_seconds=data.get("timeout_seconds", 60.0),
        )


@dataclass(frozen=True, slots=True)
class RunPythonAction:
    """Ask the executor to run generated Python in the workspace."""

    plan: str
    code: str
    action_type: ClassVar[str] = "run_python"

    def __post_init__(self) -> None:
        object.__setattr__(self, "plan", _required_text(self.plan, "plan"))
        object.__setattr__(self, "code", _required_text(self.code, "code"))

    def to_dict(self) -> Dict[str, Any]:
        return {"plan": self.plan, "action": self.action_type, "code": self.code}


@dataclass(frozen=True, slots=True)
class RunSkillAction:
    """Ask the executor to invoke a declared skill script."""

    plan: str
    tool: str
    arguments: Mapping[str, Any] = field(default_factory=dict)
    action_type: ClassVar[str] = "run_skill"

    def __post_init__(self) -> None:
        object.__setattr__(self, "plan", _required_text(self.plan, "plan"))
        object.__setattr__(self, "tool", _required_text(self.tool, "tool"))
        arguments = _mapping(self.arguments, "arguments")
        if any(not isinstance(key, str) for key in arguments):
            raise ContractError("arguments keys must be strings")
        object.__setattr__(self, "arguments", dict(arguments))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "plan": self.plan,
            "action": self.action_type,
            "tool": self.tool,
            "arguments": dict(self.arguments),
        }


@dataclass(frozen=True, slots=True)
class AnswerAction:
    """Ask the orchestrator to finalize a candidate answer."""

    plan: str
    answer: str
    action_type: ClassVar[str] = "answer"

    def __post_init__(self) -> None:
        object.__setattr__(self, "plan", _required_text(self.plan, "plan"))
        object.__setattr__(self, "answer", _required_text(self.answer, "answer"))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "plan": self.plan,
            "action": self.action_type,
            "answer": self.answer,
        }


Action: TypeAlias = RunPythonAction | RunSkillAction | AnswerAction


def parse_action(value: str | Mapping[str, Any]) -> Action:
    """Parse and validate one structured generator action."""

    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ContractError(f"action is not valid JSON: {exc.msg}") from exc
        payload = _mapping(decoded, "action")
    else:
        payload = _mapping(value, "action")

    action_type = payload.get("action")
    if not isinstance(action_type, str) or not action_type.strip():
        raise ContractError("action must contain a non-empty action field")
    action_type = action_type.strip()
    _required_text(payload.get("plan"), "plan")

    if action_type == RunPythonAction.action_type:
        _reject_unknown_fields(payload, {"plan", "action", "code"}, "run_python")
        if "code" not in payload:
            raise ContractError("run_python action is missing code")
        return RunPythonAction(plan=payload["plan"], code=payload["code"])

    if action_type == RunSkillAction.action_type:
        _reject_unknown_fields(
            payload, {"plan", "action", "tool", "arguments"}, "run_skill"
        )
        if "tool" not in payload:
            raise ContractError("run_skill action is missing tool")
        return RunSkillAction(
            plan=payload["plan"],
            tool=payload["tool"],
            arguments=payload.get("arguments", {}),
        )

    if action_type == AnswerAction.action_type:
        _reject_unknown_fields(payload, {"plan", "action", "answer"}, "answer")
        if "answer" not in payload:
            raise ContractError("answer action is missing answer")
        return AnswerAction(plan=payload["plan"], answer=payload["answer"])

    raise ContractError(f"unknown action: {action_type}")


@dataclass(frozen=True, slots=True)
class ExecutionResult:
    """Result of one executor invocation."""

    ok: bool
    exit_code: Optional[int]
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    artifact_dir: Optional[Path | str] = None

    def __post_init__(self) -> None:
        if not isinstance(self.ok, bool):
            raise ContractError("ok must be a boolean")
        if self.exit_code is not None and (
            isinstance(self.exit_code, bool) or not isinstance(self.exit_code, int)
        ):
            raise ContractError("exit_code must be an integer or null")
        if not isinstance(self.stdout, str) or not isinstance(self.stderr, str):
            raise ContractError("stdout and stderr must be strings")
        if not isinstance(self.timed_out, bool):
            raise ContractError("timed_out must be a boolean")
        object.__setattr__(
            self,
            "artifact_dir",
            _optional_path(self.artifact_dir, "artifact_dir"),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "exit_code": self.exit_code,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "timed_out": self.timed_out,
            "artifact_dir": str(self.artifact_dir) if self.artifact_dir else None,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "ExecutionResult":
        data = _mapping(payload, "execution result")
        allowed = {
            "ok",
            "exit_code",
            "stdout",
            "stderr",
            "timed_out",
            "artifact_dir",
        }
        _reject_unknown_fields(data, allowed, "execution result")
        missing = sorted({"ok", "exit_code"} - set(data))
        if missing:
            raise ContractError(
                f"execution result is missing required field(s): {', '.join(missing)}"
            )
        return cls(
            ok=data["ok"],
            exit_code=data["exit_code"],
            stdout=data.get("stdout", ""),
            stderr=data.get("stderr", ""),
            timed_out=data.get("timed_out", False),
            artifact_dir=data.get("artifact_dir"),
        )


@dataclass(frozen=True, slots=True)
class ReviewResult:
    """Reviewer decision for one candidate answer."""

    accepted: bool
    feedback: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.accepted, bool):
            raise ContractError("accepted must be a boolean")
        if not isinstance(self.feedback, str):
            raise ContractError("feedback must be a string")

    def to_dict(self) -> Dict[str, Any]:
        return {"accepted": self.accepted, "feedback": self.feedback}

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "ReviewResult":
        data = _mapping(payload, "review result")
        _reject_unknown_fields(data, {"accepted", "feedback"}, "review result")
        if "accepted" not in data:
            raise ContractError("review result is missing accepted")
        return cls(accepted=data["accepted"], feedback=data.get("feedback", ""))


@dataclass(frozen=True, slots=True)
class RunResult:
    """Terminal result returned by the worker API."""

    status: RunStatus | str
    workspace: Path | str
    answer_path: Optional[Path | str] = None
    action_count: int = 0
    iteration: int = 1
    review: Optional[ReviewResult] = None
    error: Optional[str] = None

    def __post_init__(self) -> None:
        try:
            status = RunStatus(self.status)
        except ValueError as exc:
            raise ContractError(f"unknown run status: {self.status}") from exc
        object.__setattr__(self, "status", status)
        object.__setattr__(self, "workspace", _path(self.workspace, "workspace"))
        object.__setattr__(
            self, "answer_path", _optional_path(self.answer_path, "answer_path")
        )
        object.__setattr__(
            self,
            "action_count",
            _nonnegative_int(self.action_count, "action_count"),
        )
        object.__setattr__(
            self, "iteration", _positive_int(self.iteration, "iteration")
        )
        if self.review is not None and not isinstance(self.review, ReviewResult):
            raise ContractError("review must be a ReviewResult or null")
        object.__setattr__(self, "error", _optional_text(self.error, "error"))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "status": self.status.value,
            "workspace": str(self.workspace),
            "answer_path": str(self.answer_path) if self.answer_path else None,
            "action_count": self.action_count,
            "iteration": self.iteration,
            "review": self.review.to_dict() if self.review else None,
            "error": self.error,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "RunResult":
        data = _mapping(payload, "run result")
        allowed = {
            "status",
            "workspace",
            "answer_path",
            "action_count",
            "iteration",
            "review",
            "error",
        }
        _reject_unknown_fields(data, allowed, "run result")
        missing = sorted({"status", "workspace"} - set(data))
        if missing:
            raise ContractError(
                f"run result is missing required field(s): {', '.join(missing)}"
            )
        review = data.get("review")
        return cls(
            status=data["status"],
            workspace=data["workspace"],
            answer_path=data.get("answer_path"),
            action_count=data.get("action_count", 0),
            iteration=data.get("iteration", 1),
            review=(
                ReviewResult.from_dict(review) if review is not None else None
            ),
            error=data.get("error"),
        )
