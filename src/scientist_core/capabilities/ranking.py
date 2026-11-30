# -*- coding: utf-8 -*-
"""候选文献的二次排序。

多查询会带来重复与噪声；这里按“标题/摘要对关键词的覆盖度”重新打分，
标题命中的权重高于摘要，短语命中额外加分。
"""

from __future__ import annotations

import math
import re
from typing import Iterable, List, Sequence, Tuple

from .search import STOPWORDS, Paper

TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9\-]+")


def rank_papers(
    papers: Iterable[Paper],
    keywords: Sequence[str],
    queries: Sequence[str] = (),
) -> List[Tuple[float, Paper]]:
    """返回 (score, paper) 列表，按分数降序、年份降序排列。

    先用关键词（为空时退回查询词），按候选集内的文档频率做加权，
    避免 "tabular" / "training" 这类高频词主导排序。
    """
    papers = list(papers)
    terms = _terms(list(keywords) or list(queries))
    phrases = [k.strip().lower() for k in keywords if k.strip()]

    if not terms:
        papers.sort(key=lambda p: (p.year or 0), reverse=True)
        return [(0.0, paper) for paper in papers]

    doc_freq = {term: 0 for term in terms}
    for paper in papers:
        tokens = _tokenize(f"{paper.title} {paper.abstract}")
        for term in terms:
            if term in tokens:
                doc_freq[term] += 1

    total_docs = max(1, len(papers))
    weights = {term: math.log((total_docs + 1) / (doc_freq[term] + 1)) + 1.0 for term in terms}
    total_weight = sum(weights.values())

    scored: List[Tuple[float, Paper]] = []
    for paper in papers:
        title_tokens = _tokenize(paper.title)
        abstract_tokens = _tokenize(paper.abstract)
        title_cov = sum(weights[t] for t in terms if t in title_tokens) / total_weight
        abstract_cov = sum(weights[t] for t in terms if t in abstract_tokens) / total_weight
        phrase_bonus = sum(1 for phrase in phrases if phrase in paper.title.lower())
        score = 0.75 * title_cov + 0.25 * abstract_cov + 0.1 * phrase_bonus
        scored.append((score, paper))

    scored.sort(key=lambda item: (-item[0], -(item[1].year or 0)))
    return scored


def _terms(texts: Sequence[str]) -> set[str]:
    terms: set[str] = set()
    for text in texts:
        terms.update(_tokenize(text))
    return terms


def _tokenize(text: str) -> set[str]:
    return {token for token in TOKEN_RE.findall((text or "").lower()) if token not in STOPWORDS}
