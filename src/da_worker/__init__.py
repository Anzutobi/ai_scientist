"""Minimal data-analysis worker framework."""

from .configuration import (
    DEEPSEEK_BASE_URL,
    DEEPSEEK_MODEL,
    ConfigurationError,
    DeepSeekConfig,
)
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
from .llm import DeepSeekFlashClient, LLMError, LLMResponse
from .protocols import Executor, Generator, LLMClient, Reviewer
from .workspace import (
    PreparedWorkspace,
    WorkspaceError,
    initialize_run,
    prepare_workspace,
)

__all__ = [
    "Action",
    "AnswerAction",
    "ConfigurationError",
    "ContractError",
    "DEEPSEEK_BASE_URL",
    "DEEPSEEK_MODEL",
    "DeepSeekConfig",
    "DeepSeekFlashClient",
    "ExecutionResult",
    "Executor",
    "Generator",
    "LLMClient",
    "LLMError",
    "LLMResponse",
    "PreparedWorkspace",
    "ReviewResult",
    "Reviewer",
    "RunPythonAction",
    "RunRequest",
    "RunResult",
    "RunSkillAction",
    "RunStatus",
    "WorkspaceError",
    "initialize_run",
    "parse_action",
    "prepare_workspace",
]

__version__ = "0.1.0"
