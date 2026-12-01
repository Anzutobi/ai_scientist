"""Injectable component boundaries for the worker runtime."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping, Protocol, Sequence

from .contracts import (
    Action,
    AnswerAction,
    ExecutionResult,
    ReviewResult,
    RunPythonAction,
    RunSkillAction,
)

ExecutableAction = RunPythonAction | RunSkillAction


class Generator(Protocol):
    """Choose the next action from the question and execution history."""

    def next_action(
        self,
        *,
        question: str,
        workspace: Path,
        history: Sequence[Mapping[str, Any]],
    ) -> Action:
        ...


class Executor(Protocol):
    """Execute one code or skill action inside the workspace."""

    def execute(
        self, action: ExecutableAction, *, workspace: Path
    ) -> ExecutionResult:
        ...


class Reviewer(Protocol):
    """Validate a candidate answer before it is finalized."""

    def review(
        self,
        *,
        question: str,
        answer: AnswerAction,
        history: Sequence[Mapping[str, Any]],
        workspace: Path,
    ) -> ReviewResult:
        ...
