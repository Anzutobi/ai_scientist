# -*- coding: utf-8 -*-
"""用 LLM 从摘要生成 claim。

quote 仍保留完整摘要（而不是让模型复制片段），这样 claim 可以更可读，
同时保留可回溯的原文。没有 LLM 或调用失败时退回“摘要首句”。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, List, Optional

from . import llm
from .search import Paper, paper_key
from .skills import skill_context

SYSTEM_PROMPT = """You extract one verifiable claim per paper.
Return JSON only: {"claims": [{"id": "p1", "claim": "..."}]}

Rules:
- One sentence per paper, in English.
- Use only the provided title and abstract; no external knowledge.
- Do not include numbers that do not appear in the abstract.
- If the abstract has no clear finding, use the paper's topic as the claim.
- Do not include explanations or markdown.

detailed thinking off
"""


@dataclass(frozen=True)
class ClaimExtraction:
    claim: str
    quote: str
    locator: str
    provider: str
    error: Optional[str] = None


def fallback_extraction(paper: Paper) -> ClaimExtraction:
    abstract = " ".join((paper.abstract or "").split())
    quote = (abstract or " ".join(paper.title.split()))[:1500]
    claim = _first_sentence(quote) or paper.title
    if len(claim) < 8:
        claim = paper.title
    return ClaimExtraction(
        claim=claim[:400],
        quote=quote,
        locator="abstract" if abstract else "title",
        provider="abstract_sentence" if abstract else "title",
    )


def extract_claims(
    papers: Iterable[Paper],
    chat: Optional[Callable[[List[Dict[str, str]]], Dict[str, Any]]] = None,
    use_llm: Optional[bool] = None,
    batch_size: int = 4,
    skill_context_text: Optional[str] = None,
) -> Dict[str, ClaimExtraction]:
    """返回 {paper_key: ClaimExtraction}；失败项使用规则回退。"""
    papers = list(papers)
    results = {paper_key(paper): fallback_extraction(paper) for paper in papers}
    if not papers:
        return results

    if use_llm is None:
        use_llm = llm.is_configured()
    if not use_llm:
        return results

    if skill_context_text is None:
        skill_context_text = skill_context("LIT", 2500)
    chat_fn = chat or (lambda messages: llm.chat_json(messages, enable_thinking=False))
    for batch in _chunks(papers, max(1, batch_size)):
        try:
            payload = chat_fn(_messages(batch, skill_context_text))
            _apply(payload, batch, results)
        except Exception:
            # LLM 不可用时不要为每个 batch 重复等待超时，保留其余 fallback
            break
    return results


def _messages(papers: List[Paper], skill_context_text: str = "") -> List[Dict[str, str]]:
    items = []
    for index, paper in enumerate(papers, start=1):
        items.append(
            {
                "id": f"p{index}",
                "title": paper.title,
                "abstract": (paper.abstract or "")[:1500],
                "venue": paper.venue,
                "year": paper.year,
            }
        )
    return [
        {"role": "system", "content": SYSTEM_PROMPT + (skill_context_text or "")},
        {"role": "user", "content": json.dumps(items, ensure_ascii=False)},
    ]


def _apply(
    payload: Any,
    papers: List[Paper],
    results: Dict[str, ClaimExtraction],
) -> None:
    raw_claims = payload.get("claims") if isinstance(payload, dict) else payload
    if not isinstance(raw_claims, list):
        return

    by_id = {f"p{index}": paper for index, paper in enumerate(papers, start=1)}
    for item in raw_claims:
        if not isinstance(item, dict):
            continue
        paper = by_id.get(str(item.get("id") or ""))
        if paper is None:
            continue
        claim = " ".join(str(item.get("claim") or "").split())
        if len(claim) < 8:
            continue

        fallback = results[paper_key(paper)]
        if not _numbers_supported(claim, fallback.quote):
            continue

        results[paper_key(paper)] = ClaimExtraction(
            claim=claim[:400],
            quote=fallback.quote,
            locator=fallback.locator,
            provider="llm",
        )


def _numbers_supported(claim: str, quote: str) -> bool:
    claim_numbers = set(re.findall(r"\d+(?:\.\d+)?", claim))
    if not claim_numbers:
        return True
    quote_numbers = set(re.findall(r"\d+(?:\.\d+)?", quote))
    return claim_numbers <= quote_numbers


def _first_sentence(text: str, limit: int = 300) -> str:
    text = " ".join(text.split())
    match = re.search(r"(.+?[.!?])(?:\s|$)", text)
    sentence = match.group(1) if match else text
    return sentence[:limit]


def _chunks(items: List[Paper], size: int) -> Iterable[List[Paper]]:
    for index in range(0, len(items), size):
        yield items[index : index + size]
