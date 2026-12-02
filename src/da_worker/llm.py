"""DeepSeek Flash client over the OpenAI-compatible SDK."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Dict, Mapping, Optional, Sequence

from .configuration import DeepSeekConfig


class LLMError(RuntimeError):
    """Raised when the model request or response is invalid."""


class _MalformedJSON(LLMError):
    """Internal signal that structured output should be retried."""


_MAX_JSON_ATTEMPTS = 2
_JSON_RETRY_INSTRUCTION = (
    "Your previous response was not a valid JSON object. Return exactly one "
    "JSON object with the requested action fields. Do not include Markdown "
    "fences, commentary, or any text outside the object."
)


@dataclass(frozen=True, slots=True)
class LLMResponse:
    """One structured model response and its public metadata."""

    data: Mapping[str, Any]
    content: str
    model: str
    finish_reason: Optional[str] = None
    usage: Mapping[str, Any] = field(default_factory=dict)
    request_id: Optional[str] = None

    def __post_init__(self) -> None:
        if not isinstance(self.data, Mapping):
            raise LLMError("LLM response data must be an object")
        if not isinstance(self.content, str):
            raise LLMError("LLM response content must be a string")
        if not isinstance(self.model, str) or not self.model.strip():
            raise LLMError("LLM response model must not be empty")
        if self.finish_reason is not None and not isinstance(
            self.finish_reason, str
        ):
            raise LLMError("LLM finish_reason must be a string or null")
        if not isinstance(self.usage, Mapping):
            raise LLMError("LLM usage must be an object")
        if self.request_id is not None and not isinstance(self.request_id, str):
            raise LLMError("LLM request_id must be a string or null")
        object.__setattr__(self, "data", dict(self.data))
        object.__setattr__(self, "usage", dict(self.usage))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "data": dict(self.data),
            "content": self.content,
            "model": self.model,
            "finish_reason": self.finish_reason,
            "usage": dict(self.usage),
            "request_id": self.request_id,
        }


class DeepSeekFlashClient:
    """Request JSON-object completions from the fixed production model."""

    def __init__(
        self,
        config: DeepSeekConfig,
        sdk_client: Optional[Any] = None,
    ) -> None:
        if not isinstance(config, DeepSeekConfig):
            raise LLMError("config must be a DeepSeekConfig")
        self._config = config
        self._client = sdk_client or _build_sdk_client(config)

    def complete_json(
        self, messages: Sequence[Mapping[str, str]]
    ) -> LLMResponse:
        normalized = _normalize_messages(messages)
        request_messages = normalized
        for attempt in range(_MAX_JSON_ATTEMPTS):
            response = self._request(request_messages)
            content, model, finish_reason, usage, request_id = (
                _response_parts(response, self._config.model)
            )
            try:
                data = _decode_json_object(content)
            except _MalformedJSON as exc:
                if attempt + 1 < _MAX_JSON_ATTEMPTS:
                    request_messages = [
                        *normalized,
                        {"role": "assistant", "content": content},
                        {"role": "user", "content": _JSON_RETRY_INSTRUCTION},
                    ]
                    continue
                raise LLMError(
                    "DeepSeek did not return valid JSON after retry"
                ) from exc

            return LLMResponse(
                data=data,
                content=content,
                model=model,
                finish_reason=finish_reason,
                usage=usage,
                request_id=request_id,
            )

        raise LLMError("DeepSeek did not return valid JSON")

    def _request(
        self, messages: Sequence[Mapping[str, str]]
    ) -> Any:
        request = {
            "model": self._config.model,
            "messages": messages,
            "response_format": {"type": "json_object"},
            "reasoning_effort": self._config.reasoning_effort,
            "extra_body": {
                "thinking": {
                    "type": "enabled"
                    if self._config.thinking
                    else "disabled"
                }
            },
            "stream": False,
        }
        try:
            return self._client.chat.completions.create(**request)
        except Exception as exc:
            detail = _safe_error(exc, self._config.api_key)
            raise LLMError(f"DeepSeek request failed: {detail}") from exc


def _response_parts(
    response: Any, configured_model: str
) -> tuple[str, str, Optional[str], Dict[str, Any], Optional[str]]:
    try:
        choices = _field(response, "choices")
        if not isinstance(choices, Sequence) or isinstance(
            choices, (str, bytes)
        ) or not choices:
            raise LLMError("DeepSeek returned no choices")
        choice = choices[0]
        message = _field(choice, "message")
        content = _field(message, "content")
        if not isinstance(content, str) or not content.strip():
            raise LLMError("DeepSeek returned empty content")

        model = _field(response, "model") or configured_model
        finish_reason = _field(choice, "finish_reason")
        usage = _usage_dict(_field(response, "usage"))
        request_id = _field(response, "_request_id") or _field(response, "id")
        if not isinstance(model, str) or not model.strip():
            model = configured_model
        if finish_reason is not None and not isinstance(finish_reason, str):
            finish_reason = str(finish_reason)
        if request_id is not None and not isinstance(request_id, str):
            request_id = str(request_id)
        return content, model, finish_reason, usage, request_id
    except LLMError:
        raise
    except Exception as exc:
        raise LLMError(
            f"invalid DeepSeek response: {type(exc).__name__}"
        ) from exc


def _decode_json_object(content: str) -> Dict[str, Any]:
    missing = object()
    try:
        decoded: Any = json.loads(content)
    except json.JSONDecodeError:
        decoded = missing
    if decoded is not missing:
        if not isinstance(decoded, dict):
            raise LLMError("DeepSeek JSON response must be an object")
        return decoded

    decoder = json.JSONDecoder()
    for candidate in _json_candidates(content):
        try:
            decoded, _ = decoder.raw_decode(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(decoded, dict):
            return decoded
    raise _MalformedJSON("DeepSeek did not return valid JSON")


def _json_candidates(content: str) -> list[str]:
    text = content.lstrip("\ufeff").strip()
    candidates: list[str] = []
    for match in re.finditer(
        r"```(?:json)?\s*(.*?)```",
        text,
        flags=re.IGNORECASE | re.DOTALL,
    ):
        candidates.append(match.group(1).strip())

    for match in re.finditer(r"\{", text):
        candidates.append(text[match.start() :])
    return candidates


def _build_sdk_client(config: DeepSeekConfig) -> Any:
    try:
        from openai import OpenAI
    except ImportError as exc:
        raise LLMError(
            "the openai package is required for the DeepSeek Flash client"
        ) from exc
    try:
        return OpenAI(
            api_key=config.api_key,
            base_url=config.base_url,
            timeout=config.timeout_seconds,
            max_retries=0,
        )
    except Exception as exc:
        detail = _safe_error(exc, config.api_key)
        raise LLMError(f"could not initialize the DeepSeek client: {detail}") from exc


def _normalize_messages(
    messages: Sequence[Mapping[str, str]],
) -> list[dict[str, str]]:
    if isinstance(messages, (str, bytes)) or not isinstance(messages, Sequence):
        raise LLMError("messages must be a sequence")
    if not messages:
        raise LLMError("messages must not be empty")
    normalized = []
    for index, message in enumerate(messages):
        if not isinstance(message, Mapping):
            raise LLMError(f"message {index} must be an object")
        role = message.get("role")
        content = message.get("content")
        if not isinstance(role, str) or not role.strip():
            raise LLMError(f"message {index} role must not be empty")
        if not isinstance(content, str) or not content.strip():
            raise LLMError(f"message {index} content must not be empty")
        normalized.append({"role": role, "content": content})
    return normalized


def _field(value: Any, name: str) -> Any:
    if isinstance(value, Mapping):
        return value.get(name)
    return getattr(value, name, None)


def _usage_dict(usage: Any) -> Dict[str, Any]:
    if usage is None:
        return {}
    if isinstance(usage, Mapping):
        return dict(usage)
    model_dump = getattr(usage, "model_dump", None)
    if callable(model_dump):
        dumped = model_dump(exclude_none=True)
        if isinstance(dumped, Mapping):
            return dict(dumped)
    as_dict = getattr(usage, "dict", None)
    if callable(as_dict):
        dumped = as_dict(exclude_none=True)
        if isinstance(dumped, Mapping):
            return dict(dumped)
    attributes = getattr(usage, "__dict__", None)
    if isinstance(attributes, Mapping):
        return dict(attributes)
    return {"value": str(usage)}


def _safe_error(exc: Exception, api_key: str) -> str:
    message = str(exc).replace(api_key, "[redacted]")
    message = " ".join(message.split())
    if not message:
        message = exc.__class__.__name__
    return f"{exc.__class__.__name__}: {message[:500]}"
