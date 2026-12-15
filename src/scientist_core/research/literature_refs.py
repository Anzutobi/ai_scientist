"""按假设引用选取可追溯的全文基准信息。"""
import json
from pathlib import Path

from ..capabilities.search import normalize_doi


def benchmark_rows(fulltext: Path, abstracts: Path, references: list[str], *,
                   metric_refs: set[str] | None = None) -> list[dict]:
    """把摘要证据 ID 关联到 DOI 或论文 URL，并返回少量基准原文。"""
    ids = set(references)
    urls = set()
    if abstracts.is_file():
        for line in abstracts.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            if row.get("evidence_id") in ids:
                source = row.get("source", {})
                doi = normalize_doi(source.get("doi"))
                if doi:
                    ids.add("doi:" + doi)
                if source.get("url"):
                    urls.add(source["url"])
    selected, metric_rows = [], []
    metric_refs = metric_refs or set()
    for line in fulltext.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if row["paper_id"] in metric_refs:
            metric_rows.append(row)
            continue
        if len(selected) >= 4 or row["paper_id"] not in ids and row["source_url"] not in urls:
            continue
        fields = row.get("fields", {})
        selected.append({
            "paper_id": row["paper_id"], "source_url": row["source_url"], "title": row["title"],
            "fields": {key: fields.get(key, [])[:2] for key in (
                "baselines", "datasets", "metrics", "experimental_design", "reported_results",
            )},
        })
    return [*selected, *metric_rows]
