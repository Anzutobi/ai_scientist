# -*- coding: utf-8 -*-
"""中文问题 -> 英文检索词。

OpenAlex / arXiv 的索引以英文为主，所以检索前先做一次翻译。
默认 ``auto``：先试 Google 的公共端点，失败再试 MyMemory；两者都不需要 key。
可用环境变量 ``SCIENTIST_TRANSLATOR=none|google|mymemory|auto`` 控制，
翻译失败不会中断检索，只会记录错误并退回原查询。
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from typing import Callable, Dict, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

USER_AGENT = "scientist_core/0.1 (research orchestration skeleton)"
CJK_RE = re.compile(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")


class TranslationError(RuntimeError):
    """翻译服务不可用或返回异常。"""


@dataclass(frozen=True)
class Translation:
    source: str
    text: str
    provider: str = "none"
    error: Optional[str] = None

    @property
    def changed(self) -> bool:
        return self.text != self.source

    def to_dict(self) -> Dict[str, Optional[str]]:
        return {
            "source": self.source,
            "text": self.text,
            "provider": self.provider,
            "error": self.error,
        }


def needs_translation(text: str) -> bool:
    """含中日韩字符时需要翻译。"""
    return bool(CJK_RE.search(text))


def translate_to_english(
    text: str,
    provider: Optional[str] = None,
    timeout: float = 10.0,
    fetch: Optional[Callable[[str, float], str]] = None,
) -> Translation:
    """翻译为英文；失败时返回原文并带 ``error``，不抛异常。"""
    text = text.strip()
    if not text or not needs_translation(text):
        return Translation(source=text, text=text, provider="none")

    provider = (provider or os.environ.get("SCIENTIST_TRANSLATOR") or "auto").lower()
    if provider == "none":
        return Translation(source=text, text=text, provider="none", error="translation disabled")

    chain = ["google", "mymemory"] if provider == "auto" else [provider]
    fetcher = fetch or _fetch_text
    errors = []

    for name in chain:
        try:
            if name == "google":
                translated = _google(text, timeout, fetcher)
            elif name == "mymemory":
                translated = _mymemory(text, timeout, fetcher)
            else:
                raise TranslationError(f"unknown provider: {name}")
            if translated.strip():
                return Translation(source=text, text=translated.strip(), provider=name)
            errors.append(f"{name}: empty result")
        except TranslationError as exc:
            errors.append(f"{name}: {exc}")

    return Translation(
        source=text,
        text=text,
        provider="none",
        error="; ".join(errors) or "translation failed",
    )


def _google(text: str, timeout: float, fetch: Callable[[str, float], str]) -> str:
    url = "https://translate.googleapis.com/translate_a/single?" + urlencode(
        {"client": "gtx", "sl": "auto", "tl": "en", "dt": "t", "q": text}
    )
    payload = _load_json(fetch(url, timeout), "google")
    segments = payload[0] if isinstance(payload, list) and payload else []
    translated = "".join(part[0] for part in segments if part and part[0])
    if not translated:
        raise TranslationError("google returned no text")
    return translated


def _mymemory(text: str, timeout: float, fetch: Callable[[str, float], str]) -> str:
    # MyMemory 免费端点对单次请求有长度限制
    url = "https://api.mymemory.translated.net/get?" + urlencode(
        {"q": text[:500], "langpair": "zh-CN|en"}
    )
    payload = _load_json(fetch(url, timeout), "mymemory")
    if str(payload.get("responseStatus")) not in ("200", "200.0"):
        raise TranslationError(f"mymemory status={payload.get('responseStatus')}")
    translated = str((payload.get("responseData") or {}).get("translatedText") or "")
    if "MYMEMORY WARNING" in translated.upper():
        raise TranslationError(translated)
    return translated


def _load_json(text: str, provider: str):
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise TranslationError(f"{provider} returned invalid JSON") from exc


def _fetch_text(url: str, timeout: float) -> str:
    request = Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    try:
        with urlopen(request, timeout=timeout) as response:
            return response.read().decode("utf-8", errors="replace")
    except HTTPError as exc:
        raise TranslationError(f"HTTP {exc.code}") from exc
    except URLError as exc:
        raise TranslationError(f"network error: {exc.reason}") from exc
    except TimeoutError as exc:
        raise TranslationError("timeout") from exc
