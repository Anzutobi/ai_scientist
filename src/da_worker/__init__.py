"""Minimal data-analysis worker framework."""

from .contracts import (
    Action,
    AnswerAction,
    ContractError,
    ExecutionResult,
    ReviewResult,
    RunPythonAction,
    RunRequest,
    RunResult,
    RunSkillAction,
    RunStatus,
    parse_action,
)
from .protocols import Executor, Generator, Reviewer

__all__ = [
    "Action",
    "AnswerAction",
    "ContractError",
    "ExecutionResult",
    "Executor",
    "Generator",
    "ReviewResult",
    "Reviewer",
    "RunPythonAction",
    "RunRequest",
    "RunResult",
    "RunSkillAction",
    "RunStatus",
    "parse_action",
]

__version__ = "0.1.0"
