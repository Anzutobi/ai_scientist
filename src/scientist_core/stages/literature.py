# -*- coding: utf-8 -*-
"""LIT 阶段：检索真题 -> 候选文献 -> 临时 evidence。

当前实现只做“检索 + 自动抽取”，不做交叉核对与 gap 综合；
因此 LIT-KEY-DOUBLE / LIT-CONFLICT / LIT-GAP 会返回 warn，而不是假装通过。
"""

from __future__ import annotations

import json
import re
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from ..capabilities.claim_extraction import ClaimExtraction, extract_claims, fallback_extraction
from ..capabilities.deep_read import DeepReadResult, deep_read
from ..capabilities.paper_enrichment import build_paper_evidence
from ..capabilities.query_planner import QueryPlan, plan_query
from ..capabilities.quality import assess_quality
from ..capabilities.ranking import rank_papers
from ..capabilities.search import Paper, SearchReport, normalize_doi, paper_key, search_all
from ..contracts.loader import now_iso, write_json_atomic, write_jsonl_atomic
from .base import Check, GateResult, StageContext

DOI_RE = re.compile(r"^10\.\d{4,9}/\S+$")


class LiteratureStage:
    name = "LIT"
    reads: Tuple[str, ...] = ("task.yaml",)
    writes: Tuple[str, ...] = ("literature/",)

    def __init__(
        self,
        sources: Sequence[str] = ("openalex", "arxiv"),
        timeout: float = 30.0,
        searcher: Optional[Callable[..., SearchReport]] = None,
        planner: Optional[Callable[..., QueryPlan]] = None,
        claim_extractor: Optional[Callable[..., Dict[str, ClaimExtraction]]] = None,
        deep_reader: Optional[Callable[..., DeepReadResult]] = None,
    ) -> None:
        self.sources = tuple(sources)
        self.timeout = timeout
        self.searcher = searcher or search_all
        self.planner = planner or plan_query
        self.claim_extractor = claim_extractor or extract_claims
        self.deep_reader = deep_reader or deep_read

    def run(self, ctx: StageContext) -> GateResult:
        question = str(ctx.task.get("question", "")).strip()
        budget = ctx.task.get("budget", {}) or {}
        max_papers = int(budget.get("max_papers", 40))
        max_rounds = int(budget.get("max_reading_rounds", 1))
        reserve = min(5, max(1, max_papers // 3)) if max_rounds > 0 and max_papers > 1 else 0
        initial_cap = max(1, max_papers - reserve)
        per_source = max(3, max_papers // 2) if len(self.sources) > 1 else max_papers

        request_path = ctx.path("plan", "reading_request.json")
        if request_path.exists():
            from ..contracts.loader import read_json

            request = read_json(request_path)
            counter = "deep_read_round" if request.get("mode") == "deep_read" else "supplement_round"
            round_no = int(ctx.state.get(counter, 0))
            if round_no > 0:
                return self._run_supplement(ctx, request_path, round_no, max_papers)

        plan = self.planner(question, domain=str(ctx.task.get("domain") or ""))
        report = self.searcher(
            query=question,
            limit_per_source=per_source,
            sources=self.sources,
            timeout=self.timeout,
            query_en=plan.query_en,
            source_queries={
                "openalex": plan.openalex_queries or [plan.openalex_query],
                "arxiv": plan.arxiv_queries or [plan.arxiv_query],
            },
        )
        ranked = rank_papers(
            report.papers, plan.keywords, plan.openalex_queries + plan.arxiv_queries
        )
        ranked = ranked[:initial_cap]
        papers = [paper for _, paper in ranked]

        lit_dir = ctx.path("literature")
        lit_dir.mkdir(parents=True, exist_ok=True)
        write_json_atomic(lit_dir / "query_plan.json", plan.to_dict())
        write_json_atomic(lit_dir / "queries.json", report.to_queries_dict())
        candidate_rows = []
        for score, paper in ranked:
            row = paper.to_dict()
            row["relevance"] = round(score, 4)
            candidate_rows.append(row)
        write_jsonl_atomic(lit_dir / "candidates.jsonl", candidate_rows)

        claims = self.claim_extractor(papers)
        evidence = build_evidence(papers, report.retrieved_at, claims)
        write_jsonl_atomic(lit_dir / "evidence.jsonl", evidence)
        (lit_dir / "synthesis.md").write_text(
            _synthesis(report, papers, evidence, plan), encoding="utf-8"
        )
        (lit_dir / "gap.md").write_text(_gap(report, papers, plan), encoding="utf-8")

        detail = _counts_detail(report) + f", plan={plan.provider}"
        detail += f", queries={len(plan.openalex_queries)}+{len(plan.arxiv_queries)}"
        detail += f", claims={_claim_providers(claims)}"
        if plan.error:
            detail += f", plan_error={plan.error[:200]}"
        checks = [
            Check("LIT-SOURCES", bool(papers), detail=detail),
            Check("LIT-TRACEABLE", all(_traceable(row) for row in evidence)),
            Check("LIT-QUOTE", all(bool(row["quote"]) and bool(row["locator"]) for row in evidence)),
            Check("LIT-KEY-DOUBLE", False, "warn", "retrieval only; cross-check not performed"),
            Check("LIT-CONFLICT", False, "warn", "conflicting evidence not analyzed"),
            Check("LIT-GAP", False, "warn", "gap analysis pending"),
            Check("LIT-BUDGET", len(papers) <= max_papers, detail=f"{len(papers)}/{max_papers}"),
        ]
        artifacts = [
            "literature/query_plan.json",
            "literature/queries.json",
            "literature/candidates.jsonl",
            "literature/evidence.jsonl",
            "literature/synthesis.md",
            "literature/gap.md",
        ]
        return GateResult(checks=checks, artifacts=artifacts)

    def _run_deep_read(
        self,
        ctx: StageContext,
        request_path,
        round_no: int,
        max_papers: int,
        request: Dict[str, object],
    ) -> GateResult:
        from ..contracts.loader import read_json

        lit_dir = ctx.path("literature")
        candidates = _read_jsonl(lit_dir / "candidates.jsonl")
        evidence = _read_jsonl(lit_dir / "evidence.jsonl")

        targets = set(request.get("targets") or [])
        target_rows = [row for row in candidates if _candidate_key(row) in targets]
        readable = [row for row in candidates if _row_has_fulltext(row)]
        fallback_rows = [
            row for row in readable if _candidate_key(row) not in targets
        ]
        pool = target_rows + fallback_rows
        desired = max(0, min(int(request.get("max_papers", 2)), max_papers))
        max_attempts = min(len(pool), max(desired * 2 + 2, desired), 10) if desired else 0

        deep_dir = lit_dir / "deep_reads"
        deep_dir.mkdir(parents=True, exist_ok=True)
        results: List[DeepReadResult] = []
        successes = 0
        for row in pool[:max_attempts]:
            paper = _paper_from_row(row)
            if paper is None:
                continue
            result = self.deep_reader(paper)
            results.append(result)
            if result.status == "ok":
                successes += 1
            safe = re.sub(r"[^a-zA-Z0-9_-]+", "_", result.paper_key)[:80] or "paper"
            write_json_atomic(deep_dir / f"{safe}.json", result.to_dict())
            (deep_dir / f"{safe}.md").write_text(result.to_markdown(), encoding="utf-8")
            if desired and successes >= desired:
                break

        index_path = lit_dir / "deep_read_index.json"
        evidence_path = lit_dir / "paper_evidence.jsonl"
        index: Dict[str, Dict[str, object]] = {}
        paper_evidence: Dict[str, Dict[str, object]] = {
            str(item.get("paper_id")): item
            for item in _read_jsonl(evidence_path)
            if item.get("paper_id")
        }
        if index_path.exists():
            existing = read_json(index_path)
            index = {str(item.get("paper_key")): item for item in existing.get("items", [])}
        for result in results:
            index[result.paper_key] = result.to_dict()
            paper_evidence[result.paper_key] = build_paper_evidence(result)
        write_json_atomic(index_path, {"items": list(index.values())})
        write_jsonl_atomic(evidence_path, paper_evidence.values())

        consumed = ctx.path("plan", f"reading_request.deep_read-{round_no}.json")
        if consumed.exists():
            consumed.unlink()
        request_path.replace(consumed)

        ok = successes
        detail = f"round={round_no}, ok={ok}/{len(results)} attempted"
        checks = [
            Check("LIT-DEEP-READ", ok > 0, "warn" if ok == 0 else "fail", detail),
            Check("LIT-SOURCES", bool(evidence), detail=detail),
            Check("LIT-TRACEABLE", all(_traceable(row) for row in evidence)),
            Check(
                "LIT-QUOTE",
                all(bool(row["quote"]) and bool(row["locator"]) for row in evidence),
            ),
            Check("LIT-KEY-DOUBLE", False, "warn", "retrieval only; cross-check not performed"),
            Check("LIT-CONFLICT", False, "warn", "conflicting evidence not analyzed"),
            Check("LIT-GAP", False, "warn", "gap analysis pending"),
            Check("LIT-BUDGET", len(candidates) <= max_papers, detail=detail),
        ]
        artifacts = [
            "literature/deep_read_index.json",
            "literature/paper_evidence.jsonl",
            "literature/deep_reads/",
        ]
        return GateResult(checks=checks, artifacts=artifacts)

    def _run_supplement(
        self, ctx: StageContext, request_path, round_no: int, max_papers: int
    ) -> GateResult:
        from ..contracts.loader import read_json

        request = read_json(request_path)
        if request.get("mode") == "deep_read":
            return self._run_deep_read(ctx, request_path, round_no, max_papers, request)

        lit_dir = ctx.path("literature")
        existing_candidates = _read_jsonl(lit_dir / "candidates.jsonl")
        existing_evidence = _read_jsonl(lit_dir / "evidence.jsonl")
        query_plan = read_json(lit_dir / "query_plan.json") if (lit_dir / "query_plan.json").exists() else {}

        used_keys = {_candidate_key(row) for row in existing_candidates}
        remaining = max(0, max_papers - len(existing_candidates))
        max_new = min(int(request.get("max_new_papers", remaining)), remaining)

        report = None
        new_rows: List[Dict[str, object]] = []
        candidate_rows: List[Dict[str, object]] = []
        if max_new > 0:
            report = self.searcher(
                query=str(ctx.task.get("question", "")),
                limit_per_source=max(3, max_new),
                sources=self.sources,
                timeout=self.timeout,
                query_en=request.get("query_en") or str(ctx.task.get("question", "")),
                source_queries={
                    "openalex": request.get("openalex_queries") or [],
                    "arxiv": request.get("arxiv_queries") or [],
                },
            )
            fresh = [paper for paper in report.papers if paper_key(paper) not in used_keys]
            keywords = request.get("missing_keywords") or query_plan.get("keywords") or []
            ranked = rank_papers(fresh, keywords)[:max_new]
            selected = [paper for _, paper in ranked]
            claims = self.claim_extractor(selected)
            new_rows = build_evidence(
                selected,
                report.retrieved_at,
                claims,
                start_index=len(existing_evidence),
            )
            for score, paper in ranked:
                row = paper.to_dict()
                row["relevance"] = round(score, 4)
                candidate_rows.append(row)

        combined_candidates = existing_candidates + candidate_rows
        combined_evidence = existing_evidence + new_rows
        write_jsonl_atomic(lit_dir / "candidates.jsonl", combined_candidates)
        write_jsonl_atomic(lit_dir / "evidence.jsonl", combined_evidence)
        _append_supplement_synthesis(
            lit_dir, round_no, existing_evidence, new_rows, report
        )

        supplement = {
            "round": round_no,
            "request": request,
            "counts": dict(report.counts) if report else {},
            "errors": dict(report.errors) if report else {},
            "query_log": list(report.query_log) if report else [],
            "added": len(new_rows),
            "created_at": now_iso(),
        }
        write_json_atomic(lit_dir / f"supplement_round_{round_no}.json", supplement)

        consumed = ctx.path("plan", f"reading_request.round-{round_no}.json")
        if consumed.exists():
            consumed.unlink()
        request_path.replace(consumed)

        detail = (
            f"round={round_no}, added={len(new_rows)}, "
            f"total={len(combined_evidence)}, budget={len(combined_candidates)}/{max_papers}"
        )
        checks = [
            Check("LIT-SOURCES", bool(combined_evidence), detail=detail),
            Check("LIT-TRACEABLE", all(_traceable(row) for row in combined_evidence)),
            Check(
                "LIT-QUOTE",
                all(bool(row["quote"]) and bool(row["locator"]) for row in combined_evidence),
            ),
            Check("LIT-KEY-DOUBLE", False, "warn", "retrieval only; cross-check not performed"),
            Check("LIT-CONFLICT", False, "warn", "conflicting evidence not analyzed"),
            Check("LIT-GAP", False, "warn", "gap analysis pending"),
            Check("LIT-BUDGET", len(combined_candidates) <= max_papers, detail=detail),
        ]
        artifacts = [
            "literature/query_plan.json",
            "literature/queries.json",
            "literature/candidates.jsonl",
            "literature/evidence.jsonl",
            f"literature/supplement_round_{round_no}.json",
        ]
        return GateResult(checks=checks, artifacts=artifacts)


def build_evidence(
    papers: Iterable[Paper],
    retrieved_at: str,
    claims: Optional[Dict[str, ClaimExtraction]] = None,
    start_index: int = 0,
) -> List[Dict[str, object]]:
    """把候选文献转成 evidence：claim 可由 LLM 生成，quote 保留摘要原文。"""
    rows: List[Dict[str, object]] = []
    claims = claims or {}
    for paper in papers:
        extraction = claims.get(paper_key(paper))
        row = _to_evidence(paper, retrieved_at, extraction)
        if row is None:
            continue
        row["evidence_id"] = f"ev-{start_index + len(rows) + 1:03d}"
        rows.append(row)
    return rows


def _to_evidence(
    paper: Paper,
    retrieved_at: str,
    extraction: Optional[ClaimExtraction] = None,
) -> Optional[Dict[str, object]]:
    extraction = extraction or fallback_extraction(paper)
    quote = extraction.quote or (paper.abstract or paper.title or "").strip()
    claim = extraction.claim or paper.title
    if len(claim) < 8:
        claim = paper.title
    if len(claim) < 8 or len(quote) < 8:
        return None

    doi = normalize_doi(paper.doi)
    url = paper.url or (f"https://doi.org/{doi}" if doi else "")
    if not url and not doi:
        return None

    source: Dict[str, object] = {"type": "paper"}
    if url:
        source["url"] = url
    if doi and DOI_RE.match(doi):
        source["doi"] = doi

    quality, quality_reason = assess_quality(paper)

    row: Dict[str, object] = {
        "source": source,
        "title": paper.title,
        "authors": list(paper.authors),
        "claim": claim,
        "quote": quote[:1500],
        "locator": extraction.locator,
        "stance": "inconclusive",
        "quality": quality,
        "quality_reason": quality_reason,
        "single_source": True,
        "tags": [paper.source, f"claim:{extraction.provider}"],
        "retrieved_at": retrieved_at,
    }
    if paper.year:
        row["year"] = paper.year
    if paper.venue:
        source["venue"] = paper.venue
    return row


def _claim_providers(claims: Dict[str, ClaimExtraction]) -> str:
    counts: Dict[str, int] = {}
    for extraction in claims.values():
        counts[extraction.provider] = counts.get(extraction.provider, 0) + 1
    return ",".join(f"{name}={count}" for name, count in sorted(counts.items())) or "none"


def _first_sentence(text: str, limit: int = 300) -> str:
    text = " ".join(text.split())
    match = re.search(r"(.+?[.!?])(?:\s|$)", text)
    sentence = match.group(1) if match else text
    return sentence[:limit]


def _traceable(row: Dict[str, object]) -> bool:
    source = row.get("source") or {}
    return bool(source.get("url") or source.get("doi"))


def _claim_sources(evidence: Sequence[Dict[str, object]]) -> str:
    counts: Dict[str, int] = {}
    for row in evidence:
        for tag in row.get("tags") or []:
            text = str(tag)
            if text.startswith("claim:"):
                name = text.split(":", 1)[1]
                counts[name] = counts.get(name, 0) + 1
    return ", ".join(f"{name}={count}" for name, count in sorted(counts.items())) or "unknown"


def _read_jsonl(path) -> List[Dict[str, object]]:
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows


def _candidate_key(row: Dict[str, object]) -> str:
    doi = normalize_doi(row.get("doi"))
    if doi:
        return "doi:" + doi.lower()
    title = re.sub(r"[^a-z0-9]+", "", str(row.get("title", "")).lower())
    return "title:" + title


def _row_has_fulltext(row: Dict[str, object]) -> bool:
    url = str(row.get("url") or "")
    return bool(
        row.get("html_url")
        or row.get("pdf_url")
        or "arxiv.org" in url
        or url.lower().endswith(".pdf")
    )


def _paper_from_row(row: Dict[str, object]) -> Optional[Paper]:
    title = str(row.get("title") or "").strip()
    doi = normalize_doi(row.get("doi"))
    url = str(row.get("url") or (f"https://doi.org/{doi}" if doi else "")).strip()
    if not title or not url:
        return None

    year = row.get("year")
    try:
        year = int(year) if year is not None else None
    except (TypeError, ValueError):
        year = None

    authors = row.get("authors") or []
    if not isinstance(authors, list):
        authors = []

    return Paper(
        title=title,
        authors=tuple(str(item) for item in authors),
        year=year,
        doi=doi,
        url=url,
        abstract=str(row.get("abstract") or ""),
        venue=str(row.get("venue") or "") or None,
        source=str(row.get("source") or "unknown"),
        published=str(row.get("published") or "") or None,
        venue_type=str(row.get("venue_type") or "") or None,
        publication_type=str(row.get("publication_type") or "") or None,
        peer_reviewed=row.get("peer_reviewed") if isinstance(row.get("peer_reviewed"), bool) else None,
        is_preprint=bool(row.get("is_preprint")),
        is_retracted=bool(row.get("is_retracted")),
        pdf_url=str(row.get("pdf_url") or "") or None,
        html_url=str(row.get("html_url") or "") or None,
    )


def _counts_detail(report: SearchReport) -> str:
    parts = [f"{name}={count}" for name, count in report.counts.items()]
    if report.errors:
        parts.append("errors=" + "; ".join(f"{k}: {v}" for k, v in report.errors.items()))
    if report.translation and report.translation.get("error"):
        parts.append("translation=" + str(report.translation["error"]))
    return ", ".join(parts)


def _synthesis(
    report: SearchReport,
    papers: Sequence[Paper],
    evidence: Sequence[Dict[str, object]],
    plan: QueryPlan,
) -> str:
    lines = [
        "# Literature synthesis (auto)",
        "",
        f"- query: {report.query}",
    ]
    if report.query_en and report.query_en != report.query:
        provider = (report.translation or {}).get("provider", "")
        lines.append(f"- query_en: {report.query_en} ({provider})")
    lines += [
        f"- plan: {plan.provider}",
        f"- keywords: {', '.join(plan.keywords)}",
        f"- retrieved_at: {report.retrieved_at}",
        f"- papers: {len(papers)}",
        f"- evidence rows: {len(evidence)}",
        f"- claim sources: {_claim_sources(evidence)}",
        "",
        f"> 本文件由检索阶段自动生成；claim 来源：{_claim_sources(evidence)}"
        "（配置 LLM 时由 LLM 生成，失败/未配置时回退摘要首句）。",
        "> 尚未做人工/LLM 交叉核对。",
        "",
        "| # | Year | Source | Title | URL |",
        "|---|---|---|---|---|",
    ]
    for index, paper in enumerate(papers, start=1):
        title = paper.title.replace("|", "\\|")
        lines.append(f"| {index} | {paper.year or ''} | {paper.source} | {title} | {paper.url} |")
    if not papers:
        lines.append("| - | - | - | no results | - |")
    return "\n".join(lines) + "\n"


def _append_supplement_synthesis(
    lit_dir,
    round_no: int,
    existing_evidence: Sequence[Dict[str, object]],
    new_rows: Sequence[Dict[str, object]],
    report: Optional[SearchReport],
) -> None:
    lines = [
        "",
        f"## Supplement round {round_no}",
        "",
        f"- added evidence: {len(new_rows)}",
        f"- total evidence: {len(existing_evidence) + len(new_rows)}",
        f"- claim sources (new): {_claim_sources(new_rows)}",
    ]
    if report is not None:
        lines.append(f"- search counts: {dict(report.counts)}")
        query_counts: Dict[str, int] = {}
        for entry in report.query_log:
            source = str(entry.get("source") or "unknown")
            query_counts[source] = query_counts.get(source, 0) + 1
        if query_counts:
            lines.append(
                "- queries: "
                + ", ".join(f"{name}={count}" for name, count in sorted(query_counts.items()))
            )
        if report.errors:
            lines.append("- search errors: " + "; ".join(
                f"{name}: {error}" for name, error in report.errors.items()
            ))
    else:
        lines.append("- search: skipped (no paper budget)")

    if new_rows:
        lines.extend(
            [
                "",
                "| evidence_id | title | claim source |",
                "|---|---|---|",
            ]
        )
        for row in new_rows:
            title = str(row.get("title", "")).replace("|", "\\|")
            lines.append(
                f"| {row.get('evidence_id')} | {title} | {_row_claim_source(row)} |"
            )

    block = "\n".join(lines) + "\n"
    path = lit_dir / "synthesis.md"
    if path.exists():
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(block)
    else:
        path.write_text("# Literature synthesis (auto)\n" + block, encoding="utf-8")


def _row_claim_source(row: Dict[str, object]) -> str:
    for tag in row.get("tags") or []:
        text = str(tag)
        if text.startswith("claim:"):
            return text.split(":", 1)[1]
    return "unknown"


def _gap(report: SearchReport, papers: Sequence[Paper], plan: QueryPlan) -> str:
    lines = [
        "# Gap (auto)",
        "",
        f"- query: {report.query}",
        f"- plan: {plan.provider}",
        f"- keywords: {', '.join(plan.keywords)}",
        f"- hits: {len(papers)}",
        "",
        "当前实现只完成了检索与自动抽取，以下工作尚未完成：",
        "",
        "1. 关键论断的交叉核对（同一结论 ≥2 个独立来源）；",
        "2. 矛盾证据的识别与分歧说明；",
        "3. 与本任务相关的可执行切入点分析。",
    ]
    if plan.error:
        lines.extend(["", f"计划生成错误：{plan.error}"])
    if report.errors:
        lines.extend(["", "检索错误：", ""])
        lines.extend(f"- {name}: {error}" for name, error in report.errors.items())
    return "\n".join(lines) + "\n"
