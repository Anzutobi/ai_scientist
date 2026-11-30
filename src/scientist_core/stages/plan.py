# -*- coding: utf-8 -*-
"""PLAN 阶段：区分“检索够不够”与“能否支撑方案决策”。

方案生成暂时是空动作（noop），只写占位文件；重点是把
“证据不足 -> 定向补充 -> 深度阅读 -> 重新评估 -> 风险/人工决定”跑通。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..capabilities.search import build_arxiv_query
from ..capabilities.sufficiency import SufficiencyReport, evaluate
from ..contracts.loader import now_iso, read_json, write_json_atomic
from .base import Check, GateResult, StageContext

MAX_NEW_PAPERS = 5


class PlanStage:
    name = "PLAN"
    reads: Tuple[str, ...] = ("task.yaml", "literature/")
    writes: Tuple[str, ...] = ("plan/",)

    def run(self, ctx: StageContext) -> GateResult:
        task = ctx.task
        budget = task.get("budget", {}) or {}
        max_rounds = int(budget.get("max_reading_rounds", 1))
        max_deep_rounds = int(budget.get("max_deep_read_rounds", 1))
        max_deep_reads = int(budget.get("max_deep_reads", 2))
        round_no = int(ctx.state.get("supplement_round", 0))
        deep_round = int(ctx.state.get("deep_read_round", 0))

        evidence = _read_jsonl(ctx.path("literature", "evidence.jsonl"))
        plan_data = _read_json_if_exists(ctx.path("literature", "query_plan.json"))
        deep_reads = _read_deep_reads(ctx.path("literature", "deep_read_index.json"))
        deep_ok = [item for item in deep_reads if item.get("status") == "ok"]
        report = evaluate(evidence, plan_data, deep_reads)

        plan_dir = ctx.path("plan")
        plan_dir.mkdir(parents=True, exist_ok=True)
        write_json_atomic(
            plan_dir / "evaluation.json",
            {
                "round": round_no,
                "max_rounds": max_rounds,
                "deep_read_round": deep_round,
                "max_deep_read_rounds": max_deep_rounds,
                "deep_reads": len(deep_reads),
                "deep_reads_ok": len(deep_ok),
                "created_at": now_iso(),
                **report.to_dict(),
            },
        )

        # 1) 检索广度不够：先补充检索
        if not report.search_sufficient:
            remaining = _remaining_slots(ctx, budget, evidence)
            if round_no < max_rounds and remaining > 0 and not _time_budget_low(ctx.state, budget):
                request = _build_request(ctx, report, plan_data, round_no + 1, remaining)
                write_json_atomic(plan_dir / "reading_request.json", request)
                checks = [
                    Check("PLAN-SUFFICIENCY", False, "warn", _detail(report)),
                    Check("PLAN-REQUEST", True, detail=f"round {round_no + 1}, max_new={remaining}"),
                    Check("PLAN-FORMATION", False, "warn", "waiting for targeted reading"),
                ]
                return GateResult(checks=checks, artifacts=_artifacts(plan_dir))

            _clear_request(plan_dir)
            mode = (
                "needs_human"
                if report.evidence_count == 0
                or ((report.support_count + report.refute_count) == 0 and not deep_ok)
                else "engineering_defaults"
            )
            _write_outputs(ctx, report, round_no, mode=mode, deep_reads=deep_reads)
            checks = _final_checks(report, deep_ok, mode)
            checks.append(Check("PLAN-SUFFICIENCY", False, "warn", _detail(report)))
            checks.append(Check("PLAN-DECISION-READY", False, "warn", _detail(report)))
            if report.evidence_count == 0:
                checks.append(Check("PLAN-NO-EVIDENCE", False, detail="no evidence to plan from"))
            elif mode == "needs_human":
                checks.append(
                    Check("PLAN-NO-SUPPORT", False, detail="no supporting/refuting evidence")
                )
            return GateResult(checks=checks, artifacts=_artifacts(plan_dir))

        # 2) 检索够但决策维度不够：深度阅读补齐 baseline/method/data/metric
        if not report.decision_ready:
            if max_deep_reads > 0 and deep_round < max_deep_rounds and not _time_budget_low(
                ctx.state, budget
            ):
                request = _build_deep_read_request(
                    ctx, max_deep_reads, deep_round + 1, deep_reads
                )
                if request:
                    write_json_atomic(plan_dir / "reading_request.json", request)
                    checks = [
                        Check("PLAN-SUFFICIENCY", True, detail=_detail(report)),
                        Check("PLAN-DECISION-READY", False, "warn", _detail(report)),
                        Check("PLAN-DEEP-READ", True, detail="requested methods/design reading"),
                        Check("PLAN-FORMATION", False, "warn", "waiting for deep reading"),
                    ]
                    return GateResult(checks=checks, artifacts=_artifacts(plan_dir))

            _clear_request(plan_dir)
            mode = (
                "needs_human"
                if (report.support_count + report.refute_count) == 0 and not deep_ok
                else "engineering_defaults"
            )
            _write_outputs(ctx, report, round_no, mode=mode, deep_reads=deep_reads)
            checks = _final_checks(report, deep_ok, mode)
            checks.append(Check("PLAN-DECISION-READY", False, "warn", _detail(report)))
            if mode == "needs_human":
                checks.append(
                    Check("PLAN-NO-SUPPORT", False, detail="no supporting/refuting evidence")
                )
            return GateResult(checks=checks, artifacts=_artifacts(plan_dir))

        # 3) 决策就绪
        _clear_request(plan_dir)
        _write_outputs(ctx, report, round_no, mode="sufficient", deep_reads=deep_reads)
        checks = [
            Check("PLAN-SUFFICIENCY", True, detail=_detail(report)),
            Check("PLAN-DECISION-READY", True, detail=_detail(report)),
            Check("PLAN-FORMATION", False, "warn", "plan formation is a noop placeholder"),
        ]
        if deep_ok:
            checks.append(Check("PLAN-DEEP-READ", True, detail=f"{len(deep_ok)} papers read"))
        return GateResult(checks=checks, artifacts=_artifacts(plan_dir))


def _final_checks(
    report: SufficiencyReport, deep_ok: Sequence[Dict[str, Any]], mode: str
) -> List[Check]:
    checks = [
        Check("PLAN-RISK", False, "warn", f"mode={mode}; evidence is not decision-ready"),
        Check("PLAN-FORMATION", False, "warn", "plan formation is a noop placeholder"),
    ]
    if deep_ok:
        checks.append(Check("PLAN-DEEP-READ", True, detail=f"{len(deep_ok)} papers read"))
    else:
        checks.append(Check("PLAN-DEEP-READ", False, "warn", "no deep read completed"))
    return checks


def _read_jsonl(path) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    import json

    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows


def _read_json_if_exists(path) -> Dict[str, Any]:
    return read_json(path) if path.exists() else {}


def _remaining_slots(ctx: StageContext, budget: Dict[str, Any], evidence: Sequence[Dict[str, Any]]) -> int:
    max_papers = int(budget.get("max_papers", 40))
    used = len(_read_jsonl(ctx.path("literature", "candidates.jsonl"))) or len(evidence)
    return max(0, max_papers - used)


def _build_request(
    ctx: StageContext,
    report: SufficiencyReport,
    plan_data: Dict[str, Any],
    round_no: int,
    remaining: int,
) -> Dict[str, Any]:
    keywords = [str(k) for k in (plan_data.get("keywords") or []) if str(k).strip()]
    missing = report.missing_keywords or keywords
    query_en = str(plan_data.get("query_en") or ctx.task.get("question") or "")

    base = " ".join(missing[:4]).strip()
    openalex_queries = _dedupe([base, f"{query_en} {base}".strip(), query_en])
    arxiv_queries = []
    for text in (base, " ".join(missing[:3])):
        try:
            query = build_arxiv_query(text)
        except Exception:
            continue
        if query:
            arxiv_queries.append(query)

    return {
        "round": round_no,
        "mode": "search",
        "reason": "; ".join(report.reasons) or "insufficient evidence",
        "query_en": query_en,
        "missing_keywords": missing,
        "openalex_queries": openalex_queries,
        "arxiv_queries": _dedupe(arxiv_queries),
        "max_new_papers": min(MAX_NEW_PAPERS, remaining),
        "created_at": now_iso(),
    }


def _write_outputs(
    ctx: StageContext,
    report: SufficiencyReport,
    round_no: int,
    mode: str,
    deep_reads: Optional[List[Dict[str, Any]]] = None,
) -> None:
    plan_dir = ctx.path("plan")
    plan_dir.mkdir(parents=True, exist_ok=True)
    deep_reads = deep_reads if deep_reads is not None else _read_deep_reads(
        ctx.path("literature", "deep_read_index.json")
    )
    plan_md = [
        "# Plan (placeholder)",
        "",
        f"- round: {round_no}",
        f"- mode: {mode}",
        f"- search sufficient: {report.search_sufficient}",
        f"- decision ready: {report.decision_ready}",
        f"- evidence: {report.evidence_count} (usable {report.usable_count})",
        f"- support/refute/inconclusive: {report.support_count}/{report.refute_count}/{report.inconclusive_count}",
        f"- keyword coverage: {report.coverage:.2f}",
        f"- dimensions: {report.dimensions}",
        f"- sufficiency score: {report.score:.2f}",
        "",
        "> 方案生成尚未实现，这里是一个空动作。",
        "",
    ]
    if deep_reads:
        plan_md.extend(["## Deep reads", ""])
        for item in deep_reads:
            status = item.get("status")
            methods = ", ".join(item.get("methods") or []) or "(none)"
            design = ", ".join(item.get("experimental_design") or []) or "(none)"
            plan_md.append(
                f"- [{status}] {item.get('title')}: methods={methods}; design={design}"
            )
        plan_md.append("")
    (plan_dir / "plan.md").write_text("\n".join(plan_md), encoding="utf-8")
    write_json_atomic(
        plan_dir / "action.json",
        {"action": "noop", "reason": "plan formation not implemented", "mode": mode},
    )
    write_json_atomic(
        plan_dir / "decision.json",
        {
            "mode": mode,
            "search_sufficient": report.search_sufficient,
            "decision_ready": report.decision_ready,
            "missing_keywords": list(report.missing_keywords),
            "missing_dimensions": list(report.missing_dimensions),
            "support_count": report.support_count,
            "refute_count": report.refute_count,
            "defaults": ["use_engineering_defaults"] if mode != "sufficient" else [],
            "risks": list(report.reasons) if mode != "sufficient" else [],
            "deep_reads": [
                {"paper_key": item.get("paper_key"), "status": item.get("status")}
                for item in deep_reads
            ],
        },
    )
    if mode != "sufficient":
        risks = ["# Risks", "", "证据不足以形成可靠方案：", ""]
        risks.extend(f"- {reason}" for reason in report.reasons)
        if report.missing_keywords:
            risks.append(f"- 缺失关键词：{', '.join(report.missing_keywords)}")
        if report.missing_dimensions:
            risks.append(f"- 缺失决策维度：{', '.join(report.missing_dimensions)}")
        if mode == "needs_human":
            risks.append("- 没有支持/反驳证据，也没有成功深读；请求人工决定是否继续。")
        else:
            risks.append("- 方案采用工程默认值，需人工复核。")
        (plan_dir / "risks.md").write_text("\n".join(risks) + "\n", encoding="utf-8")


def _clear_request(plan_dir) -> None:
    request = plan_dir / "reading_request.json"
    if request.exists():
        request.unlink()


def _artifacts(plan_dir) -> List[str]:
    names = ("evaluation.json", "plan.md", "action.json", "decision.json", "risks.md")
    return [f"plan/{name}" for name in names if (plan_dir / name).exists()]


def _detail(report: SufficiencyReport) -> str:
    dimensions = ",".join(name for name, ok in report.dimensions.items() if ok) or "none"
    return (
        f"evidence={report.evidence_count}, usable={report.usable_count}, "
        f"coverage={report.coverage:.2f}, support/refute={report.support_count}/{report.refute_count}, "
        f"dimensions={dimensions}, score={report.score:.2f}"
    )


def _dedupe(items: Sequence[str]) -> List[str]:
    seen = set()
    result = []
    for item in items:
        text = str(item).strip()
        if text and text.lower() not in seen:
            seen.add(text.lower())
            result.append(text)
    return result


def _time_budget_low(state: Dict[str, Any], budget: Dict[str, Any]) -> bool:
    try:
        created = datetime.fromisoformat(str(state.get("created_at", "")).replace("Z", "+00:00"))
    except ValueError:
        return False
    elapsed = (datetime.now(timezone.utc) - created).total_seconds() / 60.0
    limit = float(budget.get("max_wall_minutes", 240))
    return elapsed >= limit * 0.8


def _build_deep_read_request(
    ctx: StageContext,
    max_reads: int,
    round_no: int,
    deep_reads: Sequence[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    candidates = _read_jsonl(ctx.path("literature", "candidates.jsonl"))
    if not candidates:
        return None
    attempted = {str(item.get("paper_key")) for item in deep_reads}
    pool = [
        row
        for row in candidates
        if _has_fulltext(row) and _row_key(row) not in attempted
    ]
    if not pool:
        return None
    targets = [_row_key(row) for row in pool[:max_reads]]
    targets = [item for item in targets if item]
    if not targets:
        return None
    return {
        "mode": "deep_read",
        "round": round_no,
        "reason": "need methods and experimental design",
        "targets": targets,
        "max_papers": min(max_reads, len(targets)),
        "created_at": now_iso(),
    }


def _has_fulltext(row: Dict[str, Any]) -> bool:
    url = str(row.get("url") or "")
    return bool(
        row.get("html_url")
        or row.get("pdf_url")
        or "arxiv.org" in url
        or url.lower().endswith(".pdf")
    )


def _read_deep_reads(path) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    data = read_json(path)
    items = data.get("items") if isinstance(data, dict) else None
    return [item for item in items or [] if isinstance(item, dict)]


def _row_key(row: Dict[str, Any]) -> str:
    doi = row.get("doi")
    if doi:
        return "doi:" + str(doi).lower()
    title = "".join(ch for ch in str(row.get("title", "")).lower() if ch.isalnum())
    return "title:" + title if title else ""
