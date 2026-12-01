"""Environment-backed configuration for the designated LLM provider."""

from __future__ import annotations

import math
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

DEEPSEEK_BASE_URL = "https://api.deepseek.com"
DEEPSEEK_MODEL = "deepseek-flash"
ENV_FILE_OVERRIDE = "DA_WORKER_ENV_FILE"
API_KEY_ENV = "DEEPSEEK_API_KEY"


class ConfigurationError(RuntimeError):
    """Raised when required runtime configuration is unavailable."""


@dataclass(frozen=True, slots=True)
class DeepSeekConfig:
    """Configuration for the designated DeepSeek Flash model."""

    api_key: str = field(repr=False)
    base_url: str = DEEPSEEK_BASE_URL
    model: str = DEEPSEEK_MODEL
    thinking: bool = True
    reasoning_effort: str = "high"
    timeout_seconds: float = 60.0

    def __post_init__(self) -> None:
        api_key = self.api_key.strip() if isinstance(self.api_key, str) else ""
        if not api_key:
            raise ConfigurationError(f"{API_KEY_ENV} must not be empty")
        if not isinstance(self.base_url, str) or not self.base_url.strip():
            raise ConfigurationError("base_url must not be empty")
        if not isinstance(self.model, str) or not self.model.strip():
            raise ConfigurationError("model must not be empty")
        if not isinstance(self.thinking, bool):
            raise ConfigurationError("thinking must be a boolean")
        if self.reasoning_effort not in {"low", "high", "max"}:
            raise ConfigurationError(
                "reasoning_effort must be low, high, or max"
            )
        if (
            isinstance(self.timeout_seconds, bool)
            or not isinstance(self.timeout_seconds, (int, float))
            or not math.isfinite(float(self.timeout_seconds))
            or self.timeout_seconds <= 0
        ):
            raise ConfigurationError(
                "timeout_seconds must be a positive finite number"
            )

        object.__setattr__(self, "api_key", api_key)
        object.__setattr__(self, "base_url", self.base_url.rstrip("/"))
        object.__setattr__(self, "model", self.model.strip())
        object.__setattr__(self, "timeout_seconds", float(self.timeout_seconds))

    @classmethod
    def from_env(
        cls, env_file: Optional[Path | str] = None
    ) -> "DeepSeekConfig":
        """Load the API key from the environment and an optional dotenv file.

        Process environment values take precedence over values in the file.
        """

        process_value = os.environ.get(API_KEY_ENV)
        if process_value is not None:
            if not isinstance(process_value, str):
                raise ConfigurationError(f"{API_KEY_ENV} must be a string")
            return cls(api_key=process_value)

        resolved_file = _resolve_env_file(env_file)
        file_values = _read_env_file(resolved_file)
        key = file_values.get(API_KEY_ENV)
        if key is None:
            locations = (
                f"environment or {resolved_file}"
                if resolved_file is not None
                else "environment"
            )
            raise ConfigurationError(
                f"{API_KEY_ENV} is not configured in the {locations}"
            )
        if not isinstance(key, str):
            raise ConfigurationError(f"{API_KEY_ENV} must be a string")
        return cls(api_key=key)

    def to_public_dict(self) -> Dict[str, Any]:
        """Return non-secret metadata suitable for logs and run artifacts."""

        return {
            "provider": "deepseek",
            "base_url": self.base_url,
            "model": self.model,
            "thinking": self.thinking,
            "reasoning_effort": self.reasoning_effort,
            "timeout_seconds": self.timeout_seconds,
            "api_key_configured": True,
        }


def _resolve_env_file(env_file: Optional[Path | str]) -> Optional[Path]:
    override = env_file
    if override is None:
        env_override = os.environ.get(ENV_FILE_OVERRIDE)
        if env_override:
            override = env_override

    if override is not None:
        path = Path(override)
        if not path.is_file():
            raise ConfigurationError(f"dotenv file not found: {path}")
        return path

    seen: set[Path] = set()
    starts = [Path.cwd()]
    starts.extend(Path(__file__).resolve().parents)
    for start in starts:
        for directory in (start, *start.parents):
            if directory in seen:
                continue
            seen.add(directory)
            candidate = directory / ".env"
            if candidate.is_file():
                return candidate
    return None


def _read_env_file(path: Optional[Path]) -> Mapping[str, Any]:
    if path is None:
        return {}
    try:
        from dotenv import dotenv_values
    except ImportError as exc:
        raise ConfigurationError(
            "python-dotenv is required to read the project .env file"
        ) from exc
    try:
        return dotenv_values(path)
    except (OSError, ValueError) as exc:
        raise ConfigurationError(f"could not read dotenv file: {path}") from exc
