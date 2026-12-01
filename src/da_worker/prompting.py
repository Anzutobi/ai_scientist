"""Build deterministic chat context for the generator."""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from string import Template
from typing import Any, Mapping, Sequence, TypedDict

from .contracts import RunRequest
from .skill_registry import SkillRegistry
from .workspace import PreparedWorkspace

_SENSITIVE_KEYS = {
    "api_key",
    "authorization",
    "password",
    "secret",
    "access_token",
    "refresh_token",
}
_TRUNCATION_MARKER = "\n...[truncated]...\n"
_PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"


class PromptError(RuntimeError):
    """Raised when generator prompt context cannot be built safely."""


class ChatMessage(TypedDict):
    role: str
    content: str


@dataclass(frozen=True, slots=True)
class PromptLimits:
    """Bounds applied to prior execution history."""

    max_history_entries: int = 8
    max_entry_chars: int = 4000
    max_history_chars: int = 12000

    def __post_init__(self) -> None:
        for field_name in (
            "max_history_entries",
            "max_entry_chars",
            "max_history_chars",
        ):
            value = getattr(self, field_name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise PromptError(f"{field_name} must be a positive integer")


def build_generator_messages(
    request: RunRequest,
    prepared: PreparedWorkspace,
    skills: SkillRegistry,
    history: Sequence[Mapping[str, Any]] = (),
    limits: PromptLimits = PromptLimits(),
) -> tuple[ChatMessage, ChatMessage]:
    """Build the system and user messages for one generator decision."""

    if not isinstance(request, RunRequest):
        raise PromptError("request must be a RunRequest")
    if not isinstance(prepared, PreparedWorkspace):
        raise PromptError("prepared must be a PreparedWorkspace")
    if not isinstance(skills, SkillRegistry):
        raise PromptError("skills must be a SkillRegistry")
    if not isinstance(limits, PromptLimits):
        raise PromptError("limits must be PromptLimits")
    if isinstance(history, (str, bytes)) or not isinstance(history, Sequence):
        raise PromptError("history must be a sequence of objects")
    if any(not isinstance(entry, Mapping) for entry in history):
        raise PromptError("history entries must be objects")

    dataset_path = _relative_dataset_path(prepared)
    system = _system_prompt(skills)
    history_text = _format_history(history, limits)
    user = _render_prompt(
        "generator_user.txt",
        QUESTION=request.question,
        DATASET_PATH=dataset_path,
        HISTORY=history_text,
    )
    return (
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    )


def _relative_dataset_path(prepared: PreparedWorkspace) -> str:
    try:
        workspace = prepared.workspace.resolve(strict=False)
        dataset = prepared.dataset_path.resolve(strict=False)
        relative = dataset.relative_to(workspace)
    except (OSError, RuntimeError, ValueError) as exc:
        raise PromptError(
            "prepared dataset must be inside the workspace"
        ) from exc
    return relative.as_posix()


def _system_prompt(skills: SkillRegistry) -> str:
    return _render_prompt(
        "generator_system.txt",
        SKILLS_SECTION=_skills_section(skills),
    )


def _skills_section(skills: SkillRegistry) -> str:
    if not skills:
        return ""
    sections = []
    for skill in skills:
        tools_section = ""
        if skill.tools:
            tools = "\n".join(
                _render_prompt(
                    "tool.txt",
                    NAME=tool.name,
                    DESCRIPTION=tool.description,
                )
                for tool in skill.tools
            )
            tools_section = _render_prompt("tools_section.txt", TOOLS=tools)
        sections.append(
            _render_prompt(
                "skill.txt",
                NAME=skill.name,
                DESCRIPTION=skill.description,
                INSTRUCTIONS=skill.instructions,
                TOOLS_SECTION=tools_section,
            )
        )
    return _render_prompt("skill_catalog.txt", SKILLS="\n\n".join(sections))


def _format_history(
    history: Sequence[Mapping[str, Any]], limits: PromptLimits
) -> str:
    if not history:
        return _render_prompt("no_history.txt")

    start = max(0, len(history) - limits.max_history_entries)
    parts_newest_first: list[str] = []
    remaining = limits.max_history_chars
    for original_index in range(len(history) - 1, start - 1, -1):
        if remaining < 2:
            break
        entry = history[original_index]
        try:
            sanitized = _sanitize(entry, set())
            serialized = json.dumps(
                sanitized,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
        except PromptError:
            raise
        except (TypeError, ValueError) as exc:
            raise PromptError(
                f"history entry {original_index + 1} is not serializable"
            ) from exc
        serialized = _truncate(serialized, limits.max_entry_chars)
        line = f"[{original_index + 1}] {serialized}"
        line = _truncate(line, remaining - 1)
        parts_newest_first.append(line)
        remaining -= len(line) + 1
    return "\n".join(reversed(parts_newest_first))


def _sanitize(value: Any, active: set[int]) -> Any:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise PromptError("history contains a non-finite number")
        return value
    if isinstance(value, Path):
        return str(value)

    if isinstance(value, Mapping):
        identity = id(value)
        if identity in active:
            raise PromptError("history contains a circular reference")
        active.add(identity)
        try:
            sanitized = {}
            for raw_key, item in value.items():
                if not isinstance(raw_key, (str, int, float, bool)):
                    raise PromptError("history object keys must be scalar")
                key = str(raw_key)
                sanitized[key] = (
                    "[redacted]"
                    if _is_sensitive_key(key)
                    else _sanitize(item, active)
                )
            return sanitized
        finally:
            active.remove(identity)

    if isinstance(value, (list, tuple)):
        identity = id(value)
        if identity in active:
            raise PromptError("history contains a circular reference")
        active.add(identity)
        try:
            return [_sanitize(item, active) for item in value]
        finally:
            active.remove(identity)

    raise PromptError(
        f"history contains unsupported value type: {type(value).__name__}"
    )


def _is_sensitive_key(key: str) -> bool:
    normalized = re.sub(r"[^a-z0-9]+", "_", key.casefold()).strip("_")
    return normalized in _SENSITIVE_KEYS or normalized.endswith("_api_key")


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    if limit <= 0:
        return ""
    if limit <= len(_TRUNCATION_MARKER):
        return _TRUNCATION_MARKER[:limit]
    remaining = limit - len(_TRUNCATION_MARKER)
    head_chars = (remaining + 1) // 2
    tail_chars = remaining - head_chars
    return (
        text[:head_chars]
        + _TRUNCATION_MARKER
        + (text[-tail_chars:] if tail_chars else "")
    )


def _render_prompt(name: str, **values: str) -> str:
    try:
        return Template(_load_prompt(name)).substitute(values)
    except (KeyError, ValueError) as exc:
        raise PromptError(f"invalid prompt template: {name}") from exc


@lru_cache(maxsize=None)
def _load_prompt(name: str) -> str:
    path = _PROMPTS_DIR / name
    try:
        return path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError) as exc:
        raise PromptError(f"could not load prompt template: {name}") from exc
