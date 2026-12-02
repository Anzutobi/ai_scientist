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
from .executor import ExecutionError, PythonExecutor, SkillExecutor
from .llm import DeepSeekFlashClient, LLMError, LLMResponse
from .protocols import Executor, Generator, LLMClient, Reviewer
from .prompting import (
    ChatMessage,
    PromptError,
    PromptLimits,
    build_generator_messages,
)
from .skill_registry import (
    SKILL_FILENAME,
    Skill,
    SkillError,
    SkillRegistry,
    SkillTool,
    discover_skills,
)
from .workspace import (
    PreparedWorkspace,
    WorkspaceError,
    initialize_run,
    prepare_workspace,
)

__all__ = [
    "Action",
    "AnswerAction",
    "ChatMessage",
    "ConfigurationError",
    "ContractError",
    "DEEPSEEK_BASE_URL",
    "DEEPSEEK_MODEL",
    "DeepSeekConfig",
    "DeepSeekFlashClient",
    "ExecutionResult",
    "ExecutionError",
    "Executor",
    "Generator",
    "LLMClient",
    "LLMError",
    "LLMResponse",
    "PreparedWorkspace",
    "PromptError",
    "PromptLimits",
    "PythonExecutor",
    "ReviewResult",
    "Reviewer",
    "RunPythonAction",
    "RunRequest",
    "RunResult",
    "RunSkillAction",
    "RunStatus",
    "SKILL_FILENAME",
    "Skill",
    "SkillError",
    "SkillExecutor",
    "SkillRegistry",
    "SkillTool",
    "WorkspaceError",
    "build_generator_messages",
    "discover_skills",
    "initialize_run",
    "parse_action",
    "prepare_workspace",
]

__version__ = "0.1.0"
