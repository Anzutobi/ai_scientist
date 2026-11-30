# -*- coding: utf-8 -*-
"""PLAN 的证据评估。

分两层：
1. search_sufficient：文献数量 / 关键词覆盖 / 质量——只说明“检索够了”；
2. decision_ready：是否至少有一条支持/反驳，以及 baseline / method / data / metric
   四个方案决策维度是否全部覆盖——说明“能支撑方案决策”。

“文献多”不等于“证据够”。
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Sequence

from .search import STOPWORDS

TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9\-]+")

POSITIVE_CUES = (
    "improve", "outperform", "better", "increase", "effective", "gain",
    "achiev", "higher", "reduc", "stronger",
)
NEGATIVE_CUES = (
    "no improvement", "not improve", "fail", "worse", "degrade", "hurt",
    "ineffective", "negative", "does not", "cannot", "no effect", "limitation",
)
DIMENSION_TERMS = {
    "method": (
        "method", "approach", "algorithm", "model", "architecture", "framework",
        "technique", "propose", "proposed", "network", "gnn", "mlp",
    ),
    "baseline": (
        "baseline", "compared", "comparison", "against", "control", "vanilla",
        "standard", "outperform",
    ),
    "data": (
        "dataset", "data", "corpus", "benchmark", "split", "sample",
        "training set", "test set",
    ),
    "metric": (
        "accuracy", "f1", "auc", "precision", "recall", "metric", "evaluation",
        "error rate", "error",
    ),
}
DIMENSION_FIELDS = {
    "method": "methods",
    "baseline": "baselines",
    "data": "datasets",
    "metric": "metrics",
}


@dataclass(frozen=True)
class SufficiencyReport:
    search_sufficient: bool
    decision_ready: bool
    score: float
    evidence_count: int
    usable_count: int
    coverage: float
    support_count: int
    refute_count: int
    inconclusive_count: int
    dimensions: Dict[str, bool]
    missing_keywords: List[str]
    missing_dimensions: List[str]
    reasons: List[str]

    @property
    def sufficient(self) -> bool:
        return self.decision_ready

    def to_dict(self) -> Dict[str, Any]:
        return {
            "search_sufficient": self.search_sufficient,
            "decision_ready": self.decision_ready,
            "sufficient": self.decision_ready,
            "score": round(self.score, 4),
            "evidence_count": self.evidence_count,
            "usable_count": self.usable_count,
            "coverage": round(self.coverage, 4),
            "support_count": self.support_count,
            "refute_count": self.refute_count,
            "inconclusive_count": self.inconclusive_count,
            "dimensions": dict(self.dimensions),
            "missing_keywords": list(self.missing_keywords),
            "missing_dimensions": list(self.missing_dimensions),
            "reasons": list(self.reasons),
        }


def evaluate(
    evidence: Iterable[Dict[str, Any]],
    query_plan: Dict[str, Any] | None,
    deep_reads: Optional[Sequence[Dict[str, Any]]] = None,
    min_evidence: int = 5,
    min_coverage: float = 0.5,
) -> SufficiencyReport:
    rows = list(evidence)
    count = len(rows)
    keywords = [
        str(item).strip()
        for item in ((query_plan or {}).get("keywords") or [])
        if str(item).strip()
    ]
    keyword_tokens = set()
    for keyword in keywords:
        keyword_tokens.update(_tokens(keyword))
    if not keyword_tokens:
        keyword_tokens.update(_tokens(str((query_plan or {}).get("query_en") or "")))

    text_tokens = set()
    for row in rows:
        text_tokens.update(_tokens(f"{row.get('claim', '')} {row.get('title', '')}"))

    missing: List[str] = []
    for keyword in keywords:
        phrase_tokens = _tokens(keyword)
        if phrase_tokens and not phrase_tokens.issubset(text_tokens):
            missing.append(keyword)
    coverage = 1.0 - len(missing) / len(keywords) if keywords else (1.0 if count else 0.0)

    usable = sum(1 for row in rows if row.get("quality") in ("high", "medium"))
    usable_ratio = usable / count if count else 0.0
    required_usable = max(1, math.ceil(0.4 * count)) if count else 0

    stances = [_stance(row, keyword_tokens) for row in rows]
    support = stances.count("supports")
    refute = stances.count("refutes")
    inconclusive = stances.count("inconclusive")

    dimensions = _dimensions(rows, deep_reads or [])
    missing_dimensions = [name for name, covered in dimensions.items() if not covered]
    dimensions_covered = sum(1 for covered in dimensions.values() if covered)

    search_sufficient = (
        count >= min_evidence and coverage >= min_coverage and usable >= required_usable
    )
    decision_ready = (
        search_sufficient
        and (support + refute) > 0
        and dimensions_covered == len(DIMENSION_TERMS)
    )

    reasons: List[str] = []
    if count < min_evidence:
        reasons.append(f"evidence {count} < {min_evidence}")
    if coverage < min_coverage:
        reasons.append(f"keyword coverage {coverage:.2f} < {min_coverage:.2f}")
    if usable < required_usable:
        reasons.append(f"usable quality {usable} < {required_usable}")
    if support + refute == 0:
        reasons.append("no evidence supports or refutes the question")
    if missing_dimensions:
        reasons.append("missing decision dimensions: " + ", ".join(missing_dimensions))
    if decision_ready:
        reasons.append("enough evidence for plan-level decisions")

    score = (
        0.3 * min(count / max(1, min_evidence), 1.0)
        + 0.2 * coverage
        + 0.2 * usable_ratio
        + 0.2 * (dimensions_covered / len(DIMENSION_TERMS))
        + 0.1 * (1.0 if support + refute > 0 else 0.0)
    )

    return SufficiencyReport(
        search_sufficient=search_sufficient,
        decision_ready=decision_ready,
        score=score,
        evidence_count=count,
        usable_count=usable,
        coverage=coverage,
        support_count=support,
        refute_count=refute,
        inconclusive_count=inconclusive,
        dimensions=dimensions,
        missing_keywords=missing,
        missing_dimensions=missing_dimensions,
        reasons=reasons,
    )


def _stance(row: Dict[str, Any], keyword_tokens: set[str]) -> str:
    raw = str(row.get("stance") or "").lower()
    if raw in ("supports", "refutes"):
        return raw
    text = f"{row.get('claim', '')} {row.get('title', '')}".lower()
    if not (keyword_tokens & _tokens(text)):
        return "inconclusive"
    if any(cue in text for cue in NEGATIVE_CUES):
        return "refutes"
    if any(cue in text for cue in POSITIVE_CUES):
        return "supports"
    return "inconclusive"


def _dimensions(
    rows: Sequence[Dict[str, Any]], deep_reads: Sequence[Dict[str, Any]]
) -> Dict[str, bool]:
    text = " ".join(
        f"{row.get('claim', '')} {row.get('title', '')}" for row in rows
    ).lower()
    covered = {
        name: any(term in text for term in terms)
        for name, terms in DIMENSION_TERMS.items()
    }
    for item in deep_reads:
        if item.get("status") != "ok":
            continue
        for dimension, field in DIMENSION_FIELDS.items():
            if item.get(field):
                covered[dimension] = True
    return covered


def _tokens(text: str) -> set[str]:
    return {token for token in TOKEN_RE.findall((text or "").lower()) if token not in STOPWORDS}
