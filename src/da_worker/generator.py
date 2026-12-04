"""Generator implementations and action-format errors."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from .contracts import Action, ContractError, RunRequest, parse_action
from .llm import LLMError, LLMResponse
from .prompting import PromptError, PromptLimits, build_generator_messages
from .protocols import LLMClient
from .skill_registry import SkillRegistry
from .workspace import PreparedWorkspace


class GeneratorError(RuntimeError):
    """Raised when a generator decision cannot be produced."""


class ActionFormatError(GeneratorError):
    """Raised for a recoverable malformed model action."""

    def __init__(self, message: str, raw_content: str) -> None:
        super().__init__(message)
        self.raw_content = raw_content


class DeepSeekGenerator:
    """Turn DeepSeek JSON responses into validated actions."""

    def __init__(
        self,
        client: LLMClient,
        prompt_limits: PromptLimits = PromptLimits(),
    ) -> None:
        """Configure the LLM client and history bounds used for prompts."""

        if not callable(getattr(client, "complete_json", None)):
            raise GeneratorError("client must provide complete_json")
        if not isinstance(prompt_limits, PromptLimits):
            raise GeneratorError("prompt_limits must be PromptLimits")
        self._client = client
        self._prompt_limits = prompt_limits

    def next_action(
        self,
        *,
        request: RunRequest,
        prepared: PreparedWorkspace,
        skills: SkillRegistry,
        history: Sequence[Mapping[str, Any]],
    ) -> Action:
        """Build prompt context and parse one action from the model."""

        try:
            messages = build_generator_messages(
                request,
                prepared,
                skills,
                history,
                self._prompt_limits,
            )
        except PromptError as exc:
            raise GeneratorError(f"could not build generator prompt: {exc}") from exc

        try:
            response = self._client.complete_json(messages)
        except LLMError as exc:
            raise GeneratorError(f"DeepSeek request failed: {exc}") from exc
        except Exception as exc:
            raise GeneratorError(
                f"LLM client failed: {type(exc).__name__}"
            ) from exc
        if not isinstance(response, LLMResponse):
            raise GeneratorError("LLM client returned an invalid response")

        try:
            return parse_action(response.data)
        except ContractError as exc:
            raise ActionFormatError(str(exc), response.content) from exc
