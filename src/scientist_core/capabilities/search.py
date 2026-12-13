# -*- coding: utf-8 -*-
"""OpenAlex / arXiv 检索。

只依赖标准库（urllib + xml.etree），不引入第三方 SDK。
检索结果先落成候选文献；是否转成 evidence 由 LIT 阶段决定。
"""

from __future__ import annotations

from html import unescape
import json
import os
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .translate import Translation, needs_translation, translate_to_english

USER_AGENT = "scientist_core/0.1 (research orchestration skeleton)"
ATOM = "{http://www.w3.org/2005/Atom}"
ARXIV = "{http://arxiv.org/schemas/atom}"

DEFAULT_SOURCES = ("openalex", "arxiv")
STOPWORDS = {
    "a", "an", "the", "and", "or", "of", "for", "to", "in", "on", "with", "by",
    "how", "does", "do", "is", "are", "can", "could", "what", "which", "why",
    "when", "where", "whether", "from", "into", "using", "use", "based", "about",
}


class SearchError(RuntimeError):
    """某个检索源不可用。"""


@dataclass(frozen=True)
class Paper:
    title: str
    authors: Tuple[str, ...]
    year: Optional[int]
    doi: Optional[str]
    url: str
    abstract: str
    venue: Optional[str]
    source: str
    published: Optional[str] = None
    venue_type: Optional[str] = None
    publication_type: Optional[str] = None
    peer_reviewed: Optional[bool] = None
    is_preprint: bool = False
    is_retracted: bool = False
    pdf_url: Optional[str] = None
    html_url: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "title": self.title,
            "authors": list(self.authors),
            "year": self.year,
            "doi": self.doi,
            "url": self.url,
            "abstract": self.abstract,
            "venue": self.venue,
            "source": self.source,
            "published": self.published,
            "venue_type": self.venue_type,
            "publication_type": self.publication_type,
            "peer_reviewed": self.peer_reviewed,
            "is_preprint": self.is_preprint,
            "is_retracted": self.is_retracted,
            "pdf_url": self.pdf_url,
            "html_url": self.html_url,
        }


@dataclass
class SearchReport:
    query: str
    limit_per_source: int
    sources: Tuple[str, ...]
    papers: List[Paper]
    counts: Dict[str, int]
    errors: Dict[str, str]
    retrieved_at: str
    query_en: Optional[str] = None
    translation: Optional[Dict[str, Any]] = None
    query_log: List[Dict[str, Any]] = field(default_factory=list)

    def to_queries_dict(self) -> Dict[str, Any]:
        data = {
            "query": self.query,
            "query_en": self.query_en or self.query,
            "sources": list(self.sources),
            "limit_per_source": self.limit_per_source,
            "counts": dict(self.counts),
            "errors": dict(self.errors),
            "retrieved_at": self.retrieved_at,
        }
        if self.translation:
            data["translation"] = self.translation
        if self.query_log:
            data["query_log"] = list(self.query_log)
        return data


def search_openalex(query: str, limit: int, timeout: float = 30.0) -> List[Paper]:
    params = {"search": query, "per-page": str(max(1, min(limit, 200)))}
    mailto = os.environ.get("OPENALEX_MAILTO")
    if mailto:
        params["mailto"] = mailto
    url = "https://api.openalex.org/works?" + urlencode(params)
    # OpenAlex 搜索集群在负载高时会返回 429；瞬时限流不应让整组查询失去证据。
    for attempt in range(3):
        try:
            return parse_openalex(_get_json(url, timeout))
        except SearchError as exc:
            if "HTTP 429" not in str(exc) or attempt == 2:
                raise
            time.sleep(min(2 ** (attempt + 1), 8))
    raise SearchError(f"openalex search failed: {query}")


def search_crossref(query: str, limit: int, timeout: float) -> List[Paper]:
    """为独立协议审核检索 DOI 元数据和发布方提供的摘要。"""
    params = {"query.bibliographic": query, "rows": max(1, min(limit, 10))}
    data = _get_json("https://api.crossref.org/works?" + urlencode(params), timeout)
    papers = []
    for item in data.get("message", {}).get("items", []):
        doi = normalize_doi(item.get("DOI"))
        titles = item.get("title") or []
        if not doi or not titles:
            continue
        parts = (item.get("issued", {}).get("date-parts") or [[]])[0]
        authors = tuple(" ".join(filter(None, (author.get("given"), author.get("family"))))
                        for author in item.get("author", []))
        abstract = unescape(re.sub(r"<[^>]*>", " ", item.get("abstract") or ""))
        papers.append(Paper(title=titles[0], authors=tuple(filter(None, authors)),
                            year=_as_year(parts[0]) if parts else None, doi=doi,
                            url=f"https://doi.org/{doi}", abstract=" ".join(abstract.split()),
                            venue=(item.get("container-title") or [None])[0],
                            source="crossref", publication_type=item.get("type")))
    return papers


_LAST_ARXIV_CALL = 0.0


def search_arxiv(
    query: str,
    limit: int,
    timeout: float = 30.0,
    search_query: Optional[str] = None,
) -> List[Paper]:
    global _LAST_ARXIV_CALL
    # arXiv 要求请求间隔 >= 3 秒
    wait = 3.0 - (time.monotonic() - _LAST_ARXIV_CALL)
    if wait > 0:
        time.sleep(wait)
    _LAST_ARXIV_CALL = time.monotonic()

    params = {
        "search_query": search_query or build_arxiv_query(query),
        "start": "0",
        "max_results": str(max(1, min(limit, 100))),
        "sortBy": "relevance",
        "sortOrder": "descending",
    }
    url = "https://export.arxiv.org/api/query?" + urlencode(params)
    try:
        return parse_arxiv(_get_text(url, timeout))
    except SearchError as exc:
        if "HTTP 429" not in str(exc):
            raise
        time.sleep(3)
        return parse_arxiv(_get_text(url, timeout))


def search_all(
    query: str,
    limit_per_source: int = 10,
    sources: Sequence[str] = DEFAULT_SOURCES,
    timeout: float = 30.0,
    translate: bool = True,
    translator: Optional[Callable[..., Translation]] = None,
    query_en: Optional[str] = None,
    source_queries: Optional[Dict[str, Sequence[str]]] = None,
) -> SearchReport:
    """依次查询各源；单个源失败只记录错误，不中断其他源。

    每个源可以接收多组查询（由 query planner 生成），结果按 DOI/标题去重。
    含中文等非英文查询会先翻译成英文；翻译失败时退回原查询并记录错误。
    """
    allowed = {"openalex", "arxiv"}
    papers: List[Paper] = []
    counts: Dict[str, int] = {}
    errors: Dict[str, str] = {}
    query_log: List[Dict[str, Any]] = []

    translation: Optional[Dict[str, Any]] = None
    if query_en is None:
        query_en = query
        if translate and needs_translation(query):
            translate_fn = translator or translate_to_english
            result = translate_fn(query, timeout=min(timeout, 10.0))
            query_en = result.text or query
            translation = result.to_dict()

    for name in sources:
        name = name.lower()
        if name not in allowed:
            errors[name] = "unknown source"
            continue

        queries = _as_query_list((source_queries or {}).get(name))
        found_for_source: List[Paper] = []
        source_errors: List[str] = []

        for item in queries:
            label = item or query_en
            try:
                if name == "arxiv":
                    found = search_arxiv(query_en, limit_per_source, timeout, search_query=item)
                else:
                    found = search_openalex(label, limit_per_source, timeout)
                found_for_source.extend(found)
                query_log.append({"source": name, "query": label, "count": len(found)})
            except SearchError as exc:
                source_errors.append(f"{label}: {exc}")
                query_log.append(
                    {"source": name, "query": label, "count": 0, "error": str(exc)}
                )

        unique = merge_papers(found_for_source)
        counts[name] = len(unique)
        papers.extend(unique)
        if source_errors:
            errors[name] = "; ".join(source_errors)

    merged = merge_papers(papers)
    from ..contracts.loader import now_iso

    return SearchReport(
        query=query,
        limit_per_source=limit_per_source,
        sources=tuple(sources),
        papers=merged,
        counts=counts,
        errors=errors,
        retrieved_at=now_iso(),
        query_en=query_en,
        translation=translation,
        query_log=query_log,
    )


def _as_query_list(value: Optional[Sequence[str] | str]) -> List[Optional[str]]:
    if value is None:
        return [None]
    if isinstance(value, str):
        values = [value]
    else:
        values = list(value)
    cleaned = [str(item).strip() for item in values if str(item).strip()]
    return cleaned or [None]


def parse_openalex(payload: Dict[str, Any]) -> List[Paper]:
    papers: List[Paper] = []
    for work in payload.get("results", []):
        title = _clean(work.get("display_name") or work.get("title") or "")
        if not title:
            continue

        doi = normalize_doi(work.get("doi"))
        location = work.get("primary_location") or {}
        url = (
            location.get("landing_page_url")
            or (f"https://doi.org/{doi}" if doi else None)
            or work.get("id")
        )
        if not url:
            continue

        source_info = location.get("source") or {}
        source_type = (source_info.get("type") or "").lower() or None
        work_type = (work.get("type") or "").lower() or None
        best = work.get("best_oa_location") or {}
        pdf_url = best.get("pdf_url") or location.get("pdf_url")
        html_url = best.get("landing_page_url") or location.get("landing_page_url")
        authors = tuple(
            _clean(item.get("author", {}).get("display_name") or "")
            for item in work.get("authorships", [])
            if item.get("author", {}).get("display_name")
        )

        papers.append(
            Paper(
                title=title,
                authors=authors,
                year=_as_year(work.get("publication_year")),
                doi=doi,
                url=str(url),
                abstract=_abstract_from_inverted(work.get("abstract_inverted_index"))
                or _clean(work.get("abstract") or ""),
                venue=_clean(source_info.get("display_name") or "") or None,
                source="openalex",
                published=work.get("publication_date"),
                venue_type=source_type,
                publication_type=work_type,
                peer_reviewed=_peer_reviewed(source_type, work_type),
                is_preprint=work_type == "preprint" or source_type == "repository",
                is_retracted=bool(work.get("is_retracted")),
                pdf_url=pdf_url,
                html_url=html_url,
            )
        )
    return papers


def parse_arxiv(xml_text: str) -> List[Paper]:
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise SearchError(f"invalid arXiv XML: {exc}") from exc

    papers: List[Paper] = []
    for entry in root.findall(f"{ATOM}entry"):
        title = _clean(_text(entry, f"{ATOM}title"))
        if not title:
            continue
        url = _clean(_text(entry, f"{ATOM}id"))
        if not url:
            continue

        authors = tuple(
            _clean(_text(author, f"{ATOM}name"))
            for author in entry.findall(f"{ATOM}author")
            if _clean(_text(author, f"{ATOM}name"))
        )
        published = _text(entry, f"{ATOM}published")
        doi = normalize_doi(_text(entry, f"{ARXIV}doi"))
        journal_ref = _clean(_text(entry, f"{ARXIV}journal_ref")) or None
        venue = journal_ref or "arXiv"

        if journal_ref:
            peer_reviewed: Optional[bool] = True
        elif doi:
            peer_reviewed = None
        else:
            peer_reviewed = False

        arxiv_id = _arxiv_id(url)
        papers.append(
            Paper(
                title=title,
                authors=authors,
                year=_as_year(published[:4]),
                doi=doi,
                url=url,
                abstract=_clean(_text(entry, f"{ATOM}summary")),
                venue=venue,
                source="arxiv",
                published=published or None,
                venue_type="journal" if journal_ref else ("repository" if not doi else None),
                publication_type="article" if (journal_ref or doi) else "preprint",
                peer_reviewed=peer_reviewed,
                is_preprint=journal_ref is None and doi is None,
                pdf_url=f"https://arxiv.org/pdf/{arxiv_id}.pdf" if arxiv_id else None,
                html_url=f"https://arxiv.org/html/{arxiv_id}" if arxiv_id else None,
            )
        )
    return papers


def extract_keywords(text: str, max_terms: int = 8) -> List[str]:
    """提取 ASCII 关键词；去停用词，保留原顺序。"""
    tokens = re.findall(r"[A-Za-z0-9][A-Za-z0-9\-]+", text.lower())
    terms = [t for t in tokens if t not in STOPWORDS] or tokens
    return terms[:max_terms]


def build_arxiv_query(text: str) -> str:
    """把自然语言问题压成 AND 连接的检索词，避免 arXiv 默认的 OR 召回噪声。"""
    terms = extract_keywords(text)
    if not terms:
        raise SearchError("arXiv needs ASCII keywords; the query has none")
    return " AND ".join(f"all:{t}" for t in terms)


def normalize_doi(value: Any) -> Optional[str]:
    if not value:
        return None
    doi = str(value).strip()
    doi = re.sub(r"^https?://(dx\.)?doi\.org/", "", doi, flags=re.I)
    doi = re.sub(r"^doi:\s*", "", doi, flags=re.I).strip()
    return doi or None


def merge_papers(papers: Iterable[Paper]) -> List[Paper]:
    """按 DOI 或归一化标题去重；保留信息更全的一条。"""
    merged: List[Paper] = []
    by_title: Dict[str, int] = {}
    by_doi: Dict[str, int] = {}

    for paper in papers:
        title_key = _title_key(paper.title)
        doi_key = paper.doi.lower() if paper.doi else None
        index = by_doi.get(doi_key) if doi_key else None
        if index is None:
            index = by_title.get(title_key)

        if index is None:
            index = len(merged)
            merged.append(paper)
        elif _paper_score(paper) > _paper_score(merged[index]):
            merged[index] = paper

        by_title[title_key] = index
        current = merged[index]
        if current.doi:
            by_doi[current.doi.lower()] = index
        if doi_key:
            by_doi[doi_key] = index

    return merged


def paper_key(paper: Paper) -> str:
    if paper.doi:
        return "doi:" + paper.doi.lower()
    return "title:" + _title_key(paper.title)


def _title_key(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", title.lower())


def save_search(report: SearchReport, out_dir: Path) -> Dict[str, Path]:
    """把检索结果落成 queries.json / candidates.jsonl / results.md。"""
    from ..contracts.loader import write_json_atomic, write_jsonl_atomic

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    queries_path = out_dir / "queries.json"
    candidates_path = out_dir / "candidates.jsonl"
    results_path = out_dir / "results.md"

    write_json_atomic(queries_path, report.to_queries_dict())
    write_jsonl_atomic(candidates_path, [p.to_dict() for p in report.papers])
    results_path.write_text(format_results(report), encoding="utf-8")
    return {"queries": queries_path, "candidates": candidates_path, "results": results_path}


def format_results(report: SearchReport, max_items: int = 20) -> str:
    lines = [
        "# Literature search",
        "",
        f"- query: {report.query}",
    ]
    if report.query_en and report.query_en != report.query:
        provider = (report.translation or {}).get("provider", "")
        lines.append(f"- query_en: {report.query_en} ({provider})")
    lines += [
        f"- sources: {', '.join(report.sources)}",
        f"- counts: {report.counts}",
        f"- retrieved_at: {report.retrieved_at}",
        "",
        "| # | Year | Source | Title | URL |",
        "|---|---|---|---|---|",
    ]
    for index, paper in enumerate(report.papers[:max_items], start=1):
        title = paper.title.replace("|", "\\|")
        lines.append(f"| {index} | {paper.year or ''} | {paper.source} | {title} | {paper.url} |")
    if not report.papers:
        lines.append("| - | - | - | no results | - |")
    return "\n".join(lines) + "\n"


def _get_json(url: str, timeout: float) -> Dict[str, Any]:
    text = _get_text(url, timeout, accept="application/json")
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise SearchError(f"invalid JSON from {url}: {exc}") from exc


def _get_text(url: str, timeout: float, accept: str = "*/*") -> str:
    request = Request(url, headers={"User-Agent": USER_AGENT, "Accept": accept})
    try:
        with urlopen(request, timeout=timeout) as response:
            return response.read().decode("utf-8", errors="replace")
    except HTTPError as exc:
        raise SearchError(f"HTTP {exc.code} for {url}") from exc
    except URLError as exc:
        raise SearchError(f"network error for {url}: {exc.reason}") from exc
    except TimeoutError as exc:
        raise SearchError(f"timeout for {url}") from exc
    except OSError as exc:
        raise SearchError(f"network error for {url}: {exc}") from exc


def _text(element: ET.Element, tag: str) -> str:
    value = element.findtext(tag)
    return value or ""


def _clean(value: str) -> str:
    return " ".join(str(value).split())


def _as_year(value: Any) -> Optional[int]:
    try:
        year = int(str(value)[:4])
    except (TypeError, ValueError):
        return None
    return year if 1800 <= year <= 2200 else None


def _abstract_from_inverted(index: Optional[Dict[str, List[int]]]) -> str:
    if not index:
        return ""
    positioned: List[Tuple[int, str]] = []
    for word, positions in index.items():
        for pos in positions:
            positioned.append((pos, word))
    return _clean(" ".join(word for _, word in sorted(positioned)))


def _paper_score(paper: Paper) -> Tuple[int, int, int]:
    return (1 if paper.peer_reviewed else 0, 1 if paper.doi else 0, len(paper.abstract or ""))


def _peer_reviewed(source_type: Optional[str], work_type: Optional[str]) -> Optional[bool]:
    if work_type == "preprint" or source_type == "repository":
        return False
    if source_type in ("journal", "conference"):
        return True
    return None


def _arxiv_id(url: str) -> Optional[str]:
    match = re.search(r"arxiv\.org/(?:abs|pdf)/([^?#]+?)(?:\.pdf)?$", url or "")
    return match.group(1) if match else None


def dedupe_count(papers: Iterable[Paper]) -> int:
    return len({paper_key(p) for p in papers})
