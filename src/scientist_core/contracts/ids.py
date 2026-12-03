# -*- coding: utf-8 -*-
"""ID 生成与校验。

规则见 ``docs/07-contracts.md``：

    run       YYYY-MM-DD-NNN
    evidence  ev-###
    issue     iss-###
    case      case-###
    factor    fac-###
    claim     c-###
    proposal  p-###
    memory    m-####
    cell      c##
"""

from __future__ import annotations

import re
from datetime import date
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping

RUN_ID_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})-(\d{3})$")

# artifact -> (prefix, minimum width, field name, separator)
ID_SPECS = {
    "evidence": ("ev", 3, "evidence_id", "-"),
    "issue": ("iss", 3, "issue_id", "-"),
    "case": ("case", 3, "case_id", "-"),
    "factor": ("fac", 3, "factor_id", "-"),
    "claim": ("c", 3, "claim_id", "-"),
    "proposal": ("p", 3, "proposal_id", "-"),
    "memory": ("m", 4, "memory_id", "-"),
    "cell": ("c", 2, "cell_id", ""),
}

ID_PATTERNS = {
    name: re.compile(rf"^{re.escape(prefix)}{re.escape(sep)}(\d{{{width},}})$")
    for name, (prefix, width, _field, sep) in ID_SPECS.items()
}


def next_run_id(runs_root: Path, today: date | None = None) -> str:
    """返回当天下一个可用的 run_id，例如 ``2026-11-24-003``。"""
    day = (today or date.today()).isoformat()
    used = 0
    if runs_root.is_dir():
        for child in runs_root.iterdir():
            if not child.is_dir():
                continue
            m = RUN_ID_RE.match(child.name)
            if m and m.group(1) == day:
                used = max(used, int(m.group(2)))
    return f"{day}-{used + 1:03d}"


def is_run_id(value: str) -> bool:
    return bool(RUN_ID_RE.match(value))


def next_id(artifact: str, existing: Iterable[Any]) -> str:
    """根据已有 ID（字符串或含 id 字段的 dict）生成下一个 ID。"""
    if artifact not in ID_SPECS:
        raise ValueError(f"unknown artifact: {artifact}")
    prefix, width, field, sep = ID_SPECS[artifact]
    pattern = ID_PATTERNS[artifact]

    used = 0
    for value in _iter_ids(existing, field):
        m = pattern.match(value)
        if m:
            used = max(used, int(m.group(1)))
    return f"{prefix}{sep}{used + 1:0{width}d}"


def next_evidence_id(existing: Iterable[Any]) -> str:
    return next_id("evidence", existing)


def next_issue_id(existing: Iterable[Any]) -> str:
    return next_id("issue", existing)


def next_case_id(existing: Iterable[Any]) -> str:
    return next_id("case", existing)


def next_factor_id(existing: Iterable[Any]) -> str:
    return next_id("factor", existing)


def next_claim_id(existing: Iterable[Any]) -> str:
    return next_id("claim", existing)


def next_proposal_id(existing: Iterable[Any]) -> str:
    return next_id("proposal", existing)


def next_memory_id(existing: Iterable[Any]) -> str:
    return next_id("memory", existing)


def next_cell_id(existing: Iterable[Any]) -> str:
    return next_id("cell", existing)


def is_evidence_id(value: str) -> bool:
    return bool(ID_PATTERNS["evidence"].match(value))


def is_issue_id(value: str) -> bool:
    return bool(ID_PATTERNS["issue"].match(value))


def is_case_id(value: str) -> bool:
    return bool(ID_PATTERNS["case"].match(value))


def is_factor_id(value: str) -> bool:
    return bool(ID_PATTERNS["factor"].match(value))


def is_claim_id(value: str) -> bool:
    return bool(ID_PATTERNS["claim"].match(value))


def is_proposal_id(value: str) -> bool:
    return bool(ID_PATTERNS["proposal"].match(value))


def is_memory_id(value: str) -> bool:
    return bool(ID_PATTERNS["memory"].match(value))


def is_cell_id(value: str) -> bool:
    return bool(ID_PATTERNS["cell"].match(value))


def _iter_ids(existing: Iterable[Any], field: str) -> Iterator[str]:
    for item in existing:
        value = item.get(field) if isinstance(item, Mapping) else item
        if value is not None:
            yield str(value)
