"""构建只依赖文献的报告并核对报告引用。"""
from pathlib import Path
from urllib.parse import urlsplit

from ..contracts.loader import ContractError, read_json, validate_artifact, write_json_atomic

REPORT_PATH = "plan/knowledge_report.json"
MARKDOWN_PATH = "paper/knowledge_report.md"


def evidence_sources(evidence: list[dict], enrichments: list[dict]) -> tuple[dict, list[dict]]:
    """从已有证据提取来源信息，引用地址与原文定位由代码提供。"""
    sources, rows = {}, []
    for row in evidence:
        source = row.get("source", {})
        url = source.get("url") or ("https://doi.org/" + source["doi"] if source.get("doi") else "")
        if not all(row.get(key) for key in ("evidence_id", "title", "quote", "locator")) or not _http(url):
            continue
        identifier = row["evidence_id"]
        level = "ABSTRACT" if row["locator"].lower().startswith("abstract") else "SOURCE_EXCERPT"
        sources[identifier] = {
            "title": row["title"], "url": url, "year": row.get("year"), "evidence_level": level,
            "locators": [row["locator"]],
        }
        rows.append({**sources[identifier], "id": identifier, "claim": row["claim"], "quote": row["quote"],
                     "quality": row.get("quality")})
    years = {item["url"]: item["year"] for item in sources.values()}
    for row in enrichments:
        url = row["source_url"]
        fields = {key: [item for item in items if item["evidence_level"] == "FULLTEXT_QUOTED"]
                  for key, items in row["fields"].items()}
        locators = sorted({item["locator"] for items in fields.values() for item in items if item["locator"]})
        if not locators or not _http(url):
            continue
        identifier = row["paper_id"]
        sources[identifier] = {
            "title": row["title"], "url": url, "year": years.get(url),
            "evidence_level": "FULLTEXT_QUOTED", "locators": locators,
        }
        rows.append({**sources[identifier], "id": identifier, "fields": fields})
    return sources, rows


def _http(url: str) -> bool:
    if any(char.isspace() or char in "<>" for char in url):
        return False
    try:
        parts = urlsplit(url)
        return parts.scheme in {"https", "http"} and bool(parts.hostname)
    except ValueError:
        return False


def _claims(report: dict) -> list[dict]:
    return [
        *([report["summary"]] if report["summary"] else []),
        *(item for dimension in report["comparison_dimensions"] for item in dimension["items"]),
        *report["recommendations"],
    ]


def report_references(report: dict) -> set[str]:
    return {ref for item in _claims(report) for ref in item["evidence_refs"]}


def validate_knowledge_report(report: dict) -> None:
    validate_artifact("knowledge_report", report)
    if report_references(report) != set(report["sources"]):
        raise ContractError("知识报告引用与来源清单不一致")


def load_knowledge_report(root: Path) -> dict:
    value = read_json(root / REPORT_PATH)
    validate_knowledge_report(value)
    return value


def save_knowledge_report(root, brief, evidence, enrichments, synthesize) -> dict:
    if (root / REPORT_PATH).exists():
        return load_knowledge_report(root)
    sources, rows = evidence_sources(evidence, enrichments)
    rows = rows[:24]
    sources = {row["id"]: sources[row["id"]] for row in rows}
    if rows:
        body = synthesize(brief, rows)
    else:
        body = {"summary": None, "comparison_dimensions": [], "recommendations": [],
                "limitations": ["当前没有带出处和原文定位的证据。"],
                "unanswered_questions": [brief.research_question]}
    report = {
        **body, "mode": "KNOWLEDGE_SYNTHESIS", "question": brief.research_question,
        "verification_status": "LITERATURE_ONLY", "sources": sources,
    }
    validate_artifact("knowledge_report", report)
    refs = report_references(report)
    if not refs <= sources.keys():
        raise ContractError("知识报告引用了未提供的证据 · " + ", ".join(sorted(refs - sources.keys())))
    report["sources"] = {key: sources[key] for key in sorted(refs)}
    write_json_atomic(root / REPORT_PATH, report)
    return report
