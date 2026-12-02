"""One-attempt generator and executor orchestration."""

from __future__ import annotations

import json
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from .contracts import (
    AnswerAction,
    ExecutionResult,
    RunPythonAction,
    RunRequest,
    RunSkillAction,
)
from .executor import PythonExecutor, SkillExecutor
from .generator import ActionFormatError, GeneratorError
from .protocols import Executor, Generator
from .skill_registry import SkillRegistry
from .workspace import PreparedWorkspace

_RAW_RESPONSE_LIMIT = 4000


class LoopError(RuntimeError):
    """Raised when the loop cannot read or persist its run state."""


class DispatchingExecutor:
    """Route validated actions to their concrete executors."""

    def __init__(
        self,
        python_executor: PythonExecutor,
        skill_executor: SkillExecutor,
    ) -> None:
        if not callable(getattr(python_executor, "execute", None)):
            raise LoopError("python_executor must provide execute")
        if not callable(getattr(skill_executor, "execute", None)):
            raise LoopError("skill_executor must provide execute")
        self._python_executor = python_executor
        self._skill_executor = skill_executor

    def execute(
        self, action: RunPythonAction | RunSkillAction, *, workspace: Path
    ) -> ExecutionResult:
        """Dispatch Python and skill actions to their respective executors."""

        if isinstance(action, RunPythonAction):
            return self._python_executor.execute(action, workspace=workspace)
        if isinstance(action, RunSkillAction):
            return self._skill_executor.execute(action, workspace=workspace)
        raise LoopError("dispatcher received a non-executable action")


class LoopStatus(str, Enum):
    """Terminal state of one generator/executor attempt."""

    ANSWER_READY = "answer_ready"
    ACTION_LIMIT = "action_limit"
    GENERATOR_FAILED = "generator_failed"


@dataclass(frozen=True, slots=True)
class LoopResult:
    """Candidate answer or terminal failure from one loop attempt."""

    status: LoopStatus | str
    history: tuple[Mapping[str, Any], ...]
    action_count: int
    answer: Optional[AnswerAction] = None
    error: Optional[str] = None

    def __post_init__(self) -> None:
        try:
            status = LoopStatus(self.status)
        except ValueError as exc:
            raise LoopError(f"unknown loop status: {self.status}") from exc
        if isinstance(self.history, (str, bytes)) or not isinstance(
            self.history, Sequence
        ):
            raise LoopError("history must be a sequence")
        history = tuple(self.history)
        if any(not isinstance(entry, Mapping) for entry in history):
            raise LoopError("history entries must be objects")
        if (
            isinstance(self.action_count, bool)
            or not isinstance(self.action_count, int)
            or self.action_count < 0
        ):
            raise LoopError("action_count must be a non-negative integer")
        if self.answer is not None and not isinstance(self.answer, AnswerAction):
            raise LoopError("answer must be an AnswerAction or null")
        if status is LoopStatus.ANSWER_READY and self.answer is None:
            raise LoopError("ANSWER_READY requires a candidate answer")
        if self.error is not None and not isinstance(self.error, str):
            raise LoopError("error must be a string or null")

        object.__setattr__(self, "status", status)
        object.__setattr__(self, "history", tuple(dict(item) for item in history))

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "history": [dict(item) for item in self.history],
            "action_count": self.action_count,
            "answer": self.answer.to_dict() if self.answer else None,
            "error": self.error,
        }


class GeneratorLoop:
    """Run one generator/executor attempt until an answer or action limit."""

    def __init__(self, generator: Generator, executor: Executor) -> None:
        if not callable(getattr(generator, "next_action", None)):
            raise LoopError("generator must provide next_action")
        if not callable(getattr(executor, "execute", None)):
            raise LoopError("executor must provide execute")
        self._generator = generator
        self._executor = executor

    def run(
        self,
        request: RunRequest,
        prepared: PreparedWorkspace,
        skills: SkillRegistry,
    ) -> LoopResult:
        """Execute one complete attempt and persist each event as JSONL."""

        if not isinstance(request, RunRequest):
            raise LoopError("request must be a RunRequest")
        if not isinstance(prepared, PreparedWorkspace):
            raise LoopError("prepared must be a PreparedWorkspace")
        if not isinstance(skills, SkillRegistry):
            raise LoopError("skills must be a SkillRegistry")
        history_path = _history_path(prepared)
        try:
            history_path.write_text("", encoding="utf-8")
        except OSError as exc:
            raise LoopError("could not reset run history") from exc

        history: list[Mapping[str, Any]] = []
        action_count = 0
        while action_count < request.max_actions:
            action_count += 1
            try:
                action = self._generator.next_action(
                    request=request,
                    prepared=prepared,
                    skills=skills,
                    history=tuple(history),
                )
            except ActionFormatError as exc:
                event = {
                    "index": action_count,
                    "kind": "invalid_action",
                    "error": str(exc),
                    "response": _bounded_text(
                        exc.raw_content, _RAW_RESPONSE_LIMIT
                    ),
                }
                _append_history(history, history_path, event)
                continue
            except GeneratorError as exc:
                event = {
                    "index": action_count,
                    "kind": "generator_error",
                    "error": str(exc),
                }
                _append_history(history, history_path, event)
                return LoopResult(
                    status=LoopStatus.GENERATOR_FAILED,
                    history=tuple(history),
                    action_count=action_count,
                    error=str(exc),
                )

            if not isinstance(
                action, (RunPythonAction, RunSkillAction, AnswerAction)
            ):
                event = {
                    "index": action_count,
                    "kind": "invalid_action",
                    "error": "generator returned an unsupported action type",
                    "response": "",
                }
                _append_history(history, history_path, event)
                continue

            if isinstance(action, AnswerAction):
                event = {
                    "index": action_count,
                    "kind": "answer",
                    "action": action.to_dict(),
                }
                _append_history(history, history_path, event)
                return LoopResult(
                    status=LoopStatus.ANSWER_READY,
                    history=tuple(history),
                    action_count=action_count,
                    answer=action,
                )

            # execute action
            result = self._executor.execute(
                action, workspace=prepared.workspace
            )
            event = {
                "index": action_count,
                "kind": "execution",
                "action": action.to_dict(),
                "result": result.to_dict(),
            }
            _append_history(history, history_path, event)

        error = f"action limit reached: {request.max_actions}"
        return LoopResult(
            status=LoopStatus.ACTION_LIMIT,
            history=tuple(history),
            action_count=action_count,
            error=error,
        )


def _history_path(prepared: PreparedWorkspace) -> Path:
    raw_history_path = prepared.history_path
    if raw_history_path.is_symlink():
        raise LoopError("history path must not be a symlink")
    try:
        workspace = prepared.workspace.resolve(strict=True)
        history_path = raw_history_path.resolve(strict=False)
        history_path.relative_to(workspace)
    except (OSError, RuntimeError, ValueError) as exc:
        raise LoopError("history path must be inside the workspace") from exc
    return history_path


def _append_history(
    history: list[Mapping[str, Any]],
    path: Path,
    event: Mapping[str, Any],
) -> None:
    history.append(dict(event))
    try:
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(event, ensure_ascii=False) + "\n")
    except (OSError, TypeError, ValueError) as exc:
        raise LoopError("could not persist run history") from exc


def _bounded_text(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    marker = "\n...[truncated]...\n"
    remaining = max(0, limit - len(marker))
    head = (remaining + 1) // 2
    tail = remaining - head
    return text[:head] + marker + (text[-tail:] if tail else "")
