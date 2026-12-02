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
from .generator import ActionFormatError, DeepSeekGenerator, GeneratorError
from .llm import DeepSeekFlashClient, LLMError, LLMResponse
from .loop import (
    DispatchingExecutor,
    GeneratorLoop,
    LoopError,
    LoopResult,
    LoopStatus,
)
from .protocols import Executor, Generator, LLMClient, Reviewer
from .prompting import (
    ChatMessage,
    PromptError,
    PromptLimits,
    build_generator_messages,
)
from .reviewer import NoopReviewer, ReviewerError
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
from .worker import DataAnalysisWorker, FinalizationError

__all__ = [
    "Action",
    "ActionFormatError",
    "AnswerAction",
    "ChatMessage",
    "ConfigurationError",
    "ContractError",
    "DEEPSEEK_BASE_URL",
    "DEEPSEEK_MODEL",
    "DeepSeekConfig",
    "DeepSeekFlashClient",
    "DeepSeekGenerator",
    "DataAnalysisWorker",
    "DispatchingExecutor",
    "ExecutionResult",
    "ExecutionError",
    "Executor",
    "FinalizationError",
    "Generator",
    "GeneratorError",
    "GeneratorLoop",
    "LLMClient",
    "LLMError",
    "LLMResponse",
    "LoopError",
    "LoopResult",
    "LoopStatus",
    "NoopReviewer",
    "PreparedWorkspace",
    "PromptError",
    "PromptLimits",
    "PythonExecutor",
    "ReviewResult",
    "Reviewer",
    "ReviewerError",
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
