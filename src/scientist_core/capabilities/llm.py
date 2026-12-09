# -*- coding: utf-8 -*-
"""OpenAI 兼容的本地 LLM 客户端（可选）。

不绑定具体厂商：Ollama、llama.cpp server、vLLM、LM Studio 等都走
``/v1/chat/completions``。未配置时所有调用方应自行回退到规则模式。

环境变量：
    SCIENTIST_LLM_BASE_URL   例如 http://127.0.0.1:11434/v1
    SCIENTIST_LLM_MODEL      例如 qwen2.5:7b-instruct
    SCIENTIST_LLM_API_KEY    本地通常随便填；不填也可以
    SCIENTIST_LLM_TIMEOUT    秒，默认 60
    SCIENTIST_LLM_TEMPERATURE 默认 0
    SCIENTIST_LLM_MAX_TOKENS 默认 1024
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

USER_AGENT = "scientist_core/0.1 (research orchestration skeleton)"


class LLMError(RuntimeError):
    """LLM 不可用、超时或返回异常。"""


@dataclass(frozen=True)
class LLMConfig:
    base_url: Optional[str]
    model: Optional[str]
    api_key: str
    timeout: float
    temperature: float
    max_tokens: int


def config_from_env() -> LLMConfig:
    _load_project_env()
    return LLMConfig(
        base_url=(os.environ.get("SCIENTIST_LLM_BASE_URL") or "").strip() or None,
        model=(os.environ.get("SCIENTIST_LLM_MODEL") or "").strip() or None,
        api_key=(os.environ.get("SCIENTIST_LLM_API_KEY") or "").strip(),
        timeout=_env_float("SCIENTIST_LLM_TIMEOUT", 60.0),
        temperature=_env_float("SCIENTIST_LLM_TEMPERATURE", 0.0),
        max_tokens=int(_env_float("SCIENTIST_LLM_MAX_TOKENS", 1024)),
    )


def _load_project_env(env_path: Optional[Path] = None) -> None:
    """只将仓库根目录 .env 中未设置的变量载入当前进程。"""
    env_path = env_path or Path(__file__).resolve().parents[3] / ".env"
    if not env_path.is_file():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        name, value = stripped.split("=", 1)
        name, value = name.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("\"", "'"):
            value = value[1:-1]
        if name.startswith("SCIENTIST_LLM_") and value:
            os.environ.setdefault(name, value)


def is_configured(cfg: Optional[LLMConfig] = None) -> bool:
    cfg = cfg or config_from_env()
    if not cfg.base_url or not cfg.model:
        return False
    from urllib.parse import urlsplit

    parsed = urlsplit(cfg.base_url)
    return parsed.scheme != "https" or bool(cfg.api_key)


def chat(
    messages: List[Dict[str, str]],
    cfg: Optional[LLMConfig] = None,
    json_mode: bool = True,
    enable_thinking: Optional[bool] = None,
    max_tokens: Optional[int] = None,
) -> str:
    """返回 assistant 的文本内容；失败抛 ``LLMError``。"""
    cfg = cfg or config_from_env()
    if not cfg.base_url or not cfg.model:
        raise LLMError("SCIENTIST_LLM_BASE_URL / SCIENTIST_LLM_MODEL are not set")

    data = _chat_completion(messages, cfg, json_mode, enable_thinking, max_tokens)
    choices = data.get("choices") or []
    if not choices:
        raise LLMError("LLM returned no choices")
    content = (choices[0].get("message") or {}).get("content") or ""
    if not content.strip():
        raise LLMError("LLM returned empty content")
    return content


def chat_json_with_usage(
    messages: List[Dict[str, str]],
    cfg: Optional[LLMConfig] = None,
    enable_thinking: Optional[bool] = None,
) -> tuple[Dict[str, Any], Dict[str, int]]:
    """返回结构化 JSON 与供应商报告的输入/输出 token 计数。"""
    cfg = cfg or config_from_env()
    if not cfg.base_url or not cfg.model:
        raise LLMError("SCIENTIST_LLM_BASE_URL / SCIENTIST_LLM_MODEL are not set")
    if enable_thinking is None and urlsplit(cfg.base_url).hostname == "api.deepseek.com":
        enable_thinking = False
    data = _chat_completion(messages, cfg, True, enable_thinking, None, retry_unsupported=False)
    choices = data.get("choices") or []
    if not choices:
        raise LLMError("LLM returned no choices")
    choice = choices[0]
    content = (choice.get("message") or {}).get("content") or ""
    if not content.strip():
        raise LLMError("LLM returned empty content")
    raw_usage = data.get("usage") or {}
    usage = {
        "prompt_tokens": _nonnegative_int(raw_usage.get("prompt_tokens")),
        "completion_tokens": _nonnegative_int(raw_usage.get("completion_tokens")),
    }
    try:
        return parse_json(content), usage
    except LLMError as error:
        if choice.get("finish_reason") == "length":
            raise LLMError(f"LLM JSON was truncated at max_tokens: {error}") from error
        raise


def chat_json(
    messages: List[Dict[str, str]],
    cfg: Optional[LLMConfig] = None,
    enable_thinking: Optional[bool] = None,
) -> Dict[str, Any]:
    text = chat(messages, cfg=cfg, json_mode=True, enable_thinking=enable_thinking)
    return parse_json(text)


def parse_json(text: str) -> Dict[str, Any]:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        if cleaned.lower().startswith("json"):
            cleaned = cleaned[4:]
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start >= 0 and end > start:
        cleaned = cleaned[start : end + 1]
    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise LLMError(f"LLM did not return valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise LLMError("LLM JSON must be an object")
    return data


def _chat_url(base_url: str) -> str:
    url = base_url.rstrip("/")
    if not url.endswith("/chat/completions"):
        url += "/chat/completions"
    return url


def _chat_completion(
    messages: List[Dict[str, str]],
    cfg: LLMConfig,
    json_mode: bool,
    enable_thinking: Optional[bool],
    max_tokens: Optional[int],
    retry_unsupported: bool = True,
) -> Dict[str, Any]:
    """发送一次标准 chat-completions 请求，并兼容不支持 JSON mode 的端点。"""
    payload: Dict[str, Any] = {
        "model": cfg.model,
        "messages": messages,
        "temperature": cfg.temperature,
        "max_tokens": max_tokens or cfg.max_tokens,
        "stream": False,
    }
    if json_mode:
        payload["response_format"] = {"type": "json_object"}
    if enable_thinking is not None:
        if urlsplit(cfg.base_url or "").hostname == "api.deepseek.com":
            payload["thinking"] = {"type": "enabled" if enable_thinking else "disabled"}
        else:
            payload["chat_template_kwargs"] = {"enable_thinking": enable_thinking}
    try:
        return _post_json(_chat_url(cfg.base_url or ""), payload, cfg, timeout=cfg.timeout)
    except LLMError as exc:
        if not retry_unsupported or "HTTP 400" not in str(exc):
            raise
        fallback = dict(payload)
        fallback.pop("response_format", None)
        fallback.pop("chat_template_kwargs", None)
        fallback.pop("thinking", None)
        return _post_json(_chat_url(cfg.base_url or ""), fallback, cfg, timeout=cfg.timeout)


def _nonnegative_int(value: Any) -> int:
    """校验供应商 usage 返回的 token 数。"""
    return value if type(value) is int and value >= 0 else 0


def _post_json(url: str, payload: Dict[str, Any], cfg: LLMConfig, timeout: float) -> Dict[str, Any]:
    headers = {"User-Agent": USER_AGENT, "Content-Type": "application/json"}
    if cfg.api_key:
        headers["Authorization"] = f"Bearer {cfg.api_key}"
    request = Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            body = response.read().decode("utf-8", errors="replace")
    except HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="replace")[:300]
        except Exception:
            pass
        raise LLMError(f"HTTP {exc.code} for {url}: {detail}") from exc
    except URLError as exc:
        raise LLMError(f"network error for {url}: {exc.reason}") from exc
    except TimeoutError as exc:
        raise LLMError(f"timeout for {url}") from exc
    except OSError as exc:
        raise LLMError(f"network error for {url}: {exc}") from exc

    try:
        data = json.loads(body)
    except json.JSONDecodeError as exc:
        raise LLMError(f"invalid JSON from {url}") from exc
    if not isinstance(data, dict):
        raise LLMError(f"unexpected response from {url}")
    return data


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default
