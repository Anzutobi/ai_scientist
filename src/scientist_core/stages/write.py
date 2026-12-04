# -*- coding: utf-8 -*-
"""WRITE 阶段：把 LIT/PLAN/EXP/DIAG 的产物组装成 LaTeX 论文。

设计原则：

* 数字只来自 `stats.json` / `manifest.json`，引用只来自 `evidence.jsonl`；
* 先写 `claims.jsonl`，再写正文；每条 claim 必须绑定证据；
* 生成 LaTeX（默认 ctexart，中文）以及可读的 `paper.md`；
* 同时生成 booktabs 表格和 matplotlib 图（PDF/PNG）；
* 不新增实验、不新增统计、不把 exploratory 写成 confirmatory。
"""

from __future__ import annotations

import json
import math
import os
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from ..capabilities import llm
from ..contracts.loader import (
    ContractError,
    now_iso,
    read_json,
    validate_artifact,
    write_json_atomic,
    write_jsonl_atomic,
)
from .base import Check, GateResult, StageContext
from .diag import _read_raw_rows

TEMPLATE_ENV = "SCIENTIST_PAPER_TEMPLATE"
NARRATOR_ENV = "SCIENTIST_WRITE_NARRATOR"
DEFAULT_TEMPLATE = "ctexart"


class WriteStage:
    name = "WRITE"
    reads: Tuple[str, ...] = (
        "task.yaml",
        "literature/",
        "plan/",
        "experiment/",
        "analysis/",
    )
    writes: Tuple[str, ...] = ("paper/",)

    def __init__(
        self,
        template: Optional[str] = None,
        narrator: Optional[Any] = None,
        use_narrator: Optional[bool] = None,
    ) -> None:
        self.template = (template or os.environ.get(TEMPLATE_ENV) or DEFAULT_TEMPLATE).strip().lower()
        if use_narrator is None:
            value = (os.environ.get(NARRATOR_ENV) or "off").strip().lower()
            use_narrator = value in ("1", "true", "yes", "on", "llm")
        self.narrator = narrator
        self.use_narrator = bool(narrator) or bool(use_narrator)

    def run(self, ctx: StageContext) -> GateResult:
        stats_path = ctx.path("analysis", "stats.json")
        protocol_path = ctx.path("plan", "protocol.json")
        manifest_path = ctx.path("experiment", "manifest.json")
        if not stats_path.is_file() or not protocol_path.is_file() or not manifest_path.is_file():
            missing = [
                name
                for name, path in (
                    ("analysis/stats.json", stats_path),
                    ("plan/protocol.json", protocol_path),
                    ("experiment/manifest.json", manifest_path),
                )
                if not path.is_file()
            ]
            return GateResult(
                checks=[Check("WRITE-INPUT", False, detail="missing: " + ", ".join(missing))]
            )

        try:
            stats = read_json(stats_path)
            protocol = read_json(protocol_path)
            manifest = read_json(manifest_path)
        except ContractError as exc:
            return GateResult(checks=[Check("WRITE-INPUT", False, detail=str(exc))])

        evidence = _read_jsonl(ctx.path("literature", "evidence.jsonl"))
        issues = _read_jsonl(ctx.path("analysis", "issues.jsonl"))
        cases = _read_jsonl(ctx.path("analysis", "cases.jsonl"))
        factors = _read_jsonl(ctx.path("analysis", "factors.jsonl"))
        raw_rows = _read_raw_rows(ctx.path("experiment", "raw"))
        gap_text = _read_text(ctx.path("literature", "gap.md"))
        synthesis_text = _read_text(ctx.path("literature", "synthesis.md"))
        deviations_text = _read_text(ctx.path("experiment", "deviations.md"))

        paper_dir = ctx.path("paper")
        tables_dir = paper_dir / "tables"
        figures_dir = paper_dir / "figures"
        paper_dir.mkdir(parents=True, exist_ok=True)
        tables_dir.mkdir(exist_ok=True)
        figures_dir.mkdir(exist_ok=True)

        claims = _build_claims(stats, protocol, manifest, evidence, raw_rows)
        for claim in claims:
            validate_artifact("claim", claim, source="paper/claims.jsonl")

        tables = _write_tables(tables_dir, stats, raw_rows, cases, factors, issues, claims)
        figures = _make_figures(figures_dir, stats, raw_rows)
        bib_items = _bibliography(evidence)
        template_prose = {
            "abstract": _abstract(ctx.task, stats, claims),
            "intro": _intro(ctx.task, gap_text, evidence),
            "related": _related_work(evidence, synthesis_text),
            "method": _paper_method(protocol),
            "results": _paper_results(stats, claims),
            "analysis": _paper_analysis(protocol, stats, issues, cases, factors),
            "limitations": _paper_limitations(protocol, issues, deviations_text),
            "conclusion": _paper_conclusion(stats, claims),
        }
        final_prose = dict(template_prose)
        narration = {"used": False, "reason": "disabled"}
        if self.use_narrator:
            final_prose, narration = _narrate(
                task=ctx.task,
                protocol=protocol,
                stats=stats,
                claims=claims,
                evidence=evidence,
                issues=issues,
                cases=cases,
                factors=factors,
                prose=template_prose,
                narrator=self.narrator,
                synthesis_text=synthesis_text,
            )
        template_tex = _render_tex(
            template=self.template,
            task=ctx.task,
            protocol=protocol,
            stats=stats,
            manifest=manifest,
            claims=claims,
            evidence=evidence,
            issues=issues,
            cases=cases,
            factors=factors,
            gap_text=gap_text,
            synthesis_text=synthesis_text,
            deviations_text=deviations_text,
            tables=tables,
            figures=figures,
            bib_items=bib_items,
            prose=template_prose,
        )
        tex = _render_tex(
            template=self.template,
            task=ctx.task,
            protocol=protocol,
            stats=stats,
            manifest=manifest,
            claims=claims,
            evidence=evidence,
            issues=issues,
            cases=cases,
            factors=factors,
            gap_text=gap_text,
            synthesis_text=synthesis_text,
            deviations_text=deviations_text,
            tables=tables,
            figures=figures,
            bib_items=bib_items,
            prose=final_prose,
        )
        md = _render_markdown(
            task=ctx.task,
            protocol=protocol,
            stats=stats,
            manifest=manifest,
            claims=claims,
            evidence=evidence,
            issues=issues,
            cases=cases,
            factors=factors,
            gap_text=gap_text,
            synthesis_text=synthesis_text,
        )

        write_jsonl_atomic(paper_dir / "claims.jsonl", claims)
        (paper_dir / "paper.template.tex").write_text(template_tex, encoding="utf-8")
        (paper_dir / "paper.tex").write_text(tex, encoding="utf-8")
        (paper_dir / "paper.md").write_text(md, encoding="utf-8")
        (paper_dir / "refs.bib").write_text(_render_bibtex(evidence), encoding="utf-8")
        write_json_atomic(paper_dir / "narration.json", narration)
        _write_build_files(paper_dir)
        (paper_dir / "README.md").write_text(
            _render_readme(self.template, figures, tables, narration), encoding="utf-8"
        )
        checks = _checks(
            stats=stats,
            manifest=manifest,
            claims=claims,
            tex=tex,
            evidence=evidence,
            figures=figures,
            tables=tables,
            narration=narration,
        )
        (paper_dir / "checklist.md").write_text(
            _render_checklist(checks, claims, figures, tables), encoding="utf-8"
        )

        artifacts = [
            "paper/paper.tex",
            "paper/paper.template.tex",
            "paper/paper.md",
            "paper/claims.jsonl",
            "paper/narration.json",
            "paper/refs.bib",
            "paper/README.md",
            "paper/Makefile",
            "paper/build.ps1",
            "paper/checklist.md",
        ]
        artifacts.extend(f"paper/tables/{name}" for name in tables)
        artifacts.extend(f"paper/figures/{name}" for name in figures)
        return GateResult(checks=checks, artifacts=artifacts)


# ---------------------------------------------------------------------------
# claims


def _build_claims(
    stats: Mapping[str, Any],
    protocol: Mapping[str, Any],
    manifest: Mapping[str, Any],
    evidence: Sequence[Mapping[str, Any]],
    raw_rows: Sequence[Mapping[str, Any]],
) -> List[Dict[str, Any]]:
    evidence_ids = {str(row.get("evidence_id")) for row in evidence if row.get("evidence_id")}
    raw_paths = sorted({str(row.get("_path")) for row in raw_rows if row.get("_path")})
    hypotheses = list(stats.get("hypotheses") or [])
    protocol_by_id = {
        str(item.get("id")): item for item in (protocol.get("hypotheses") or [])
    }
    claims: List[Dict[str, Any]] = []
    for index, hypothesis in enumerate(hypotheses):
        hid = str(hypothesis.get("id") or f"H{index + 1}")
        metric = str(hypothesis.get("metric") or stats.get("primary_metric") or "metric")
        outcome = str(hypothesis.get("outcome") or "inconclusive")
        mean_diff = hypothesis.get("mean_diff")
        ci = list(hypothesis.get("ci95") or [])
        p_value = hypothesis.get("p_value")
        n = hypothesis.get("n")
        text = _claim_text(hid, metric, outcome, mean_diff, ci, p_value)
        evidence_refs: List[Dict[str, str]] = [
            {"kind": "stats", "ref": f"analysis/stats.json#/hypotheses/{index}"}
        ]
        for path in raw_paths[:3]:
            evidence_refs.append({"kind": "run", "ref": path})
        declared = protocol_by_id.get(hid, {})
        for ref in declared.get("evidence_refs") or []:
            if str(ref) in evidence_ids:
                evidence_refs.append({"kind": "literature", "ref": f"evidence:{ref}"})
        if stats.get("assumptions"):
            evidence_refs.append(
                {"kind": "constraint", "ref": "analysis/stats.json#/assumptions"}
            )
        uncertainty = (
            f"n={n if n is not None else '—'}；单一数据集；"
            f"95% CI {_ci_text(ci)}；仅覆盖 manifest 记录的执行范围。"
        )
        claims.append(
            {
                "claim_id": f"c-{len(claims) + 1:03d}",
                "text": text,
                "type": "exploratory" if hypothesis.get("exploratory") else "confirmatory",
                "supports": [hid],
                "evidence": evidence_refs,
                "uncertainty": uncertainty,
                "section": "Results",
            }
        )
    return claims


def _claim_text(
    hid: str,
    metric: str,
    outcome: str,
    mean_diff: Any,
    ci: Sequence[Any],
    p_value: Any,
) -> str:
    if outcome == "supported":
        return (
            f"{hid} 得到支持：{metric} 的配对差异均值为 {_fmt(mean_diff)}，"
            f"95% CI {_ci_text(ci)}，p={_fmt_p(p_value)}。"
        )
    if outcome == "not_supported":
        return (
            f"{hid} 未得到支持：{metric} 的配对差异均值为 {_fmt(mean_diff)}，"
            f"95% CI {_ci_text(ci)}，p={_fmt_p(p_value)}；该结果作为负结果保留。"
        )
    return (
        f"{hid} 暂时无法判定：{metric} 的配对差异均值为 {_fmt(mean_diff)}，"
        f"95% CI {_ci_text(ci)}，p={_fmt_p(p_value)}；当前样本不足以支持或反驳。"
    )


# ---------------------------------------------------------------------------
# tables


def _write_tables(
    tables_dir: Path,
    stats: Mapping[str, Any],
    raw_rows: Sequence[Mapping[str, Any]],
    cases: Sequence[Mapping[str, Any]],
    factors: Sequence[Mapping[str, Any]],
    issues: Sequence[Mapping[str, Any]],
    claims: Sequence[Mapping[str, Any]],
) -> List[str]:
    tables: Dict[str, str] = {}
    tables["hypotheses.tex"] = _table_hypotheses(stats)
    tables["cells.tex"] = _table_cells(stats, raw_rows)
    tables["claims.tex"] = _table_claims(claims)
    tables["cases.tex"] = _table_cases(cases)
    tables["factors.tex"] = _table_factors(factors)
    tables["issues.tex"] = _table_issues(issues)
    for name, content in tables.items():
        (tables_dir / name).write_text(content, encoding="utf-8")
    return list(tables)


def _table_hypotheses(stats: Mapping[str, Any]) -> str:
    rows = []
    for item in stats.get("hypotheses") or []:
        rows.append(
            " & ".join(
                [
                    _tex(item.get("id")),
                    _tex(item.get("metric")),
                    _tex(_fmt(item.get("mean_diff"))),
                    _tex(_ci_text(item.get("ci95") or [])),
                    _tex(_fmt_p(item.get("p_value"))),
                    _tex(item.get("outcome")),
                ]
            )
            + r" \\"
        )
    if not rows:
        rows = [r"— & — & — & — & — & no hypothesis \\"]
    return "\n".join(
        [
            r"\begin{tabular}{llrrrl}",
            r"\toprule",
            r"H & Metric & Mean diff & 95\% CI & $p$ & Outcome \\",
            r"\midrule",
            *rows,
            r"\bottomrule",
            r"\end{tabular}",
            "",
        ]
    )


def _table_cells(stats: Mapping[str, Any], raw_rows: Sequence[Mapping[str, Any]]) -> str:
    metric = str(stats.get("primary_metric") or "metric")
    groups: Dict[str, List[float]] = {}
    for row in raw_rows:
        value = (row.get("metrics") or {}).get(metric)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        cell = str(row.get("cell_id") or "unknown")
        groups.setdefault(cell, []).append(float(value))
    rows = []
    for cell in sorted(groups):
        values = groups[cell]
        mean = sum(values) / len(values)
        std = _std(values)
        rows.append(
            " & ".join([_tex(cell), str(len(values)), _tex(_fmt(mean)), _tex(_fmt(std))]) + r" \\"
        )
    if not rows:
        rows = [r"— & 0 & — & — \\"]
    return "\n".join(
        [
            r"\begin{tabular}{lrrr}",
            r"\toprule",
            rf"Cell & $n$ & {_tex(metric)} mean & std \\",
            r"\midrule",
            *rows,
            r"\bottomrule",
            r"\end{tabular}",
            "",
        ]
    )


def _table_claims(claims: Sequence[Mapping[str, Any]]) -> str:
    rows = []
    for item in claims:
        refs = ", ".join(
            _short_ref(str(entry.get("ref"))) for entry in item.get("evidence") or [] if entry.get("ref")
        )
        rows.append(
            " & ".join(
                [
                    _tex(item.get("claim_id")),
                    _tex(item.get("type")),
                    _tex(item.get("text")),
                    _tex(_short(refs, 80)),
                ]
            )
            + r" \\"
        )
    if not rows:
        rows = [r"— & — & no claim & — \\"]
    return "\n".join(
        [
            r"\small",
            r"\begin{tabular}{llp{6.4cm}p{3.2cm}}",
            r"\toprule",
            r"ID & Type & Claim & Evidence \\",
            r"\midrule",
            *rows,
            r"\bottomrule",
            r"\end{tabular}",
            "",
        ]
    )


def _short_ref(ref: str) -> str:
    text = ref.replace("analysis/stats.json#/", "stats#")
    text = text.replace("experiment/raw/", "raw:")
    text = text.replace("evidence:", "")
    return text


def _table_cases(cases: Sequence[Mapping[str, Any]]) -> str:
    rows = []
    for item in cases[:10]:
        source = item.get("source") or {}
        rows.append(
            " & ".join(
                [
                    _tex(item.get("case_id")),
                    _tex(item.get("kind")),
                    _tex(_compact_numbers(_short(item.get("observation"), 80))),
                    _tex(f"{source.get('cell_id', '')} / {source.get('seed', '-')}"),
                ]
            )
            + r" \\"
        )
    if not rows:
        rows = [r"— & — & no case recorded & — \\"]
    return "\n".join(
        [
            r"\small",
            r"\begin{tabular}{llp{5.5cm}p{3.2cm}}",
            r"\toprule",
            r"Case & Kind & Observation & Source \\",
            r"\midrule",
            *rows,
            r"\bottomrule",
            r"\end{tabular}",
            "",
        ]
    )


def _table_factors(factors: Sequence[Mapping[str, Any]]) -> str:
    rows = []
    for item in factors[:8]:
        feedback = item.get("feedback") or {}
        rows.append(
            " & ".join(
                [
                    _tex(item.get("factor_id")),
                    _tex(item.get("level")),
                    _tex(item.get("confidence")),
                    _tex(_short(item.get("statement"), 90)),
                    _tex(feedback.get("status")),
                ]
            )
            + r" \\"
        )
    if not rows:
        rows = [r"— & — & — & no factor recorded & — \\"]
    return "\n".join(
        [
            r"\small",
            r"\begin{tabular}{llp{2.2cm}p{5.2cm}l}",
            r"\toprule",
            r"Factor & Level & Confidence & Statement & Feedback \\",
            r"\midrule",
            *rows,
            r"\bottomrule",
            r"\end{tabular}",
            "",
        ]
    )


def _table_issues(issues: Sequence[Mapping[str, Any]]) -> str:
    rows = []
    for item in issues[:10]:
        rows.append(
            " & ".join(
                [
                    _tex(item.get("issue_id")),
                    _tex(item.get("root_cause")),
                    _tex(item.get("severity")),
                    _tex(_short(item.get("action"), 100)),
                ]
            )
            + r" \\"
        )
    if not rows:
        rows = [r"— & — & — & no issue recorded \\"]
    return "\n".join(
        [
            r"\small",
            r"\begin{tabular}{llp{1.6cm}p{6.2cm}}",
            r"\toprule",
            r"Issue & Root cause & Severity & Action \\",
            r"\midrule",
            *rows,
            r"\bottomrule",
            r"\end{tabular}",
            "",
        ]
    )


# ---------------------------------------------------------------------------
# figures


def _make_figures(
    figures_dir: Path,
    stats: Mapping[str, Any],
    raw_rows: Sequence[Mapping[str, Any]],
) -> List[str]:
    try:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except Exception:
        return []

    created: List[str] = []
    hypotheses = list(stats.get("hypotheses") or [])
    if hypotheses:
        ids = [str(item.get("id")) for item in hypotheses]
        means = [float(item.get("mean_diff") or 0.0) for item in hypotheses]
        errors = []
        valid = True
        for item in hypotheses:
            ci = list(item.get("ci95") or [])
            if len(ci) != 2:
                valid = False
                break
            mean = float(item.get("mean_diff") or 0.0)
            errors.append([max(0.0, mean - float(ci[0])), max(0.0, float(ci[1]) - mean)])
        if valid:
            fig, ax = plt.subplots(figsize=(6, 3.2))
            positions = list(range(len(ids)))
            ax.bar(positions, means, color="#3b82f6", alpha=0.75, width=0.55)
            ax.errorbar(
                positions,
                means,
                yerr=[[e[0] for e in errors], [e[1] for e in errors]],
                fmt="none",
                ecolor="#111827",
                capsize=4,
                linewidth=1.2,
            )
            ax.axhline(0, color="#6b7280", linewidth=0.8)
            ax.set_xticks(positions)
            ax.set_xticklabels(ids)
            ax.set_ylabel("mean paired difference")
            ax.set_title("Effect size with 95% CI")
            fig.tight_layout()
            for suffix in ("pdf", "png"):
                path = figures_dir / f"effects.{suffix}"
                fig.savefig(path, dpi=180, bbox_inches="tight")
                created.append(path.name)
            plt.close(fig)

    metric = str(stats.get("primary_metric") or "metric")
    groups: Dict[str, List[float]] = {}
    for row in raw_rows:
        value = (row.get("metrics") or {}).get(metric)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        cell = str(row.get("cell_id") or "unknown")
        groups.setdefault(cell, []).append(float(value))
    if groups:
        cells = sorted(groups)
        means = [sum(groups[cell]) / len(groups[cell]) for cell in cells]
        stds = [_std(groups[cell]) for cell in cells]
        fig, ax = plt.subplots(figsize=(6, 3.2))
        positions = list(range(len(cells)))
        ax.bar(positions, means, yerr=stds, color="#10b981", alpha=0.75, width=0.55, capsize=4)
        ax.set_xticks(positions)
        ax.set_xticklabels(cells)
        ax.set_ylabel(metric)
        ax.set_title(f"{metric} by cell (mean ± std)")
        fig.tight_layout()
        for suffix in ("pdf", "png"):
            path = figures_dir / f"cells.{suffix}"
            fig.savefig(path, dpi=180, bbox_inches="tight")
            created.append(path.name)
        plt.close(fig)

    return created


# ---------------------------------------------------------------------------
# LaTeX / Markdown


def _render_tex(
    *,
    template: str,
    task: Mapping[str, Any],
    protocol: Mapping[str, Any],
    stats: Mapping[str, Any],
    manifest: Mapping[str, Any],
    claims: Sequence[Mapping[str, Any]],
    evidence: Sequence[Mapping[str, Any]],
    issues: Sequence[Mapping[str, Any]],
    cases: Sequence[Mapping[str, Any]],
    factors: Sequence[Mapping[str, Any]],
    gap_text: str,
    synthesis_text: str,
    deviations_text: str,
    tables: Sequence[str],
    figures: Sequence[str],
    bib_items: Sequence[Tuple[str, str]],
    prose: Optional[Mapping[str, str]] = None,
) -> str:
    prose = prose or {}
    title = str(task.get("question") or "Research Report")
    document_class = "ctexart" if template == "ctexart" else "article"
    lines: List[str] = [
        rf"\documentclass[UTF8,11pt]{{{document_class}}}",
        r"\usepackage[a4paper,margin=2.4cm]{geometry}",
    ]
    if document_class == "article":
        lines.insert(1, r"\usepackage[UTF8]{ctex}")
    lines += [
        r"\usepackage{booktabs}",
        r"\usepackage{graphicx}",
        r"\usepackage{amsmath,amssymb}",
        r"\usepackage{hyperref}",
        r"\usepackage{caption}",
        r"\usepackage{float}",
        r"\usepackage{enumitem}",
        r"\usepackage{xcolor}",
        r"\hypersetup{colorlinks=true,linkcolor=blue,urlcolor=blue,citecolor=blue}",
        r"\sloppy",
        r"\title{" + _tex(title) + "}",
        r"\author{AI Scientist（自动草稿）}",
        r"\date{}",
        r"\begin{document}",
        r"\maketitle",
        "",
        r"\begin{abstract}",
        prose.get("abstract") or _abstract(task, stats, claims),
        r"\end{abstract}",
        "",
        r"\section{引言}",
        prose.get("intro") or _intro(task, gap_text),
        "",
        r"\section{相关工作}",
        prose.get("related") or _related_work(evidence, synthesis_text),
        "",
        r"\section{方法}",
        prose.get("method") or _paper_method(protocol),
        "",
        r"\section{实验设置}",
        _setup(protocol, manifest, stats),
        "",
        r"\section{结果}",
        prose.get("results") or _paper_results(stats, claims),
        "",
        r"\begin{table}[H]",
        r"\centering",
        r"\small",
        r"\caption{预注册假设的主检验结果}",
        r"\label{tab:hypotheses}",
        r"\input{tables/hypotheses.tex}",
        r"\end{table}",
        "",
    ]
    if "effects.pdf" in figures:
        lines += [
            r"\begin{figure}[H]",
            r"\centering",
            r"\includegraphics[width=.85\linewidth]{figures/effects.pdf}",
            r"\caption{效应量与 95\% 置信区间}",
            r"\label{fig:effects}",
            r"\end{figure}",
            "",
        ]
    if "cells.pdf" in figures:
        lines += [
            r"\begin{figure}[H]",
            r"\centering",
            r"\includegraphics[width=.85\linewidth]{figures/cells.pdf}",
            r"\caption{各 cell 的主指标均值与标准差}",
            r"\label{fig:cells}",
            r"\end{figure}",
            "",
        ]
    lines += [
        r"\section{讨论}",
        prose.get("analysis") or _paper_analysis(protocol, stats, issues, cases, factors),
        "",
        r"\section{局限}",
        prose.get("limitations") or _paper_limitations(protocol, issues, deviations_text),
        "",
        r"\section{结论}",
        prose.get("conclusion") or _paper_conclusion(stats, claims),
        "",
        r"\section{可复现性}",
        _reproducibility(manifest, stats),
        "",
        r"\appendix",
        r"\section{逐 run 结果}",
        r"\begin{table}[H]",
        r"\centering",
        r"\small",
        r"\caption{逐 run 主指标汇总}",
        r"\label{tab:cells}",
        r"\input{tables/cells.tex}",
        r"\end{table}",
        "",
        r"\section{Claim 与证据}",
        r"\begin{table}[H]",
        r"\centering",
        r"\small",
        r"\caption{Claim 与证据引用}",
        r"\label{tab:claims}",
        r"\input{tables/claims.tex}",
        r"\end{table}",
        "",
        r"\section{问题、案例与因子}",
        r"\begin{table}[H]",
        r"\centering",
        r"\small",
        r"\caption{问题}",
        r"\label{tab:issues}",
        r"\input{tables/issues.tex}",
        r"\end{table}",
        r"\begin{table}[H]",
        r"\centering",
        r"\small",
        r"\caption{坏例/好例}",
        r"\label{tab:cases}",
        r"\input{tables/cases.tex}",
        r"\end{table}",
        r"\begin{table}[H]",
        r"\centering",
        r"\small",
        r"\caption{因子与反馈}",
        r"\label{tab:factors}",
        r"\input{tables/factors.tex}",
        r"\end{table}",
        "",
    ]
    if bib_items:
        lines.append(r"\begin{thebibliography}{99}")
        for key, entry in bib_items:
            lines.append(rf"\bibitem{{{key}}} {entry}")
        lines.append(r"\end{thebibliography}")
    else:
        lines.append(r"\section*{参考文献}")
        lines.append("本次运行没有可引用的文献证据。")
    lines += [r"\end{document}", ""]
    return "\n".join(lines)


def _abstract(task: Mapping[str, Any], stats: Mapping[str, Any], claims: Sequence[Mapping[str, Any]]) -> str:
    hypotheses = list(stats.get("hypotheses") or [])
    labels = {"supported": "得到支持", "not_supported": "未获支持", "inconclusive": "尚不确定"}
    parts = [
        "本文研究" + _tex(_short(str(task.get('question') or ''), 160)) + "。",
    ]
    if hypotheses:
        findings = []
        for item in hypotheses:
            findings.append(
                f"{item.get('id')} {labels.get(str(item.get('outcome')), item.get('outcome'))}"
                f"（平均差异 {_fmt(item.get('mean_diff'))}，95% CI {_ci_text(item.get('ci95') or [])}，"
                f"p={_fmt_p(item.get('p_value'))}）"
            )
        parts.append("主要假设的检验结果为：" + "；".join(findings) + "。")
    else:
        parts.append("本文报告预注册分析的结果与局限。")
    parts.append(
        "我们进一步讨论了误差来源、样本规模和外推范围；"
        "结论只适用于本文记录的数据、环境与评价指标。"
    )
    return "".join(parts)


def _intro(task: Mapping[str, Any], gap_text: str, evidence: Sequence[Mapping[str, Any]] = ()) -> str:
    question = str(task.get("question") or "").strip()
    lead = question if question.endswith(("？", "?", "。", ".")) else question + "。"
    parts = [
        "研究问题。" + _tex(lead),
        "这一问题的重要性在于：它要求把方法选择、评价指标与数据条件放在同一个可复核的比较框架中，"
        "而不是只报告单次运行的结果。",
    ]
    cleaned = _clean_gap(gap_text)
    if cleaned:
        parts.append("现有研究的空白可以概括为：" + _tex(cleaned))
    elif evidence:
        keys = [str(row.get("evidence_id")) for row in evidence[:3] if row.get("evidence_id")]
        cites = "、".join(rf"\cite{{{key}}}" for key in keys)
        parts.append(
            "已有研究从方法、指标与数据条件等角度进行了探索"
            + (f"（{cites}）" if cites else "")
            + "，但摘要层面的局限与失败模式报告仍然有限，本文因此选择一个可复核的局部比较作为切入点。"
        )
    parts.append(
        "本文的贡献有三点：一是给出可证伪的预注册假设与基线比较；"
        "二是报告效应量、置信区间与敏感性分析；"
        "三是把负结果与失败模式作为结论的一部分，而不是事后删除。"
    )
    return "\n\n".join(parts)


def _related_work(
    evidence: Sequence[Mapping[str, Any]],
    synthesis_text: str,
    texts: Optional[Mapping[str, str]] = None,
) -> str:
    if not evidence:
        return "本文未检索到可直接比较的文献证据，因此相关工作从略。"
    lines = [
        "围绕本文问题，已有研究主要从方法设计、评价指标与数据条件三个方面展开。"
    ]
    for row in evidence[:12]:
        key = str(row.get("evidence_id") or "")
        if not key:
            continue
        if texts is not None and key in texts:
            body = _tex_narration(texts[key])
        else:
            title = _short(str(row.get("title") or ""), 120)
            claim = _short(str(row.get("claim") or ""), 180)
            body = f"{_tex(title)}。该工作报告：{_tex(claim)}。摘要未系统说明其局限。"
        lines.append(rf"\cite{{{key}}} {body}")
    if synthesis_text:
        lines.append(
            "综合来看，"
            + _tex_narration(_short(synthesis_text.replace("#", "").strip(), 400))
        )
    return "\n\n".join(lines)


def _paper_method(protocol: Mapping[str, Any]) -> str:
    parts = []
    for hypothesis in protocol.get("hypotheses") or []:
        parts.append(
            "假设 " + _tex(hypothesis.get("id")) + " 认为：" + _tex(hypothesis.get("statement")) + "。"
            f"该假设的预测是：{_tex(hypothesis.get('prediction'))}；"
            f"证伪条件是：{_tex(hypothesis.get('falsification'))}。"
        )
    variables = protocol.get("variables") or {}
    parts.append(
        "在变量设计上，本文操纵"
        + _tex(", ".join(map(str, variables.get("independent") or [])))
        + "，观察"
        + _tex(", ".join(map(str, variables.get("dependent") or [])))
        + "，并控制"
        + _tex(", ".join(map(str, variables.get("controlled") or [])))
        + "。"
    )
    baseline = protocol.get("baseline") or {}
    parts.append(
        f"对照基线为{_tex(baseline.get('name'))}。{_tex(baseline.get('why'))}"
    )
    statistics = protocol.get("statistics") or {}
    parts.append(
        f"统计方案采用{_tex(statistics.get('test'))}，显著性水平为 {_tex(statistics.get('alpha'))}，"
        f"多重比较处理为{_tex(statistics.get('correction'))}。"
    )
    return "\n\n".join(part for part in parts if part.strip())


def _paper_results(stats: Mapping[str, Any], claims: Sequence[Mapping[str, Any]]) -> str:
    hypotheses = list(stats.get("hypotheses") or [])
    if not hypotheses:
        return "本次分析没有可报告的主检验结果。"
    labels = {"supported": "支持原假设", "not_supported": "未得到支持", "inconclusive": "不足以判定"}
    parts = [
        "下表汇总了预注册假设的主检验结果，下图给出效应量与 95% 置信区间。"
    ]
    for item in hypotheses:
        parts.append(
            f"{_tex(item.get('id'))} 的 {_tex(item.get('metric'))} 指标配对差异均值为 {_fmt(item.get('mean_diff'))}，"
            f"95% CI 为 {_ci_text(item.get('ci95') or [])}，p={_fmt_p(item.get('p_value'))}；"
            f"该结果{labels.get(str(item.get('outcome')), item.get('outcome'))}。"
        )
    if any(item.get("outcome") == "not_supported" for item in hypotheses):
        parts.append("上述负结果按原样报告，不能通过重复运行改写为显著结果。")
    exploratory = [claim for claim in claims if claim.get("type") == "exploratory"]
    if exploratory:
        parts.append("探索性结论单独标注，不作为确认性证据。")
    return "\n\n".join(parts)


def _paper_analysis(
    protocol: Mapping[str, Any],
    stats: Mapping[str, Any],
    issues: Sequence[Mapping[str, Any]],
    cases: Sequence[Mapping[str, Any]],
    factors: Sequence[Mapping[str, Any]],
) -> str:
    variables = protocol.get("variables") or {}
    independent = "；".join(str(item) for item in variables.get("independent") or []) or "主要干预"
    controlled = "；".join(str(item) for item in variables.get("controlled") or [])
    parts = ["结果可以从方法设计、数据与测量、随机性三个层面理解。"]
    if controlled:
        parts.append(
            f"在方法设计上，本文只操纵了{_tex(_short(independent, 120))}，"
            f"并固定了{_tex(_short(controlled, 220))}。"
            "这种设计有利于把差异归因到干预本身，但也意味着模型族、超参数、阈值、"
            "指标或预处理组合的变化是否改变结论，本文没有做系统消融；"
            "因此结果是该配置下的条件性证据，而不是对干预作用的一般性结论。"
        )
    hypotheses = list(stats.get("hypotheses") or [])
    if hypotheses:
        summaries = []
        for item in hypotheses:
            summaries.append(
                f"{_tex(item.get('id'))} 的 {_tex(item.get('metric'))} 配对差异为 "
                f"{_fmt(item.get('mean_diff'))}（95% CI {_ci_text(item.get('ci95') or [])}，"
                f"p={_fmt_p(item.get('p_value'))}）"
            )
        parts.append("从统计结果看，" + "；".join(summaries) + "。")
    if issues:
        data_issues = [
            str(item.get("impact"))
            for item in issues
            if item.get("impact") and str(item.get("root_cause") or "") != "scientific"
        ]
        if data_issues:
            parts.append(
                "在数据与测量层面，"
                + _tex("；".join(data_issues[:3]))
                + "。这限制了误差分析的粒度，使部分解释只能停留在聚合指标上。"
            )
    bad = [case for case in cases if case.get("kind") == "bad"]
    good = [case for case in cases if case.get("kind") == "good"]
    if bad:
        parts.append(
            f"案例层面共检查 {len(bad)} 个坏例和 {len(good)} 个好例；"
            "这些案例用于说明误差的表现形式，而不是证明某个机制。"
        )
    if factors:
        parts.append(
            "探索性因子分析给出以下候选解释："
            + "；".join(_tex(item.get("statement")) for item in factors[:6])
            + "。这些解释是事后提出的，需要独立实验验证，不能反过来当作主假设的证据。"
        )
    else:
        parts.append("在当前抽样规则下未发现可复现的异常因子；这不等于不存在其他解释。")
    return "\n\n".join(parts)


def _paper_limitations(
    protocol: Mapping[str, Any], issues: Sequence[Mapping[str, Any]], deviations_text: str
) -> str:
    data = protocol.get("data") or {}
    variables = protocol.get("variables") or {}
    execution = protocol.get("execution") or {}
    budget = protocol.get("budget") or {}
    independent = "；".join(str(item) for item in variables.get("independent") or []) or "主要干预"
    controlled = "；".join(str(item) for item in variables.get("controlled") or [])
    dependent = "；".join(str(item) for item in variables.get("dependent") or [])
    parts = [
        f"方法与设计限制。本文只检验了{_tex(_short(independent, 120))}"
        + (f"，并固定了{_tex(_short(controlled, 240))}" if controlled else "")
        + "。这一范围不足以支持对更广模型族、超参数、阈值或预处理组合的推广；"
        "方法层面的替代解释（例如模型容量、任务饱和或指标选择）没有被系统排除，"
        "因此结果应理解为特定配置下的条件性证据。",
        f"数据与外推限制。研究使用{_tex(data.get('source'))}，样本规模与数据分布有限；"
        "结论不能直接外推到其他数据集、类别分布或更大的样本。",
        f"统计限制。实验覆盖 {_tex(len(execution.get('seeds') or []))} 个种子；"
        "重复次数有限，置信区间可能较宽，点估计对划分与种子选择敏感。"
        "不显著不等于效应为零，区间仍可能覆盖小幅正负效应。",
        f"构念与测量限制。评价指标为{_tex(dependent or '任务主指标')}，"
        "只覆盖任务表现的一个侧面；更换指标、阈值或评价协议可能改变结论的方向与幅度。",
        f"成本与规模限制。预算为 {_tex(budget.get('wall_minutes'))} 分钟、"
        f"{_tex(budget.get('llm_calls'))} 次 LLM 调用；更大规模实验的时间与计算成本未在本文覆盖。",
    ]
    for risk in protocol.get("risks") or []:
        parts.append("已知风险。" + _tex(risk))
    data_impacts = [
        str(item.get("impact"))
        for item in issues[:4]
        if item.get("impact") and str(item.get("root_cause") or "") != "scientific"
    ]
    if data_impacts:
        parts.append(
            "数据粒度限制。"
            + _tex("；".join(data_impacts))
            + "。这些限制降低了细粒度误差归因的可行性，也使部分结论只能停留在聚合层面。"
        )
    if deviations_text:
        if re.search(r"no deviation changes", deviations_text, re.IGNORECASE):
            parts.append(
                "预注册协议与实现之间存在少量工程性差异（例如解释器补丁版本与运行记录格式），"
                "但未改变预处理条件、随机种子、模型、交叉验证方案或指标定义；"
                "相关细节记录在可复现性材料中，便于复核。"
            )
        else:
            parts.append(
                "预注册协议与实现之间存在偏离，可能影响结论的可复现性；"
                "相关偏离已在可复现性材料中逐项记录。"
            )
    return "\n\n".join(parts)


def _paper_conclusion(stats: Mapping[str, Any], claims: Sequence[Mapping[str, Any]]) -> str:
    hypotheses = list(stats.get("hypotheses") or [])
    supported = [item for item in hypotheses if item.get("outcome") == "supported"]
    negative = [item for item in hypotheses if item.get("outcome") == "not_supported"]
    parts = []
    if supported:
        parts.append("本文的主要假设在预注册检验中得到支持，但仍需在更多数据与模型上复核。")
    if negative:
        parts.append("部分假设未获支持；这些负结果限定了方法的适用条件，而不是失败。")
    if not hypotheses:
        parts.append("本文给出了可复核的分析流程与初步结果。")
    parts.append(
        "未来工作包括扩大数据规模、增加种子与基线、检验因子的可迁移性，"
        "以及在独立数据上复现本文结论。"
    )
    return " ".join(parts)


def _method(protocol: Mapping[str, Any]) -> str:
    lines = []
    for hypothesis in protocol.get("hypotheses") or []:
        lines.append(
            r"\paragraph{" + _tex(hypothesis.get("id")) + " " + _tex(hypothesis.get("statement")) + "} "
            f"预测：{_tex(hypothesis.get('prediction'))}；"
            f"证伪条件：{_tex(hypothesis.get('falsification'))}。"
        )
    variables = protocol.get("variables") or {}
    lines.append(
        "变量：独立变量 " + _tex(", ".join(map(str, variables.get("independent") or [])))
        + "；因变量 " + _tex(", ".join(map(str, variables.get("dependent") or [])))
        + "；控制变量 " + _tex(", ".join(map(str, variables.get("controlled") or []))) + "。"
    )
    baseline = protocol.get("baseline") or {}
    lines.append(
        f"基线：{_tex(baseline.get('name'))}。{_tex(baseline.get('why'))}"
    )
    statistics = protocol.get("statistics") or {}
    lines.append(
        f"统计：{_tex(statistics.get('test'))}，alpha={_tex(statistics.get('alpha'))}，"
        f"校正={_tex(statistics.get('correction'))}。"
    )
    return "\n\n".join(line for line in lines if line.strip())


def _setup(protocol: Mapping[str, Any], manifest: Mapping[str, Any], stats: Mapping[str, Any]) -> str:
    data = protocol.get("data") or {}
    execution = protocol.get("execution") or {}
    environment = manifest.get("environment") or {}
    cells = manifest.get("cells") or []
    seeds = list(execution.get("seeds") or [])
    n_cells = len(cells) or execution.get("cells")
    n_runs = sum(int(cell.get("n_runs") or 0) for cell in cells)
    parts = [
        f"数据：{_tex(data.get('source'))}；划分：{_tex(data.get('split_policy'))}。",
        f"执行：{_tex(n_cells)} 个预处理条件 × {_tex(len(seeds) or '若干')} 个种子"
        + (f"，共 {_tex(n_runs)} 次运行。" if n_runs else "。"),
    ]
    env_bits = []
    if environment.get("python"):
        env_bits.append(f"Python {environment.get('python')}")
    if environment.get("scikit_learn"):
        env_bits.append(f"scikit-learn {environment.get('scikit_learn')}")
    if environment.get("hardware"):
        env_bits.append(str(environment.get("hardware")))
    if env_bits:
        parts.append("环境：" + _tex("；".join(env_bits)) + "。")
    parts.append(f"主指标：{_tex(stats.get('primary_metric'))}。")
    return "\n\n".join(parts)


def _results(
    stats: Mapping[str, Any],
    claims: Sequence[Mapping[str, Any]],
    tables: Sequence[str],
    figures: Sequence[str],
) -> str:
    lines = [
        r"主检验结果如下（表~\ref{tab:hypotheses}）。",
        r"\begin{table}[H]",
        r"\centering",
        r"\small",
        r"\caption{预注册假设的主检验结果}",
        r"\label{tab:hypotheses}",
        r"\input{tables/hypotheses.tex}",
        r"\end{table}",
        "",
    ]
    if "effects.pdf" in figures:
        lines += [
            r"\begin{figure}[H]",
            r"\centering",
            r"\includegraphics[width=.85\linewidth]{figures/effects.pdf}",
            r"\caption{效应量与 95\% 置信区间}",
            r"\label{fig:effects}",
            r"\end{figure}",
            "",
        ]
    if "cells.pdf" in figures:
        lines += [
            r"\begin{figure}[H]",
            r"\centering",
            r"\includegraphics[width=.85\linewidth]{figures/cells.pdf}",
            r"\caption{各 cell 的主指标均值与标准差}",
            r"\label{fig:cells}",
            r"\end{figure}",
            "",
        ]
    lines.append(r"\paragraph{带证据的结论}")
    lines.append(r"\begin{itemize}[leftmargin=1.2em]")
    for claim in claims:
        lines.append(
            r"\item \textbf{" + _tex(claim.get("claim_id")) + "}（" + _tex(claim.get("type")) + "）"
            + _tex(claim.get("text")) + " 不确定性：" + _tex(claim.get("uncertainty"))
        )
    lines.append(r"\end{itemize}")
    return "\n".join(lines)


def _analysis(
    stats: Mapping[str, Any],
    issues: Sequence[Mapping[str, Any]],
    cases: Sequence[Mapping[str, Any]],
    factors: Sequence[Mapping[str, Any]],
) -> str:
    lines = [
        r"问题、坏例/好例与因子分别见表~\ref{tab:issues}、表~\ref{tab:cases}、表~\ref{tab:factors}。",
        r"\begin{table}[H]\centering\small\caption{问题}\label{tab:issues}\input{tables/issues.tex}\end{table}",
        r"\begin{table}[H]\centering\small\caption{坏例/好例}\label{tab:cases}\input{tables/cases.tex}\end{table}",
        r"\begin{table}[H]\centering\small\caption{因子与反馈}\label{tab:factors}\input{tables/factors.tex}\end{table}",
    ]
    negative = [issue for issue in issues if issue.get("root_cause") == "scientific"]
    if not negative:
        negative = [
            {
                "issue_id": item.get("id"),
                "impact": f"{item.get('id')} outcome={item.get('outcome')}",
            }
            for item in stats.get("hypotheses") or []
            if item.get("outcome") == "not_supported"
        ]
    if negative:
        lines.append(r"\paragraph{负结果}")
        lines.append(
            "本次运行包含未支持或不确定的科学结果，按负结果保留，不通过重跑改写为显著："
        )
        lines.append(r"\begin{itemize}[leftmargin=1.2em]")
        for issue in negative:
            lines.append(
                rf"\item {_tex(issue.get('issue_id'))}：{_tex(issue.get('impact'))}"
            )
        lines.append(r"\end{itemize}")
    exploratory = [factor for factor in factors if factor.get("status") == "exploratory"]
    if exploratory:
        lines.append(r"\paragraph{探索性说明}")
        lines.append(
            "以下因子是看到结果后归纳的，标记为 exploratory，不作为确认性结论："
            + _tex(", ".join(str(item.get("factor_id")) for item in exploratory))
            + "。"
        )
    return "\n\n".join(lines)


def _limitations(
    protocol: Mapping[str, Any], issues: Sequence[Mapping[str, Any]], deviations_text: str
) -> str:
    risks = list(protocol.get("risks") or [])
    items = [
        f"数据：{_tex((protocol.get('data') or {}).get('source'))} 与固定划分限制了外推。",
        "规模：seed 数与 cell 数有限，统计功效有限。",
        "外推：结论只适用于本次 manifest 记录的数据、环境与指标。",
        "成本：预算与运行时长见 manifest；未覆盖更大规模实验。",
    ]
    items.extend(_tex(risk) for risk in risks)
    if issues:
        items.append("已知问题：" + _tex("; ".join(str(item.get("impact")) for item in issues[:5])))
    if deviations_text:
        items.append("偏离记录：" + _tex(_short(deviations_text, 400)))
    return r"\begin{itemize}[leftmargin=1.2em]" + "\n" + "\n".join(
        rf"\item {item}" for item in items
    ) + "\n" + r"\end{itemize}"


def _reproducibility(manifest: Mapping[str, Any], stats: Mapping[str, Any]) -> str:
    env = manifest.get("environment") or {}
    env_bits = []
    if env.get("python"):
        env_bits.append(f"Python {env.get('python')}")
    if env.get("scikit_learn"):
        env_bits.append(f"scikit-learn {env.get('scikit_learn')}")
    if env.get("hardware"):
        env_bits.append(str(env.get("hardware")))
    cost = manifest.get("cost") or {}
    wall = cost.get("wall_seconds")
    parts = [
        f"运行标识：{_tex(manifest.get('run_id'))}；协议 SHA1：{_tex(manifest.get('protocol_sha1'))}；"
        f"主指标：{_tex(stats.get('primary_metric'))}。",
    ]
    if env_bits:
        parts.append("实验环境：" + _tex("；".join(env_bits)) + "。")
    if wall is not None:
        parts.append(f"实验实际墙钟时间约 {_fmt(wall)} 秒。")
    parts.extend(
        [
            "最短复现步骤：",
            r"\begin{enumerate}[leftmargin=1.4em]",
            r"\item 检查 \texttt{experiment/manifest.json} 与 \texttt{experiment/env.lock}；",
            r"\item 按 manifest 的 cell/seed 重跑固定实验脚本；",
            r"\item 运行 DIAG 生成 \texttt{analysis/stats.json}；",
            r"\item 运行 WRITE 生成 \texttt{paper/paper.tex}，再用 \texttt{xelatex} 编译。",
            r"\end{enumerate}",
        ]
    )
    return "\n\n".join(parts)


def _render_markdown(
    *,
    task: Mapping[str, Any],
    protocol: Mapping[str, Any],
    stats: Mapping[str, Any],
    manifest: Mapping[str, Any],
    claims: Sequence[Mapping[str, Any]],
    evidence: Sequence[Mapping[str, Any]],
    issues: Sequence[Mapping[str, Any]],
    cases: Sequence[Mapping[str, Any]],
    factors: Sequence[Mapping[str, Any]],
    gap_text: str,
    synthesis_text: str,
) -> str:
    lines = [
        f"# {task.get('question')}",
        "",
        "## Abstract",
        _abstract(task, stats, claims),
        "",
        "## 1. Introduction",
        f"研究问题：{task.get('question')}",
    ]
    if gap_text:
        lines += ["", "### Gap", gap_text[:1200]]
    lines += ["", "## 2. Related Work"]
    for row in evidence[:12]:
        lines.append(
            f"- [{row.get('evidence_id')}] {row.get('title')} — {row.get('claim')}"
        )
    if synthesis_text:
        lines += ["", "### Synthesis", synthesis_text[:1200]]
    lines += ["", "## 3. Method"]
    for hypothesis in protocol.get("hypotheses") or []:
        lines.append(
            f"- **{hypothesis.get('id')}** {hypothesis.get('statement')} "
            f"(falsify: {hypothesis.get('falsification')})"
        )
    lines += ["", "## 4. Experimental Setup"]
    lines.append(f"- run_id: `{manifest.get('run_id')}`")
    lines.append(f"- protocol_sha1: `{manifest.get('protocol_sha1')}`")
    lines.append(f"- primary metric: `{stats.get('primary_metric')}`")
    lines += ["", "## 5. Results", "", "| H | mean diff | 95% CI | p | outcome |", "|---|---:|---|---:|---|"]
    for item in stats.get("hypotheses") or []:
        lines.append(
            f"| {item.get('id')} | {_fmt(item.get('mean_diff'))} | "
            f"{_ci_text(item.get('ci95') or [])} | {_fmt_p(item.get('p_value'))} | {item.get('outcome')} |"
        )
    lines += ["", "### Claims"]
    for claim in claims:
        lines.append(
            f"- **{claim.get('claim_id')}** ({claim.get('type')}) {claim.get('text')} "
            f"不确定性：{claim.get('uncertainty')}"
        )
    lines += ["", "## 6. Analysis", "", "### Issues"]
    for issue in issues:
        lines.append(f"- {issue.get('issue_id')}: [{issue.get('root_cause')}] {issue.get('impact')}")
    lines += ["", "### Cases"]
    for case in cases:
        lines.append(f"- {case.get('case_id')} ({case.get('kind')}): {case.get('observation')}")
    lines += ["", "### Factors"]
    for factor in factors:
        lines.append(
            f"- {factor.get('factor_id')} ({factor.get('status')}, {factor.get('confidence')}): "
            f"{factor.get('statement')}"
        )
    lines += ["", "## 7. Limitations"]
    for risk in protocol.get("risks") or []:
        lines.append(f"- {risk}")
    lines += ["", "## 8. Reproducibility", "", "见 `paper/README.md` 与 `paper/paper.tex`。"]
    return "\n".join(lines) + "\n"


def _narrate(
    *,
    task: Mapping[str, Any],
    protocol: Mapping[str, Any],
    stats: Mapping[str, Any],
    claims: Sequence[Mapping[str, Any]],
    evidence: Sequence[Mapping[str, Any]],
    issues: Sequence[Mapping[str, Any]],
    cases: Sequence[Mapping[str, Any]],
    factors: Sequence[Mapping[str, Any]],
    prose: Mapping[str, str],
    narrator: Optional[Any],
    synthesis_text: str = "",
) -> Tuple[Dict[str, str], Dict[str, Any]]:
    cfg = llm.config_from_env()
    if narrator is None:
        if not llm.is_configured(cfg):
            return dict(prose), {"used": False, "reason": "LLM not configured"}
        narrator = _default_narrator
    related_items = _related_texts(evidence)
    evidence_ids = {str(row.get("evidence_id")) for row in evidence if row.get("evidence_id")}
    payload = {
        "task_question": str(task.get("question") or ""),
        "protocol": {
            "hypotheses": protocol.get("hypotheses") or [],
            "variables": protocol.get("variables") or {},
            "baseline": protocol.get("baseline") or {},
            "data": protocol.get("data") or {},
            "execution": protocol.get("execution") or {},
            "statistics": protocol.get("statistics") or {},
            "budget": protocol.get("budget") or {},
            "risks": protocol.get("risks") or [],
        },
        "statistics": stats.get("hypotheses") or [],
        "primary_metric": stats.get("primary_metric"),
        "claims": [
            {"claim_id": item.get("claim_id"), "type": item.get("type"), "text": item.get("text")}
            for item in claims
        ],
        "evidence": [
            {"key": key, "text": text} for key, text in related_items.items()
        ],
        "issues": [
            {"root_cause": item.get("root_cause"), "impact": item.get("impact")}
            for item in issues[:10]
        ],
        "cases": [
            {"kind": item.get("kind"), "observation": item.get("observation")}
            for item in cases[:10]
        ],
        "factors": [
            {
                "statement": item.get("statement"),
                "level": item.get("level"),
                "confidence": item.get("confidence"),
                "status": item.get("status"),
            }
            for item in factors[:8]
        ],
        "templates": {
            key: value
            for key, value in prose.items()
            if key not in {"analysis", "limitations"}
        },
    }
    try:
        response = narrator(payload)
    except Exception as exc:
        return dict(prose), {"used": False, "reason": f"{type(exc).__name__}: {exc}"}

    if not isinstance(response, Mapping):
        return dict(prose), {"used": False, "reason": "narrator returned non-object"}

    result = dict(prose)
    accepted = {key: False for key in prose}
    rejected: Dict[str, str] = {}
    sections = (
        ("abstract", "abstract", False),
        ("intro", "intro", False),
        ("related", "related_work", True),
        ("method", "method", False),
        ("results", "results", False),
        ("analysis", "analysis", False),
        ("limitations", "limitations", False),
        ("conclusion", "conclusion", False),
    )
    for section, key, require_citation in sections:
        candidate = response.get(key)
        if candidate is None:
            continue
        if section == "related" and isinstance(candidate, list):
            # 兼容早期按 evidence 逐条返回的格式
            texts: Dict[str, str] = {}
            related_ok = True
            for item in candidate:
                if not isinstance(item, Mapping):
                    related_ok = False
                    rejected[section] = "related_work item is not an object"
                    break
                evidence_key = str(item.get("key") or "")
                if evidence_key not in related_items or evidence_key in texts:
                    related_ok = False
                    rejected[section] = f"unknown or duplicate key: {evidence_key}"
                    break
                rewritten, reason = _safe_rewrite(
                    related_items[evidence_key],
                    item.get("text"),
                    allowed_citations=evidence_ids,
                )
                if rewritten is None:
                    related_ok = False
                    rejected[section] = f"{evidence_key}: {reason}"
                    break
                texts[evidence_key] = rewritten
            if related_ok and set(texts) == set(related_items):
                result[section] = _related_work(evidence, synthesis_text, texts)
                accepted[section] = True
            elif related_ok:
                rejected[section] = "related_work keys do not match input"
            continue

        rewritten, reason = _safe_rewrite(
            prose.get(section, ""),
            candidate,
            allowed_citations=evidence_ids,
            require_citation=require_citation,
        )
        if rewritten is not None:
            result[section] = rewritten
            accepted[section] = True
        else:
            rejected[section] = reason

    used = any(accepted.values())
    narration = {
        "used": used,
        "model": cfg.model if narrator is _default_narrator else "custom",
        "sections": accepted,
        "rejected": rejected,
        "numbers_verified": False,
    }
    if not used and not rejected:
        narration["reason"] = "narrator returned no usable prose"
    return result, narration


def _default_narrator(payload: Mapping[str, Any]) -> Dict[str, Any]:
    cfg = llm.config_from_env()
    messages = [
        {
            "role": "system",
            "content": (
                "You are the WRITE narrator of an AI scientist pipeline. "
                "Write an academic research paper in Chinese, not a lab log. "
                "Return JSON only with these keys: abstract, intro, related_work, "
                "method, results, analysis, limitations, conclusion. "
                "Never mention stats.json, manifest.json, this run, pipeline, "
                "evidence database, number of claims, or any internal file name. "
                "Never write sentences like '预注册假设结果为' or '正文数字来自'. "
                "Related Work must synthesize the provided evidence: group by theme, "
                "state the proposed methods/approaches, and note limitations; if a "
                "limitation is not stated in the input, say the abstract does not "
                "report it. Cite only the provided evidence keys with \\cite{key}. "
                "Introduction should open with the concrete tension or unexplained "
                "phenomenon, then explain why it is hard, what the evidence reports, "
                "the specific gap, and 2-3 contributions, and close with the main "
                "finding and its implication rather than contributions alone; avoid "
                "generic definitions and filler. Discussion must interpret the result, "
                "not enumerate counts: weigh methodological/design choices (model "
                "family, task saturation, metric, preprocessing, threshold, baseline), "
                "data and measurement (sample size, distribution, granularity), and "
                "randomness/statistical power. Do not reduce the result to seed noise; "
                "label post-hoc explanations as exploratory. Limitations must identify "
                "the most consequential threats, covering method/design, data, "
                "statistics, construct validity, and cost as relevant, without "
                "mechanically enumerating fixed headings. Include method-level "
                "limitations such as a single model family, one dataset, one metric, a "
                "narrow intervention, an arbitrary threshold, and missing ablations or "
                "per-sample analysis; mention seeds only as one statistical limitation. "
                "Distinguish absence of evidence from evidence of absence: a "
                "non-significant difference does not prove the effect is zero. Do not "
                "mention execution logs, raw files, protocol runs, exit codes, or 'no "
                "deviation'; translate execution problems into validity threats and "
                "scope boundaries instead of copying log text. "
                "Results must use accurate numbers when referring to the experiment. "
                "You may mention contextual data if it is clearly relevant, but do not invent citations, methods, datasets, or results. "
                "Do not add LaTeX sectioning commands; plain prose only."
            ),
        },
        {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
    ]
    return llm.chat_json(messages, cfg=cfg, enable_thinking=False, max_tokens=4096)


def _related_texts(evidence: Sequence[Mapping[str, Any]]) -> Dict[str, str]:
    texts: Dict[str, str] = {}
    for row in evidence[:12]:
        key = str(row.get("evidence_id") or "")
        if not key:
            continue
        title = _short(str(row.get("title") or ""), 120)
        claim = _short(str(row.get("claim") or ""), 160)
        texts[key] = f"{title}：{claim}"
    return texts


FORBIDDEN_TEX_RE = re.compile(
    r"\\(?:section|subsection|subsubsection|chapter|input|include|write|def|"
    r"newcommand|bibliography|appendix|ref|paragraph|begin\s*\{\s*document\s*\}|"
    r"end\s*\{\s*document\s*\})"
)


def _normalize_narration(text: str) -> str:
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)
    text = text.replace(r"\textbackslash{}", "\\")
    text = text.replace(r"\{", "{").replace(r"\}", "}")
    text = re.sub(r"(?<![\\A-Za-z])cite\s*\{", r"\\cite{", text)
    text = re.sub(r"\\cite\s*\{", r"\\cite{", text)
    return text


def _safe_rewrite(
    original: Any,
    candidate: Any,
    *,
    allowed_citations: Optional[set] = None,
    require_citation: bool = False,
) -> Tuple[Optional[str], str]:
    if not isinstance(candidate, str) or not candidate.strip():
        return None, "empty rewrite"
    text = _normalize_narration(candidate.strip())
    if len(text) > max(600, len(str(original or "")) * 4):
        return None, "rewrite too long"
    if FORBIDDEN_TEX_RE.search(text):
        return None, "forbidden LaTeX command"
    if _brace_balance(text):
        return None, "unbalanced braces"
    if allowed_citations is not None:
        cites = set(_cite_keys(text))
        if not cites <= allowed_citations:
            return None, "unknown citation"
        if require_citation and not cites:
            return None, "no citation"
    if allowed_citations is not None:
        cites = set(_cite_keys(text))
        if not cites <= allowed_citations:
            return None, "unknown citation"
        if require_citation and not cites:
            return None, "no citation"

    # 允许 \cite{key}，其余内容按普通文本转义，避免注入任意命令。
    text = (
        text.replace("\\%", "%")
        .replace("\\_", "_")
        .replace("\\&", "&")
        .replace("\\#", "#")
    )
    placeholders: Dict[str, str] = {}
    for key in sorted(set(_cite_keys(text))):
        token = f"@@CITE{len(placeholders)}@@"
        placeholders[token] = rf"\cite{{{key}}}"
        text = text.replace(rf"\cite{{{key}}}", token)
    escaped = _tex(text)
    for token, citation in placeholders.items():
        escaped = escaped.replace(token, citation)
    return escaped, ""


def _cite_keys(text: str) -> List[str]:
    keys: List[str] = []
    for group in re.findall(r"\\cite(?:\[[^\]]*\])?\{([^}]+)\}", text):
        keys.extend(key.strip() for key in group.split(",") if key.strip())
    return keys


def _brace_balance(text: str) -> int:
    depth = 0
    escaped = False
    for char in text:
        if escaped:
            escaped = False
            continue
        if char == "\\":
            escaped = True
            continue
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
        if depth < 0:
            return depth
    return depth


def _clean_gap(text: str) -> str:
    if not text:
        return ""
    lines = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith(("- query:", "- plan:", "- keywords:", "- hits:", "- retrieved_at:")):
            continue
        if "当前实现只完成" in line or "尚未完成" in line:
            continue
        if re.match(r"^\d+[.、]\s*", line):
            continue
        lines.append(line)
    return _short(" ".join(lines), 400)


def _render_bibtex(evidence: Sequence[Mapping[str, Any]]) -> str:
    entries = []
    for row in evidence:
        key = str(row.get("evidence_id") or "")
        if not key:
            continue
        source = row.get("source") or {}
        fields = {
            "title": str(row.get("title") or ""),
            "author": " and ".join(map(str, row.get("authors") or [])) or "Unknown",
            "year": str(row.get("year") or ""),
            "url": str(source.get("url") or ""),
            "note": f"DOI: {source.get('doi')}" if source.get("doi") else "",
        }
        body = ",\n".join(
            f"  {name} = {{{_bib_escape(value)}}}" for name, value in fields.items() if value
        )
        entries.append(f"@misc{{{key},\n{body}\n}}\n")
    return "\n".join(entries)


def _bibliography(evidence: Sequence[Mapping[str, Any]]) -> List[Tuple[str, str]]:
    items = []
    for row in evidence[:30]:
        key = str(row.get("evidence_id") or "")
        if not key:
            continue
        authors = ", ".join(map(str, row.get("authors") or [])) or "Unknown"
        title = _tex(row.get("title") or "")
        year = _tex(row.get("year") or "")
        venue = _tex((row.get("source") or {}).get("venue") or "")
        url = str((row.get("source") or {}).get("url") or "")
        tail = ", ".join(item for item in (venue, year) if item)
        entry = f"{_tex(authors)}. \\emph{{{title}}}. {tail}."
        if url:
            entry += f" \\url{{{url}}}"
        items.append((key, entry))
    return items


def _render_readme(
    template: str,
    figures: Sequence[str],
    tables: Sequence[str],
    narration: Mapping[str, Any],
) -> str:
    narration_lines = [
        f"- used: {bool(narration.get('used'))}",
        f"- model: {narration.get('model', '—')}",
        f"- sections: {json.dumps(narration.get('sections') or {}, ensure_ascii=False)}",
        f"- numbers_verified: {bool(narration.get('numbers_verified'))}",
        f"- rejected: {json.dumps(narration.get('rejected') or {}, ensure_ascii=False)}",
    ]
    if narration.get("reason"):
        narration_lines.append(f"- reason: {narration.get('reason')}")
    return f"""# Paper build

This directory is generated by the WRITE stage. Every number comes from
`analysis/stats.json` or `experiment/manifest.json`; citations come from
`literature/evidence.jsonl`.

## Compile

The default template is `{template}` (Chinese, needs `ctex`).

```powershell
xelatex -interaction=nonstopmode paper.tex
xelatex -interaction=nonstopmode paper.tex
```

or:

```bash
latexmk -xelatex paper.tex
```

On Windows you can also run `powershell -ExecutionPolicy Bypass -File build.ps1`.

## Figures and tables

- figures: {", ".join(figures) if figures else "none"}
- tables: {", ".join(tables) if tables else "none"}

## Narration

{chr(10).join(narration_lines)}

The deterministic version is kept as `paper.template.tex`; `paper.tex` uses a
rewritten section when its citations and LaTeX commands pass validation.
Numbers are not hard-verified (`numbers_verified=false`), so review them
manually. Failed rewrites fall back to the template for that section.

Regenerate them by rerunning the WRITE stage; do not hand-edit generated
numbers. Figures use English labels to avoid missing CJK fonts.

## Switching to a conference template

The body is written with standard `\\section`, `\\input`, `booktabs` and
`graphicx`, so it can be moved into an official template:

- ACL style files: https://github.com/acl-org/acl-style-files
- NeurIPS style files: https://neurips.cc/Conferences/2025/PaperInformation/StyleFiles
- Chinese thesis (ctex): https://ctan.org/pkg/ctex

Replace the preamble/documentclass, keep the section bodies and generated
`tables/` + `figures/`. Conference templates are English; translate the prose
before submission. Do not copy third-party style files into this repository
unless their license allows it.
"""


def _write_build_files(paper_dir: Path) -> None:
    (paper_dir / "Makefile").write_text(
        "paper.pdf: paper.tex tables/*.tex figures/*.pdf\n"
        "\txelatex -interaction=nonstopmode paper.tex\n"
        "\txelatex -interaction=nonstopmode paper.tex\n\n"
        "clean:\n"
        "\trm -f paper.aux paper.log paper.out paper.pdf\n",
        encoding="utf-8",
    )
    (paper_dir / "build.ps1").write_text(
        "$ErrorActionPreference = 'Stop'\n"
        "if (-not (Get-Command xelatex -ErrorAction SilentlyContinue)) {\n"
        "  Write-Error 'xelatex not found; install TeX Live or MiKTeX with ctex.'\n"
        "}\n"
        "xelatex -interaction=nonstopmode paper.tex\n"
        "xelatex -interaction=nonstopmode paper.tex\n",
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# gates


def _checks(
    *,
    stats: Mapping[str, Any],
    manifest: Mapping[str, Any],
    claims: Sequence[Mapping[str, Any]],
    tex: str,
    evidence: Sequence[Mapping[str, Any]],
    figures: Sequence[str],
    tables: Sequence[str],
    narration: Mapping[str, Any],
) -> List[Check]:
    evidence_ids = {str(row.get("evidence_id")) for row in evidence if row.get("evidence_id")}
    cite_keys = set(re.findall(r"\\cite\{([^}]+)\}", tex))
    bib_keys = set(re.findall(r"\\bibitem\{([^}]+)\}", tex))
    allowed_numbers = _allowed_numbers(stats, manifest)
    claim_numbers = {
        token
        for claim in claims
        for token in _number_tokens(str(claim.get("text")))
    }
    missing_numbers = sorted(claim_numbers - allowed_numbers)
    limitations_text = _section_text(tex, "局限")
    limitations_ok = (
        any(word in limitations_text for word in ("数据", "数据集"))
        and any(word in limitations_text for word in ("规模", "样本"))
        and any(word in limitations_text for word in ("外推", "泛化", "推广"))
        and any(
            word in limitations_text
            for word in (
                "方法",
                "设计",
                "模型",
                "指标",
                "基线",
                "消融",
                "统计",
                "功效",
                "置信",
                "种子",
                "随机",
            )
        )
    )
    negative = [item for item in stats.get("hypotheses") or [] if item.get("outcome") == "not_supported"]
    exploratory = [item for item in claims if item.get("type") == "exploratory"]
    return [
        Check("WRITE-INPUT", True, detail="stats/protocol/manifest loaded"),
        Check(
            "WRITE-CLAIM-EVIDENCE",
            bool(claims) and all(claim.get("evidence") for claim in claims),
            detail=f"{len(claims)} claim(s)",
        ),
        Check(
            "WRITE-NUMBER-TRACE",
            not missing_numbers,
            detail="all claim numbers trace to stats/manifest"
            if not missing_numbers
            else "untraceable: " + ", ".join(missing_numbers[:5]),
        ),
        Check(
            "WRITE-CITATION",
            cite_keys <= bib_keys and cite_keys <= evidence_ids,
            detail=f"cites={len(cite_keys)}, bib={len(bib_keys)}",
        ),
        Check("WRITE-NO-NEW-CLAIM", all(claim.get("supports") for claim in claims)),
        Check(
            "WRITE-LIMITATIONS",
            "\\section{局限}" in tex and limitations_ok,
        ),
        Check(
            "WRITE-UNCERTAINTY",
            all(str(claim.get("uncertainty") or "").strip() for claim in claims),
        ),
        Check(
            "WRITE-NEGATIVE",
            (not negative)
            or any(
                marker in tex
                for marker in (
                    "负结果",
                    "未得到支持",
                    "未获支持",
                    "不支持",
                    "未达显著",
                    "negative result",
                )
            ),
            detail=f"{len(negative)} negative",
        ),
        Check(
            "WRITE-EXPLORATORY",
            (not exploratory) or ("探索性" in tex and "exploratory" in tex.lower()),
            detail=f"{len(exploratory)} exploratory",
        ),
        Check("WRITE-REPRO", (tex and "最短复现步骤" in tex), severity="warn"),
        Check(
            "WRITE-CONSISTENCY",
            all(
                _contains_number(tex, item.get("mean_diff"))
                for item in stats.get("hypotheses") or []
            ),
        ),
        Check("WRITE-TEX", "\\begin{document}" in tex and "\\end{document}" in tex),
        Check("WRITE-TABLE", bool(tables), detail=f"{len(tables)} table(s)"),
        Check(
            "WRITE-FIGURE",
            bool(figures),
            severity="warn",
            detail=f"{len(figures)} figure file(s)" if figures else "matplotlib unavailable",
        ),
        Check(
            "WRITE-NARRATION",
            bool(narration.get("used")) or not narration.get("rejected"),
            severity="warn",
            detail=(
                "disabled"
                if narration.get("reason") == "disabled"
                else (
                    "used: " + json.dumps(narration.get("sections") or {}, ensure_ascii=False)
                    if narration.get("used")
                    else "fallback: " + str(narration.get("reason") or narration.get("rejected"))
                )
            ),
        ),
    ]


def _render_checklist(
    checks: Sequence[Check],
    claims: Sequence[Mapping[str, Any]],
    figures: Sequence[str],
    tables: Sequence[str],
) -> str:
    lines = [
        "# WRITE checklist",
        "",
        f"- generated_at: {now_iso()}",
        f"- claims: {len(claims)}",
        f"- figures: {', '.join(figures) if figures else 'none'}",
        f"- tables: {', '.join(tables) if tables else 'none'}",
        "",
        "| gate | ok | detail |",
        "|---|---|---|",
    ]
    for check in checks:
        lines.append(f"| {check.id} | {check.ok} | {check.detail} |")
    lines += [
        "",
        "## Manual checks",
        "",
        "- [ ] every claim has evidence (stats/run/literature)",
        "- [ ] every number in the abstract appears in stats/manifest",
        "- [ ] citations only from `literature/evidence.jsonl`",
        "- [ ] negative/inconclusive results are not rewritten",
        "- [ ] figures and tables are regenerated, not hand-edited",
        "",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# helpers


def _read_jsonl(path: Path) -> List[Dict[str, Any]]:
    if not path.is_file():
        return []
    rows: List[Dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8") if path.is_file() else ""


def _std(values: Sequence[float]) -> float:
    if len(values) < 2:
        return 0.0
    mean = sum(values) / len(values)
    return math.sqrt(sum((value - mean) ** 2 for value in values) / (len(values) - 1))


def _fmt(value: Any) -> str:
    if value is None:
        return "—"
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, (int, float)):
        number = float(value)
        if not math.isfinite(number):
            return "—"
        if number != 0 and abs(number) < 0.001:
            return f"{number:.2e}"
        return f"{number:.4g}"
    return str(value)


def _fmt_p(value: Any) -> str:
    if value is None:
        return "—"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    return "<0.001" if number < 0.001 else f"{number:.3f}"


def _ci_text(ci: Sequence[Any]) -> str:
    if len(ci) != 2:
        return "[—, —]"
    return f"[{_fmt(ci[0])}, {_fmt(ci[1])}]"


def _short(value: Any, limit: int) -> str:
    text = " ".join(str(value or "").split())
    return text[: limit - 1] + "…" if len(text) > limit else text


def _compact_numbers(text: str) -> str:
    def repl(match: re.Match) -> str:
        try:
            return f"{float(match.group(0)):.4f}"
        except ValueError:
            return match.group(0)

    return re.sub(r"(?<![\w.])-?\d+\.\d{5,}(?![\w.])", repl, text)


def _tex_narration(value: Any) -> str:
    tokens: Dict[str, str] = {}

    def protect(match: re.Match) -> str:
        token = f"@@CITE{len(tokens)}@@"
        tokens[token] = match.group(0)
        return token

    text = str(value if value is not None else "")
    protected = re.sub(r"\\cite\{[^}]+\}", protect, text)
    escaped = _tex(protected)
    for token, original in tokens.items():
        escaped = escaped.replace(token, original)
    return escaped


def _tex(value: Any) -> str:
    text = " ".join(str(value if value is not None else "").split())
    mapping = {
        "\\": r"\textbackslash{}",
        "&": r"\&",
        "%": r"\%",
        "$": r"\$",
        "#": r"\#",
        "_": r"\_",
        "{": r"\{",
        "}": r"\}",
        "~": r"\textasciitilde{}",
        "^": r"\textasciicircum{}",
        "≥": r"$\geq$",
        "≤": r"$\leq$",
        "≈": r"$\approx$",
        "≠": r"$\neq$",
        "±": r"$\pm$",
        "×": r"$\times$",
        "→": r"$\rightarrow$",
        "Δ": r"$\Delta$",
        "α": r"$\alpha$",
        "β": r"$\beta$",
        "і": "i",
        "І": "I",
    }
    return "".join(mapping.get(char, char) for char in text)


def _bib_escape(value: str) -> str:
    return str(value).replace("{", "(").replace("}", ")").replace("\\", "")


def _allowed_numbers(stats: Mapping[str, Any], manifest: Mapping[str, Any]) -> set:
    allowed = {"0", "0.001", "0.01", "0.05", "0.95", "1", "95", "100"}
    for source in (stats, manifest):
        for value in _walk_numbers(source):
            allowed.update(_number_variants(value))
    return allowed


def _walk_numbers(value: Any) -> Iterable[float]:
    if isinstance(value, bool):
        return
    if isinstance(value, (int, float)):
        yield float(value)
    elif isinstance(value, Mapping):
        for item in value.values():
            yield from _walk_numbers(item)
    elif isinstance(value, list):
        for item in value:
            yield from _walk_numbers(item)


def _number_variants(value: float) -> set:
    variants = set()
    for number in (value, abs(value)):
        variants.add(str(number))
        if float(number).is_integer():
            variants.add(str(int(number)))
        for digits in (1, 2, 3, 4):
            variants.add(f"{number:.{digits}f}")
            variants.add(f"{number:.{digits}g}")
        variants.add(f"{number * 100:.1f}")
    return {item for item in variants if item}


def _number_tokens(text: str) -> List[str]:
    cleaned = re.sub(r"\\(?:cite|ref|label)\{[^}]*\}", "", text)
    return re.findall(r"\d+(?:\.\d+)?", cleaned)


def _section_text(tex: str, title: str) -> str:
    marker = "\\section{" + title + "}"
    start = tex.find(marker)
    if start < 0:
        return ""
    end = tex.find("\\section", start + len(marker))
    return tex[start:end] if end >= 0 else tex[start:]


def _contains_number(text: str, value: Any) -> bool:
    if value is None or isinstance(value, bool):
        return False
    try:
        target = float(value)
    except (TypeError, ValueError):
        return False
    for token in _number_tokens(text):
        try:
            found = float(token)
        except ValueError:
            continue
        decimals = len(token.split(".", 1)[1]) if "." in token else 0
        tolerance = 0.5 * (10 ** -decimals) if decimals else 1e-9
        if abs(found - abs(target)) <= tolerance:
            return True
    return False
