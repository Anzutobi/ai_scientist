# -*- coding: utf-8 -*-
"""深度阅读：抓取全文并抽取“方法 / 实验对比设计”。

优先 arXiv HTML（结构化、无需 PDF 依赖），其次 PDF（pypdf 已安装时）。
拿不到全文时返回 unavailable，不阻塞流水线。
"""

from __future__ import annotations

import io
import json
import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any, Callable, Dict, List, Optional
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from . import llm
from .search import Paper
from .skills import skill_context_for

USER_AGENT = "scientist_core/0.1 (research orchestration skeleton)"
ARXIV_RE = re.compile(r"arxiv\.org/(?:abs|pdf)/([^?#]+?)(?:\.pdf)?$", re.I)
HEADING_RE = re.compile(
    r"^\s*(?:\d+(?:\.\d+)*\.?\s+)?"
    r"(abstract|introduction|related work|background|method(?:s|ology)?|approach|"
    r"experimental setup|experiments?|evaluation|results?|analysis|ablation(?:s)?|"
    r"discussion|conclusions?|limitations)\b.*$",
    re.I,
)
USEFUL_SECTIONS = ("method", "approach", "experimental", "experiment", "evaluation", "result", "ablation")

SYSTEM_PROMPT = """You read method and experiment sections of a paper.
Return JSON only:
{"methods": [], "baselines": [], "datasets": [], "metrics": [], "reported_results": [],
 "experimental_design": [], "useful_methods": [], "limitations": [],
 "field_evidence": [{"field": "baselines", "value": "...", "quote": "exact text from the paper"}]}
For a metrics evidence item, optionally include metric_details. Map each supported key to
{"text": "...", "basis": "REPORTED|INFERRED|UNCONFIRMED"}. Use the quoted evidence to support the detail.
Keys: definition, variables, input_requirements, task_types, prerequisites, edge_cases, aggregation,
range, direction, experiment_context, reference_implementation. Mark inferences explicitly and omit external knowledge.

Rules:
- Use only the provided text; no external knowledge.
- Each list has at most 5 short items.
- experimental_design: comparisons, ablations, controls, evaluation protocol.
- useful_methods: methods or design choices that could be reused in a new experiment.
- Do not invent numbers, datasets, or citations.
- For each extracted method, baseline, dataset, metric, result, or limitation, include a field_evidence item with a verbatim quote from the supplied text.
- Omit a field_evidence item when the exact supporting text is unavailable.
- Do not include explanations or markdown.

detailed thinking off
"""


class FullTextError(RuntimeError):
    pass


@dataclass
class FullText:
    text: str
    source: str
    url: str
    error: Optional[str] = None


@dataclass
class DeepReadResult:
    paper_key: str
    title: str
    url: str
    status: str  # ok / unavailable / error
    provider: str
    methods: List[str] = field(default_factory=list)
    baselines: List[str] = field(default_factory=list)
    datasets: List[str] = field(default_factory=list)
    metrics: List[str] = field(default_factory=list)
    reported_results: List[str] = field(default_factory=list)
    experimental_design: List[str] = field(default_factory=list)
    useful_methods: List[str] = field(default_factory=list)
    limitations: List[str] = field(default_factory=list)
    sections: List[Dict[str, str]] = field(default_factory=list)
    error: Optional[str] = None
    field_evidence: List[Dict[str, Any]] = field(default_factory=list)
    fulltext_url: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "paper_key": self.paper_key,
            "title": self.title,
            "url": self.url,
            "status": self.status,
            "provider": self.provider,
            "methods": list(self.methods),
            "baselines": list(self.baselines),
            "datasets": list(self.datasets),
            "metrics": list(self.metrics),
            "reported_results": list(self.reported_results),
            "experimental_design": list(self.experimental_design),
            "useful_methods": list(self.useful_methods),
            "limitations": list(self.limitations),
            "sections": list(self.sections),
            "field_evidence": list(self.field_evidence),
            "fulltext_url": self.fulltext_url,
            "error": self.error,
        }

    def to_markdown(self) -> str:
        lines = [f"# Deep read: {self.title}", "", f"- status: {self.status}", f"- provider: {self.provider}", ""]
        for label, values in (
            ("Methods", self.methods),
            ("Baselines", self.baselines),
            ("Datasets", self.datasets),
            ("Metrics", self.metrics),
            ("Reported results", self.reported_results),
            ("Experimental design", self.experimental_design),
            ("Useful methods", self.useful_methods),
            ("Limitations", self.limitations),
        ):
            lines.append(f"## {label}")
            lines.extend(f"- {item}" for item in values) if values else lines.append("- (none)")
            lines.append("")
        if self.error:
            lines.extend([f"> {self.error}", ""])
        return "\n".join(lines)


def fetch_fulltext(
    paper: Paper,
    timeout: float = 30.0,
    max_chars: int = 200_000,
    fetch_text: Optional[Callable[[str, float], str]] = None,
    fetch_bytes: Optional[Callable[[str, float], bytes]] = None,
) -> FullText:
    text_fn = fetch_text or _fetch_text
    bytes_fn = fetch_bytes or _fetch_bytes
    errors: List[str] = []

    for url, kind in _urls(paper):
        try:
            if kind == "html":
                html = text_fn(url, timeout)
                text = _html_to_text(html)
            else:
                data = bytes_fn(url, timeout)
                text = _pdf_to_text(data)
            text = text[:max_chars]
            if len(text) < 50:
                errors.append(f"{url}: too little text")
                continue
            return FullText(text=text, source=kind, url=url)
        except (FullTextError, HTTPError, URLError, TimeoutError, OSError) as exc:
            errors.append(f"{url}: {exc}")

    return FullText(text="", source="", url="", error="; ".join(errors) or "no full-text source")


def deep_read(
    paper: Paper,
    chat: Optional[Callable[[List[Dict[str, str]]], Dict[str, Any]]] = None,
    use_llm: Optional[bool] = None,
    timeout: float = 30.0,
    fetch_text: Optional[Callable[[str, float], str]] = None,
    fetch_bytes: Optional[Callable[[str, float], bytes]] = None,
    skill_context_text: Optional[str] = None,
) -> DeepReadResult:
    full = fetch_fulltext(
        paper, timeout=timeout, fetch_text=fetch_text, fetch_bytes=fetch_bytes
    )
    if full.error or not full.text:
        return DeepReadResult(
            paper_key=_paper_key(paper),
            title=paper.title,
            url=paper.url,
            status="unavailable",
            provider="none",
            error=full.error,
        )

    sections = split_sections(full.text)
    excerpt = select_excerpt(sections, max_chars=12_000)

    if use_llm is None:
        use_llm = llm.is_configured()
    if use_llm:
        if skill_context_text is None:
            # 深读是论文方法抽取任务，不应按 PLAN 阶段注入实验设计 Skill。
            skill_context_text = skill_context_for("LIT", purpose="method_extraction", max_chars=3000)
        try:
            chat_fn = chat or (lambda messages: llm.chat_json(messages, enable_thinking=False))
            payload = chat_fn(_messages(paper, excerpt, skill_context_text))
            return _from_payload(paper, payload, sections, provider="llm", source_text=full.text,
                                 fulltext_url=full.url)
        except Exception as exc:
            return _from_payload(
                paper, {}, sections, provider="sections", source_text=full.text,
                fulltext_url=full.url, error=f"llm: {exc}"
            )

    return _from_payload(paper, {}, sections, provider="sections", source_text=full.text, fulltext_url=full.url)


def split_sections(text: str) -> List[Dict[str, str]]:
    sections: List[Dict[str, str]] = []
    current = {"name": "preamble", "lines": []}
    for line in text.splitlines():
        if HEADING_RE.match(line.strip()):
            if current["lines"] or current["name"] != "preamble":
                sections.append(
                    {"name": current["name"], "text": "\n".join(current["lines"]).strip()}
                )
            current = {"name": line.strip(), "lines": []}
        else:
            current["lines"].append(line)
    if current["lines"] or current["name"] != "preamble":
        sections.append({"name": current["name"], "text": "\n".join(current["lines"]).strip()})
    sections = [section for section in sections if section["text"]]
    return sections or [{"name": "full text", "text": text.strip()}]


def select_excerpt(sections: List[Dict[str, str]], max_chars: int = 12_000) -> str:
    selected = [
        section
        for section in sections
        if any(keyword in section["name"].lower() for keyword in USEFUL_SECTIONS)
    ]
    if not selected:
        selected = sections[:3]
    parts = []
    used = 0
    for section in selected:
        block = f"\n\n## {section['name']}\n{section['text']}"
        if used + len(block) > max_chars:
            block = block[: max(0, max_chars - used)]
        if block.strip():
            parts.append(block)
            used += len(block)
        if used >= max_chars:
            break
    return "".join(parts).strip()


def _messages(paper: Paper, excerpt: str, skill_context_text: str = "") -> List[Dict[str, str]]:
    return [
        {"role": "system", "content": SYSTEM_PROMPT + (skill_context_text or "")},
        {
            "role": "user",
            "content": json.dumps(
                {"title": paper.title, "venue": paper.venue, "text": excerpt},
                ensure_ascii=False,
            ),
        },
    ]


def _from_payload(
    paper: Paper,
    payload: Dict[str, Any],
    sections: List[Dict[str, str]],
    provider: str,
    source_text: str = "",
    fulltext_url: str = "",
    error: Optional[str] = None,
) -> DeepReadResult:
    def items(key: str) -> List[str]:
        values = payload.get(key) if isinstance(payload, dict) else None
        if not isinstance(values, list):
            return []
        return [str(item).strip() for item in values if str(item).strip()][:5]

    methods = items("methods")
    experimental_design = items("experimental_design")
    field_evidence = _verified_field_evidence(payload, source_text, sections)
    status = "ok" if provider == "llm" and (methods or experimental_design) else "partial"

    return DeepReadResult(
        paper_key=_paper_key(paper),
        title=paper.title,
        url=paper.url,
        status=status,
        provider=provider,
        methods=methods,
        baselines=items("baselines"),
        datasets=items("datasets"),
        metrics=items("metrics"),
        reported_results=items("reported_results"),
        experimental_design=experimental_design,
        useful_methods=items("useful_methods"),
        limitations=items("limitations"),
        sections=[{"name": s["name"], "text": s["text"][:1000]} for s in sections[:8]],
        field_evidence=field_evidence,
        error=error,
        fulltext_url=fulltext_url,
    )


def _verified_field_evidence(
    payload: Dict[str, Any], source_text: str, sections: List[Dict[str, str]]
) -> List[Dict[str, Any]]:
    """仅保留能在全文中找到逐字引文的结构化字段及位置。"""
    items = payload.get("field_evidence") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return []
    allowed = {
        "methods", "baselines", "datasets", "metrics", "experimental_design",
        "reported_results", "limitations",
    }
    normalized_text = _normalize_source_text(source_text)
    verified = []
    seen = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        field_name = str(item.get("field") or "").strip()
        value = str(item.get("value") or "").strip()
        quote = str(item.get("quote") or "").strip()
        normalized_quote = _normalize_source_text(quote)
        if (
            field_name not in allowed
            or len(value) < 2
            or len(normalized_quote) < 12
            or normalized_quote not in normalized_text
        ):
            continue
        identity = (field_name, value.casefold(), normalized_quote)
        if identity in seen:
            continue
        seen.add(identity)
        verified_item = {
            "field": field_name, "value": value, "quote": quote,
            "locator": _locate_quote(source_text, quote, sections),
        }
        details = item.get("metric_details")
        if field_name == "metrics" and isinstance(details, dict):
            allowed_details = {"definition", "variables", "input_requirements", "task_types", "prerequisites",
                               "edge_cases", "aggregation", "range", "direction", "experiment_context",
                               "reference_implementation"}
            detail_rows = {
                key: {"basis": detail["basis"], "text": detail["text"].strip()[:1200]}
                for key, detail in details.items()
                if key in allowed_details and isinstance(detail, dict)
                and detail.get("basis") in ("REPORTED", "INFERRED", "UNCONFIRMED")
                and isinstance(detail.get("text"), str) and detail["text"].strip()
            }
            if detail_rows:
                verified_item["metric_details"] = detail_rows
        verified.append(verified_item)
    return verified[:40]


def _normalize_source_text(text: str) -> str:
    """统一空白符，便于验证 PDF/HTML 文本中的原句。"""
    return " ".join((text or "").split()).casefold()


def _locate_quote(text: str, quote: str, sections: List[Dict[str, str]]) -> str:
    """优先定位 PDF 页码，其次使用真实章节或提取文本行号。"""
    normalized_quote = _normalize_source_text(quote)
    pages = re.split(r"\[\[PAGE (\d+)\]\]", text)
    for number, page in zip(pages[1::2], pages[2::2]):
        if normalized_quote in _normalize_source_text(page):
            return "page:" + number
    for section in sections:
        if section["name"] not in {"preamble", "full text"} and normalized_quote in _normalize_source_text(section["text"]):
            return "section:" + section.get("name", "unknown")
    tokens = normalized_quote.split()
    match = re.search(r"\s+".join(map(re.escape, tokens)), text.casefold())
    return f"line:{text.count(chr(10), 0, match.start()) + 1}" if match else "fulltext"


def _urls(paper: Paper) -> List[tuple[str, str]]:
    urls: List[tuple[str, str]] = []
    if paper.html_url:
        urls.append((paper.html_url, "html"))
    if paper.url and paper.url.startswith(("https://", "http://")) and not paper.url.lower().endswith(".pdf"):
        urls.append((paper.url, "html"))
    arxiv_id = _arxiv_id(paper.url) or _arxiv_id(paper.pdf_url or "")
    if arxiv_id:
        urls.append((f"https://arxiv.org/html/{arxiv_id}", "html"))
        urls.append((f"https://ar5iv.labs.arxiv.org/html/{arxiv_id}", "html"))
    if paper.pdf_url:
        urls.append((paper.pdf_url, "pdf"))
    if paper.url.lower().endswith(".pdf"):
        urls.append((paper.url, "pdf"))
    return _dedupe_urls(urls)


def _dedupe_urls(items: List[tuple[str, str]]) -> List[tuple[str, str]]:
    seen = set()
    result = []
    for url, kind in items:
        if url and url not in seen:
            seen.add(url)
            result.append((url, kind))
    return result


def _arxiv_id(url: str) -> Optional[str]:
    match = ARXIV_RE.search(url or "")
    return match.group(1) if match else None


def _html_to_text(html: str) -> str:
    parser = _TextParser()
    try:
        parser.feed(html)
        parser.close()
    except Exception:
        pass
    return "\n".join(line for line in parser.lines if line.strip())


def _pdf_to_text(data: bytes) -> str:
    if not isinstance(data, (bytes, bytearray)) or b"%PDF-" not in data[:1024]:
        raise FullTextError("downloaded response is not a PDF: missing %PDF- header")
    if b"%%EOF" not in data[-1024:]:
        raise FullTextError("truncated PDF response: missing %%EOF marker")
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise FullTextError("pypdf not installed") from exc
    try:
        reader = PdfReader(io.BytesIO(data))
        pages = []
        for page_number, page in enumerate(reader.pages[:60], start=1):
            try:
                page_text = page.extract_text() or ""
                pages.append(f"[[PAGE {page_number}]]\n{page_text}")
            except Exception:
                continue
    except Exception as exc:
        raise FullTextError(f"invalid or truncated PDF ({type(exc).__name__}): {exc}") from exc
    return "\n".join(pages)


def _fetch_text(url: str, timeout: float) -> str:
    request = Request(url, headers={"User-Agent": USER_AGENT, "Accept": "text/html,*/*"})
    with urlopen(request, timeout=timeout) as response:
        return response.read().decode("utf-8", errors="replace")


def _fetch_bytes(url: str, timeout: float) -> bytes:
    request = Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/pdf"})
    with urlopen(request, timeout=timeout) as response:
        return response.read()


def _paper_key(paper: Paper) -> str:
    if paper.doi:
        return "doi:" + paper.doi.lower()
    return "title:" + re.sub(r"[^a-z0-9]+", "", paper.title.lower())


class _TextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.lines: List[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag in ("script", "style", "noscript", "svg"):
            self._skip += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style", "noscript", "svg") and self._skip:
            self._skip -= 1

    def handle_data(self, data: str) -> None:
        if not self._skip:
            text = " ".join(data.split())
            if text:
                self.lines.append(text)
