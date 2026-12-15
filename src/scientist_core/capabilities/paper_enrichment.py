"""把全文深读结果转成带逐字段原文位置的 PaperEvidence。"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List

from ..contracts.loader import now_iso
from .deep_read import DeepReadResult

EVIDENCE_FIELDS = (
    "methods",
    "baselines",
    "datasets",
    "metrics",
    "experimental_design",
    "reported_results",
    "limitations",
)


def build_paper_evidence(result: DeepReadResult) -> Dict[str, Any]:
    """将已验证的全文引文归入字段，未找到证据的字段保留在 unknown_fields。"""
    fields: Dict[str, List[Dict[str, Any]]] = {name: [] for name in EVIDENCE_FIELDS}
    for item in result.field_evidence:
        field_name = item.get("field")
        if field_name not in fields:
            continue
        row = {
            "value": item["value"],
            "quote": item["quote"],
            "locator": item["locator"],
            "evidence_level": "FULLTEXT_QUOTED",
        }
        if field_name == "metrics" and item.get("metric_details"):
            row["metric_details"] = item["metric_details"]
        fields[field_name].append(row)

    unknown = [name for name, items in fields.items() if not items]
    if result.status == "unavailable":
        extraction_status = "UNAVAILABLE"
    elif result.status == "ok" and not unknown:
        extraction_status = "FULLTEXT_EXTRACTED"
    else:
        extraction_status = "PARTIAL"

    return {
        "paper_id": result.paper_key,
        "title": result.title,
        "source_url": result.fulltext_url or result.url,
        "fulltext_status": result.status,
        "extraction_status": extraction_status,
        "fields": fields,
        "unknown_fields": unknown,
        "extracted_at": now_iso(),
    }


def enrichment_summary(items: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    """统计可引用字段和缺失字段，供 PLAN 判断检索信息是否足够。"""
    rows = list(items)
    covered = {name: False for name in EVIDENCE_FIELDS}
    for row in rows:
        fields = row.get("fields", {})
        for name in EVIDENCE_FIELDS:
            covered[name] = covered[name] or bool(fields.get(name))
    return {
        "paper_count": len(rows),
        "covered_fields": [name for name, present in covered.items() if present],
        "missing_fields": [name for name, present in covered.items() if not present],
        "unknown_fields": sorted({
            name for row in rows for name in row.get("unknown_fields", [])
        }),
    }
