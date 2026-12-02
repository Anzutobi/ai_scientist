# -*- coding: utf-8 -*-
"""把研究问题变成检索计划。

优先用本地 LLM 做“口语 -> 专业术语 + 关键词 + 子问题”，
没有 LLM 或调用失败时退回规则（翻译 + 去停用词），保证 LIT 仍可运行。
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from . import llm
from .search import extract_keywords
from .skills import skill_context
from .translate import Translation, needs_translation, translate_to_english

SYSTEM_PROMPT = """You are a research query planner for an AI scientist.
Return JSON only, with no markdown and no explanation.

Fields:
- query_en: the research question in English
- keywords: 3-8 lowercase technical terms
- synonyms: 0-5 alternative terms or acronyms
- subquestions: 2-4 specific, searchable sub-questions in English
- openalex_queries: 2-4 short English queries (not one long sentence)
- arxiv_queries: 2-4 arXiv queries using "all:term AND all:term"

Rules:
- Translate Chinese or other languages into English.
- Use standard technical terminology, not colloquial phrasing.
- arxiv_queries entries must be ASCII and use only all:<term> joined by AND.
- Include failure-mode terms when the question is about bugs or instability.
- Do not invent citations, datasets, or results.
- Do not answer the research question itself; only produce the search plan.
- Output the JSON object only; do not show reasoning.

Example:
{"query_en": "graph neural networks for node classification", "keywords": ["graph neural networks", "node classification"], "synonyms": ["GNN"], "subquestions": ["Which GNN variants improve node classification?"], "openalex_queries": ["graph neural networks node classification", "GNN node classification accuracy"], "arxiv_queries": ["all:graph AND all:neural AND all:classification", "all:gnn AND all:node AND all:classification"]}

detailed thinking off
"""


@dataclass(frozen=True)
class QueryPlan:
    original: str
    query_en: str
    keywords: List[str]
    synonyms: List[str]
    subquestions: List[str]
    openalex_query: str
    arxiv_query: str
    provider: str
    error: Optional[str] = None
    translation: Optional[Dict[str, Any]] = None
    openalex_queries: List[str] = field(default_factory=list)
    arxiv_queries: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "original": self.original,
            "query_en": self.query_en,
            "keywords": list(self.keywords),
            "synonyms": list(self.synonyms),
            "subquestions": list(self.subquestions),
            "openalex_query": self.openalex_query,
            "arxiv_query": self.arxiv_query,
            "openalex_queries": list(self.openalex_queries or [self.openalex_query]),
            "arxiv_queries": list(self.arxiv_queries or ([self.arxiv_query] if self.arxiv_query else [])),
            "provider": self.provider,
            "error": self.error,
            "translation": self.translation,
        }


def plan_query(
    question: str,
    domain: Optional[str] = None,
    planner: str = "auto",
    translator: Optional[Callable[..., Translation]] = None,
    chat: Optional[Callable[[List[Dict[str, str]]], Dict[str, Any]]] = None,
    skill_context_text: Optional[str] = None,
    respect_env: bool = True,
) -> QueryPlan:
    """生成检索计划。``planner`` 取 ``auto|llm|rules``。"""
    question = " ".join(question.split())
    planner = ((os.environ.get("SCIENTIST_PLANNER") if respect_env else None) or planner).lower()
    translate_fn = translator or translate_to_english

    use_llm = planner == "llm" or (planner == "auto" and llm.is_configured())

    translation: Optional[Dict[str, Any]] = None
    query_en = question

    # 有 LLM 时让它直接处理原文（包括翻译），避免先走一次在线翻译。
    if use_llm:
        if skill_context_text is None:
            skill_context_text = skill_context("LIT", 1200)
        try:
            chat_fn = chat or (lambda messages: llm.chat_json(messages, enable_thinking=False))
            payload = chat_fn(_messages(question, domain, query_en, skill_context_text))
            return _from_payload(payload, question, translation)
        except Exception as exc:  # LLM 失败不应该拖垮检索
            error = f"llm: {exc}"
    else:
        error = None

    if needs_translation(question) and translation is None:
        result = translate_fn(question, timeout=10.0)
        query_en = result.text or question
        translation = result.to_dict()

    return _rules_plan(question, query_en, translation, error)


def _messages(
    question: str,
    domain: Optional[str],
    query_en: str,
    skill_context_text: str = "",
) -> List[Dict[str, str]]:
    return [
        {"role": "system", "content": SYSTEM_PROMPT + (skill_context_text or "")},
        {
            "role": "user",
            "content": (
                f"Question: {question}\n"
                f"Domain: {domain or 'unknown'}\n"
                f"Original question (may be non-English): {query_en}"
            ),
        },
    ]


def _from_payload(
    payload: Dict[str, Any],
    original: str,
    translation: Optional[Dict[str, Any]],
) -> QueryPlan:
    query_en = str(payload.get("query_en") or "").strip()
    if not query_en:
        raise ValueError("query_en is empty")

    keywords = _clean_list(payload.get("keywords"))
    if not keywords:
        keywords = extract_keywords(query_en)
    synonyms = _clean_list(payload.get("synonyms"))
    subquestions = _clean_list(payload.get("subquestions"))

    openalex_queries = _clean_list(payload.get("openalex_queries"))
    if not openalex_queries:
        single = str(payload.get("openalex_query") or "").strip()
        openalex_queries = [single] if single else []
    if not openalex_queries:
        openalex_queries = [query_en]
    openalex_queries = _dedupe(openalex_queries)[:4]

    arxiv_queries = [
        q for q in _clean_list(payload.get("arxiv_queries")) if q.isascii() and "all:" in q
    ]
    if not arxiv_queries:
        single = str(payload.get("arxiv_query") or "").strip()
        if single and single.isascii() and "all:" in single:
            arxiv_queries = [single]
    if not arxiv_queries:
        fallback = _arxiv_from_keywords(keywords)
        arxiv_queries = [fallback] if fallback else []
    arxiv_queries = _dedupe(arxiv_queries)[:4]

    return QueryPlan(
        original=original,
        query_en=query_en,
        keywords=keywords,
        synonyms=synonyms,
        subquestions=subquestions,
        openalex_query=openalex_queries[0],
        arxiv_query=arxiv_queries[0] if arxiv_queries else "",
        openalex_queries=openalex_queries,
        arxiv_queries=arxiv_queries,
        provider="llm",
        translation=translation,
    )


def _rules_plan(
    original: str,
    query_en: str,
    translation: Optional[Dict[str, Any]],
    error: Optional[str],
) -> QueryPlan:
    keywords = extract_keywords(query_en)
    openalex_queries = _dedupe([query_en, " ".join(keywords)])[:4]
    openalex_queries = [q for q in openalex_queries if q] or [query_en]

    arxiv_queries = []
    if keywords:
        arxiv_queries.append(_arxiv_from_keywords(keywords[:5]))
        if len(keywords) > 3:
            arxiv_queries.append(_arxiv_from_keywords(keywords[:3]))
    arxiv_queries = _dedupe([q for q in arxiv_queries if q])[:4]

    return QueryPlan(
        original=original,
        query_en=query_en,
        keywords=keywords,
        synonyms=[],
        subquestions=[],
        openalex_query=openalex_queries[0],
        arxiv_query=arxiv_queries[0] if arxiv_queries else "",
        openalex_queries=openalex_queries,
        arxiv_queries=arxiv_queries,
        provider="rules",
        error=error,
        translation=translation,
    )


def _arxiv_from_keywords(keywords: List[str]) -> str:
    terms = [re.sub(r"[^a-z0-9\-]", "", k.lower()) for k in keywords]
    terms = [t for t in terms if t]
    return " AND ".join(f"all:{t}" for t in terms)


def _clean_list(value: Any) -> List[str]:
    if not isinstance(value, list):
        return []
    return [str(item).strip() for item in value if str(item).strip()]


def _dedupe(items: List[str]) -> List[str]:
    seen = set()
    result = []
    for item in items:
        key = item.lower()
        if key not in seen:
            seen.add(key)
            result.append(item)
    return result
