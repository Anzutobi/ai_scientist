# -*- coding: utf-8 -*-
"""证据质量分级。

核心原则：DOI + 摘要不等于高质量。优先看是否经过同行评审、是否预印本/撤稿。
"""

from __future__ import annotations

from typing import Tuple

from .search import Paper


def assess_quality(paper: Paper) -> Tuple[str, str]:
    """返回 (quality, reason)，quality ∈ high / medium / low。"""
    if paper.is_retracted:
        return "low", "retracted"

    if paper.peer_reviewed is True:
        if paper.abstract:
            venue = paper.venue_type or "peer-reviewed venue"
            return "high", f"peer-reviewed ({venue}) with abstract"
        return "medium", "peer-reviewed but abstract missing"

    if paper.peer_reviewed is False or paper.is_preprint:
        return "low", "preprint/repository, not peer-reviewed"

    if paper.doi and paper.abstract:
        return "medium", "peer-review status unknown; DOI and abstract present"

    if paper.abstract:
        return "low", "peer-review status unknown; no DOI"

    return "low", "insufficient metadata"
