"""把已通过 claim 门禁的研究报告排版为可复现 LaTeX 源文件与审查图表。"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from ..contracts.loader import ContractError, validate_artifact
from .experiment_procedure import experiment_arms, primary_comparison
from .writer import _verified_result_report, load_verified_writer_sources, report_markdown

_CITATION_RE = re.compile(r"\[cite:([A-Za-z0-9_.:-]+)\]")
_CHECKLIST_MARKER = "## LaTeX source artifacts"
PAPER_TEMPLATE_ENV = "SCIENTIST_PAPER_TEMPLATE"
PAPER_CLASSES = ("ctexart", "article")


def write_academic_paper_artifacts(root: Path) -> dict:
    """从当前 WriterInputPackage 和已有 claims 生成 LaTeX、表格、图与构建说明。"""
    prepared, sources = load_verified_writer_sources(root)
    root = prepared["root"]
    package = prepared["input"]
    paper_dir = root / "paper"
    tables_dir = paper_dir / "tables"
    figures_dir = paper_dir / "figures"
    tables_dir.mkdir(parents=True, exist_ok=True)
    figures_dir.mkdir(parents=True, exist_ok=True)

    claims = _load_claims(paper_dir / "claims.jsonl", package, sources)
    results = _verified_results(package, sources)
    markdown = (paper_dir / "paper.md").read_text(encoding="utf-8")
    # 确定性基线始终由已核验来源重算，和 LLM 正文分开，便于审计与失败回退。
    baseline_markdown = report_markdown(_verified_result_report(package, sources))
    metric_table = _write_table(
        tables_dir / "verified_metrics.tex",
        ["Run", "Phase", "Metric", "Baseline", "Candidate", "Delta", "Improvement"],
        _metric_rows(results),
        column_spec=r"L{.22\linewidth}L{.15\linewidth}L{.11\linewidth}rrrr",
    )
    seed_table = _write_table(
        tables_dir / "per_seed_results.tex",
        ["Run", "Phase", "Seed", "Metric", "Baseline", "Candidate"],
        _seed_rows(results),
        column_spec=r"L{.22\linewidth}L{.15\linewidth}rL{.13\linewidth}rr",
    )
    analysis_tables = _write_analysis_tables(tables_dir, results)
    claims_table = _write_table(
        tables_dir / "claims.tex", ["Claim", "Type", "Section", "Evidence", "Text"],
        _claim_rows(claims),
        column_spec=r"L{.10\linewidth}L{.13\linewidth}L{.14\linewidth}L{.22\linewidth}L{.31\linewidth}",
    )
    tables = [metric_table, seed_table, claims_table, *analysis_tables]

    figure_names, figure_issue = _write_figures(figures_dir, results)
    effect_figures, effect_issue = _write_effect_figures(figures_dir, results)
    figure_names = [*figure_names, *effect_figures]
    figure_issue = figure_issue or effect_issue
    citation_keys = _citation_keys(package)
    references = _write_bibliography(paper_dir / "refs.bib", package, sources, citation_keys)
    document_class = _paper_document_class()
    tex = _render_tex(markdown, tables, figure_names, citation_keys, document_class=document_class)
    template_tex = _render_tex(baseline_markdown, tables, figure_names, citation_keys,
                               document_class=document_class)
    (paper_dir / "paper.tex").write_text(tex, encoding="utf-8")
    (paper_dir / "paper.template.tex").write_text(template_tex, encoding="utf-8")
    (paper_dir / "README.md").write_text(
        _render_readme(package, tables, figure_names, figure_issue, len(references)), encoding="utf-8",
    )
    _write_build_files(paper_dir, bibliography=r"\bibliography{refs}" in tex)

    artifacts = [
        "paper/paper.tex", "paper/paper.template.tex", "paper/refs.bib", "paper/README.md",
        "paper/Makefile", "paper/build.ps1",
        *[f"paper/tables/{name}" for name in tables],
        *[f"paper/figures/{name}" for name in figure_names],
    ]
    checks = [
        {"id": "PAPER-LATEX-SOURCE", "ok": _has_valid_tex_structure(tex, tables, figure_names), "severity": "fail",
         "detail": "LaTeX document structure and all generated inputs are present."},
        {"id": "PAPER-RESULT-TABLES", "ok": bool(metric_table and seed_table), "severity": "fail",
         "detail": f"{len(results)} verified dossier(s), tables: {', '.join(tables)}."},
        {"id": "PAPER-CITATIONS", "ok": _citations_resolve(tex, citation_keys, references), "severity": "fail",
         "detail": f"{len(references)} registered literature record(s) available to BibTeX."},
        {"id": "PAPER-FIGURES", "ok": not figure_issue, "severity": "warn",
         "detail": figure_issue or (f"Generated {len(figure_names)} figure file(s), including approved "
                                    "effect-size intervals when AnalysisReport provides them.")},
        {"id": "PAPER-TEMPLATE", "ok": _has_valid_tex_structure(template_tex, tables, figure_names),
         "severity": "fail",
         "detail": f"paper.template.tex is the deterministic baseline ({document_class})."},
    ]
    _append_checklist(paper_dir / "checklist.md", checks)
    return {"artifacts": artifacts, "checks": checks, "table_count": len(tables),
            "figure_count": len(figure_names)}


def _load_claims(path: Path, package: dict, sources: dict[str, Any]) -> list[dict]:
    """读取 Writer 已门禁的 claims，并复核来源仍在冻结输入包中。"""
    from .writer import _all_source_refs, _validate_source_reference

    if not path.is_file():
        raise ContractError("PaperWriter 已门禁的 claims.jsonl 不存在")
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    if not rows:
        raise ContractError("PaperWriter 未生成 claims，不能建立学术排版产物")
    citation_ids = {identifier for item in package["literature_sources"] for identifier in item["citation_ids"]}
    allowed_paths = {item["path"] for item in _all_source_refs(package)}
    seen = set()
    for claim in rows:
        validate_artifact("writer_claim", claim, source="paper/claims.jsonl")
        if claim["claim_id"] in seen:
            raise ContractError("PaperWriter claim IDs must be unique")
        seen.add(claim["claim_id"])
        for evidence in claim["evidence"]:
            if evidence["kind"] == "literature":
                if evidence["ref"] not in citation_ids:
                    raise ContractError(f"PaperWriter literature source is not registered: {evidence['ref']}")
            else:
                _validate_source_reference(evidence["ref"], allowed_paths, sources)
    return rows


def _verified_results(package: dict, sources: dict[str, Any]) -> list[dict]:
    """将 Dossier、Supervisor manifest 与 ResearchTree 中同一核验结果配对。"""
    tree = sources[package["research_tree"]["path"]]
    nodes = {node.get("run_id"): node for node in tree["nodes"]
             if isinstance(node, dict) and node.get("run_id")}
    results = []
    for dossier_ref in package["experiment_dossiers"]:
        dossier = sources[dossier_ref["dossier_path"]]
        node = nodes.get(dossier_ref["run_id"])
        if (node is None or node.get("status") != "VERIFIED" or not node.get("result")
                or node["result"].get("verification_status") != "VERIFIED"
                or node.get("hypothesis_id") != dossier_ref["hypothesis_id"]
                or node["spec"].get("experiment_kind") != dossier_ref["experiment_kind"]):
            raise ContractError(f"LaTeX adapter cannot bind verified Dossier to ResearchTree: {dossier_ref['run_id']}")
        result = node["result"]
        summary = dossier.get("experiment_summary") or {}
        if not dossier_ref.get("experiment_manifest") or not dossier_ref.get("experiment_spec"):
            raise ContractError(f"Frozen WriterInputPackage lacks verified run provenance: {dossier_ref['run_id']}")
        if dossier_ref.get("analysis_path") and not dossier_ref.get("analysis_approval"):
            raise ContractError(f"Frozen WriterInputPackage lacks ErrorAnalysis approval: {dossier_ref['run_id']}")
        spec = sources[dossier_ref["experiment_spec"]["path"]]
        if (summary.get("metrics") != result.get("metrics")
                or summary.get("result_sha256") != _result_sha256(result)
                or dossier.get("verification", {}).get("status") != "VERIFIED"
                or dossier.get("run_id") != dossier_ref["run_id"]
                or dossier.get("hypothesis_id") != dossier_ref["hypothesis_id"]
                or spec.get("experiment_id") != dossier.get("experiment_id")
                or spec != node["spec"]):
            raise ContractError(f"LaTeX adapter found mismatched result evidence: {dossier_ref['run_id']}")
        rows = _seed_pairs(node, spec)
        results.append({"dossier_ref": dossier_ref, "dossier": dossier, "node": node,
                        "result": result, "spec": spec, "seed_pairs": rows,
                        "analysis": (sources[dossier_ref["analysis_path"]]
                                     if dossier_ref.get("analysis_path") else None)})
    if not results:
        raise ContractError("LaTeX adapter has no Supervisor-verified Dossier inputs")
    return results


def _seed_pairs(node: dict, spec: dict) -> list[dict]:
    """按相同 seed 读取 Supervisor 核验的各组单元值，并保留主比较兼容字段。"""
    metrics = [spec["primary_metric"], *spec.get("secondary_metrics", [])]
    methods = experiment_arms(spec)
    primary = primary_comparison(spec)
    reference_group, target_group = primary.get("reference_group", "baseline"), primary.get("target_group", "candidate")
    groups: dict[int, dict[str, dict]] = {}
    for cell in node["result"].get("cells", []):
        arm, seed = cell.get("arm"), cell.get("seed")
        if arm not in methods or type(seed) is not int:
            raise ContractError(f"Verified result has an invalid cell identity: {node['run_id']}")
        if seed in groups and arm in groups[seed]:
            raise ContractError(f"Verified result has duplicate arm/seed cell: {node['run_id']}/{seed}/{arm}")
        values = cell.get("metrics")
        if not isinstance(values, dict) or any(
            type(values.get(metric)) not in (int, float)
            or not math.isfinite(float(values[metric])) for metric in metrics
        ):
            raise ContractError(f"Verified result lacks finite per-cell metric values: {node['run_id']}/{seed}/{arm}")
        groups.setdefault(seed, {})[arm] = values
    if (set(groups) != set(spec.get("seeds", []))
            or any(set(group) != set(methods) for group in groups.values())
            or reference_group not in methods or target_group not in methods):
        raise ContractError(f"Verified per-seed cells are incomplete or unpaired: {node['run_id']}")
    return [{"seed": seed,
             "baseline": {metric: groups[seed][reference_group][metric] for metric in metrics},
             "candidate": {metric: groups[seed][target_group][metric] for metric in metrics},
             "groups": {group: {metric: groups[seed][group][metric] for metric in metrics}
                        for group in methods}}
            for seed in spec["seeds"]]


def _metric_rows(results: list[dict]) -> list[list[str]]:
    """构造引用 Dossier 聚合值的结果表，不计算或派生新统计量。"""
    rows = []
    for item in results:
        dossier = item["dossier"]
        spec = item["spec"]
        values = dossier["experiment_summary"]["metrics"]
        for metric in (spec["primary_metric"], *spec.get("secondary_metrics", [])):
            fields = (f"baseline_{metric}", f"candidate_{metric}", f"delta_{metric}", f"improvement_{metric}")
            if any(type(values.get(field)) not in (int, float)
                   or not math.isfinite(float(values[field])) for field in fields):
                raise ContractError(f"Dossier lacks a verified comparison metric: {item['dossier_ref']['run_id']}/{metric}")
            rows.append([dossier["run_id"], dossier["experiment_kind"].title(), metric,
                         *[_number(values[field]) for field in fields]])
    return rows


def _seed_rows(results: list[dict]) -> list[list[str]]:
    """构造保留 seed 配对关系的原始 Supervisor 核验分数表。"""
    rows = []
    for item in results:
        spec = item["spec"]
        for pair in item["seed_pairs"]:
            for metric in (spec["primary_metric"], *spec.get("secondary_metrics", [])):
                rows.append([item["dossier"]["run_id"], item["dossier"]["experiment_kind"].title(), str(pair["seed"]), metric,
                             _number(pair["baseline"][metric]), _number(pair["candidate"][metric])])
    return rows


def _write_analysis_tables(directory: Path, results: list[dict]) -> list[str]:
    """只展示当前 WriterInputPackage 中经批准的 ErrorAnalysis 报告字段。"""
    diagnostics = []
    findings = []
    for item in results:
        analysis = item["analysis"]
        if not analysis:
            continue
        if analysis.get("source", {}).get("verification_status") != "VERIFIED":
            raise ContractError(f"Approved ErrorAnalysis lost its verified source binding: {item['dossier_ref']['run_id']}")
        run_id = item["dossier_ref"]["run_id"]
        for metric, values in analysis.get("metric_diagnostics", {}).get("metrics", {}).items():
            delta = values.get("paired_improvement", values.get("paired_delta", {}))
            test = values.get("test", {})
            interval = test.get("confidence_interval", test.get("ci95"))
            if (type(delta.get("mean")) not in (int, float)
                    or not math.isfinite(float(delta["mean"]))
                    or not isinstance(interval, list) or len(interval) != 2
                    or any(type(value) not in (int, float) or not math.isfinite(float(value)) for value in interval)
                    or type(values.get("p_adjusted")) not in (int, float)
                    or not math.isfinite(float(values["p_adjusted"]))):
                continue
            diagnostics.append([run_id, metric, _number(delta["mean"]),
                                _number(interval[0]), _number(interval[1]), _number(values["p_adjusted"]),
                                str(analysis.get("metric_diagnostics", {}).get("analysis_plan", {}).get(
                                    "interpretation", "diagnostic_only"))])
        for finding in analysis.get("findings", []):
            if not isinstance(finding, dict) or not isinstance(finding.get("description"), str):
                continue
            findings.append([run_id, str(finding.get("category", "")),
                             "exploratory" if finding.get("exploratory_only") else "diagnostic",
                             finding["description"]])
    paths = []
    if diagnostics:
        paths.append(_write_table(
            directory / "error_analysis.tex",
            ["Run", "Metric", "Mean improvement", "CI lower", "CI upper", "Adjusted p", "Interpretation"],
            diagnostics,
            column_spec=r"L{.22\linewidth}L{.11\linewidth}rrrrL{.15\linewidth}",
        ))
    if findings:
        paths.append(_write_table(
            directory / "error_findings.tex", ["Run", "Category", "Scope", "Approved finding"], findings,
            column_spec=r"L{.22\linewidth}L{.15\linewidth}L{.13\linewidth}L{.40\linewidth}",
        ))
    return paths


def _claim_rows(claims: list[dict]) -> list[list[str]]:
    """将既有 claim ID、类型、段落与来源写入附录索引。"""
    rows = []
    for claim in claims:
        evidence = ", ".join(item["ref"] for item in claim["evidence"])
        rows.append([claim["claim_id"], claim["claim_type"], claim["section"],
                     evidence, claim["text"]])
    return rows


def _write_table(path: Path, headers: list[str], rows: list[list[str]], *, column_spec: str) -> str:
    """写入可跨页的 booktabs 表格，并在每页重印表头。"""
    if any(len(row) != len(headers) for row in rows):
        raise ContractError(f"LaTeX table row width differs from its header: {path.name}")
    header = [r"\toprule", " & ".join(_tex(cell) for cell in headers) + r" \\", r"\midrule"]
    body = [r"\begin{longtable}{" + column_spec + "}", *header, r"\endfirsthead",
            *header, r"\endhead", r"\bottomrule", r"\endlastfoot"]
    body.extend(" & ".join(_tex(cell, table_cell=True) for cell in row) + r" \\" for row in rows)
    body.extend([r"\end{longtable}", ""])
    path.write_text("\n".join(body), encoding="utf-8")
    return path.name


def _write_figures(directory: Path, results: list[dict]) -> tuple[list[str], str]:
    """用 matplotlib 绘制逐 seed baseline/candidate 配对原值，不补算统计量。"""
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except Exception as error:
        return [], f"matplotlib unavailable ({error})."
    groups = {}
    for item in results:
        for pair in item["seed_pairs"]:
            for metric in pair["baseline"]:
                groups.setdefault(metric, []).append((item["dossier"]["run_id"], pair))
    outputs = []
    try:
        with TemporaryDirectory(dir=directory) as temporary:
            staging = Path(temporary)
            for metric, entries in sorted(groups.items()):
                figure, axis = plt.subplots(figsize=(max(7.0, min(len(entries) * .75, 16)), 4.4))
                try:
                    labels = []
                    for index, (run_id, pair) in enumerate(entries):
                        baseline = pair["baseline"][metric]
                        candidate = pair["candidate"][metric]
                        axis.plot([index - 0.13, index + 0.13], [baseline, candidate], color="#9ca3af", linewidth=1)
                        axis.scatter(index - 0.13, baseline, color="#2563eb", label="baseline" if index == 0 else None)
                        axis.scatter(index + 0.13, candidate, color="#dc2626", marker="s",
                                     label="candidate" if index == 0 else None)
                        labels.append(f"{run_id}\nseed {pair['seed']}")
                    axis.set_xticks(range(len(labels)), labels, rotation=40, ha="right", fontsize=7)
                    axis.set_ylabel(metric)
                    axis.set_title(f"Supervisor-verified paired scores: {metric}")
                    axis.legend(frameon=False)
                    axis.grid(axis="y", alpha=0.2)
                    figure.tight_layout()
                    for suffix in ("pdf", "png"):
                        name = f"{_safe_slug(metric)}_by_seed.{suffix}"
                        figure.savefig(staging / name, dpi=180, bbox_inches="tight")
                        outputs.append(name)
                finally:
                    plt.close(figure)
            for name in outputs:
                (staging / name).replace(directory / name)
    except (ImportError, RuntimeError, OSError) as error:
        return [], f"Figure generation unavailable ({error})."
    return outputs, ""


def _write_effect_figures(directory: Path, results: list[dict]) -> tuple[list[str], str]:
    """绘制已批准 AnalysisReport 的效应量与 95% CI，不重新计算统计量。"""
    effects = {}
    for item in results:
        analysis = item["analysis"]
        if not analysis:
            continue
        for metric, values in analysis.get("metric_diagnostics", {}).get("metrics", {}).items():
            delta = values.get("paired_improvement", values.get("paired_delta", {}))
            test = values.get("test", {})
            interval = test.get("confidence_interval", test.get("ci95"))
            mean = delta.get("mean") if isinstance(delta, dict) else None
            if (type(mean) not in (int, float) or not math.isfinite(float(mean))
                    or not isinstance(interval, list) or len(interval) != 2
                    or any(type(value) not in (int, float) or not math.isfinite(float(value))
                           for value in interval)):
                continue
            low, high = float(interval[0]), float(interval[1])
            effects.setdefault(metric, []).append(
                (item["dossier_ref"]["run_id"], float(mean), low, high),
            )
    if not effects:
        return [], ""
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except Exception as error:
        return [], f"matplotlib unavailable ({error})."
    outputs = []
    try:
        with TemporaryDirectory(dir=directory) as temporary:
            staging = Path(temporary)
            for metric, rows in sorted(effects.items()):
                figure, axis = plt.subplots(figsize=(max(6.0, min(len(rows) * 1.1, 14)), 4.2))
                try:
                    labels = []
                    for index, (run_id, mean, low, high) in enumerate(rows):
                        axis.errorbar(index, mean, yerr=[[max(0.0, mean - low)], [max(0.0, high - mean)]],
                                      fmt="o", color="#2563eb", ecolor="#6b7280", capsize=4)
                        labels.append(run_id)
                    axis.axhline(0.0, color="#9ca3af", linewidth=1, linestyle="--")
                    axis.set_xticks(range(len(labels)), labels, rotation=40, ha="right", fontsize=7)
                    axis.set_ylabel(f"{metric} paired improvement")
                    axis.set_title(f"Approved effect size and 95% CI: {metric}")
                    axis.grid(axis="y", alpha=0.2)
                    figure.tight_layout()
                    for suffix in ("pdf", "png"):
                        name = f"{_safe_slug(metric)}_effect_ci.{suffix}"
                        figure.savefig(staging / name, dpi=180, bbox_inches="tight")
                        outputs.append(name)
                finally:
                    plt.close(figure)
            for name in outputs:
                (staging / name).replace(directory / name)
    except (ImportError, RuntimeError, OSError) as error:
        return [], f"Figure generation unavailable ({error})."
    return outputs, ""


def _citation_keys(package: dict) -> dict[str, str]:
    """为冻结证据 ID 建立无碰撞且可重复的 BibTeX 键。"""
    identifiers = sorted({identifier for source in package["literature_sources"]
                          for identifier in source["citation_ids"]})
    return {identifier: "ref-" + hashlib.sha256(identifier.encode("utf-8")).hexdigest()[:16]
            for identifier in identifiers}


def _write_bibliography(path: Path, package: dict, sources: dict[str, Any], keys: dict[str, str]) -> list[str]:
    """从 WriterInputPackage 允许的文学证据元数据写 BibTeX，不创建新文献。"""
    rows = {}
    for source in package["literature_sources"]:
        payload = sources[source["path"]]
        for row in payload:
            identifier = row.get("evidence_id") or row.get("paper_id")
            if identifier in keys:
                rows[identifier] = row
    entries = []
    for identifier, key in keys.items():
        row = rows.get(identifier)
        if not row:
            raise ContractError(f"Registered literature metadata is missing for citation {identifier}")
        metadata = row.get("source") or {}
        fields = {
            "title": row.get("title"),
            "author": " and ".join(row.get("authors") or []),
            "year": row.get("year"),
            "url": metadata.get("url") or metadata.get("source_url") or row.get("source_url"),
            "doi": metadata.get("doi") or row.get("doi"),
            "note": row.get("locator"),
        }
        body = ",\n".join(f"  {name} = {{{_bib_escape(value)}}}"
                           for name, value in fields.items() if value not in (None, "", []))
        entries.append(f"@misc{{{key},\n{body}\n}}")
    path.write_text("\n\n".join(entries) + ("\n" if entries else ""), encoding="utf-8")
    return list(keys.values())


def _paper_document_class() -> str:
    """读取并校验 LaTeX 文档类；默认中文 ctexart，可切换 article。"""
    value = (os.environ.get(PAPER_TEMPLATE_ENV) or "ctexart").strip().lower()
    if value not in PAPER_CLASSES:
        raise ContractError(f"{PAPER_TEMPLATE_ENV} 只支持 {', '.join(PAPER_CLASSES)}，收到 {value}")
    return value


def _render_tex(markdown: str, tables: list[str], figures: list[str], citation_keys: dict[str, str],
                *, document_class: str = "ctexart") -> str:
    """把受 claims 门禁约束的现有 Markdown 正文排为论文与结果附录。"""
    lines = [
        rf"\documentclass[UTF8,11pt]{{{document_class}}}",
        r"\usepackage[a4paper,margin=2.4cm]{geometry}",
        r"\usepackage{array,booktabs,longtable}", r"\usepackage{graphicx}", r"\usepackage{amsmath,amssymb}",
        r"\usepackage{hyperref}", r"\usepackage{float}",
        r"\hypersetup{colorlinks=true,linkcolor=blue,urlcolor=blue,citecolor=blue}",
        r"\newcolumntype{L}[1]{>{\raggedright\arraybackslash}p{#1}}",
        r"\setlength{\emergencystretch}{1em}",
        r"\title{" + _tex(_markdown_title(markdown)) + "}", r"\author{AI Scientist}", r"\date{}",
        r"\begin{document}", r"\maketitle", "",
    ]
    if document_class == "article":
        lines.insert(1, r"\usepackage[UTF8]{ctex}")
    lines.extend(_markdown_body_tex(markdown, citation_keys))
    captions = {
        "verified_metrics.tex": "Supervisor-verified Dossier metrics",
        "per_seed_results.tex": "Paired scores by seed",
        "error_analysis.tex": "Approved ErrorAnalysis diagnostics",
        "error_findings.tex": "Approved ErrorAnalysis findings",
        "claims.tex": "Claims and evidence references",
    }
    lines.extend([r"\appendix", r"\section{Verified results and evidence}"])
    for table in tables:
        lines.extend([rf"\subsection{{{captions[table]}}}",
                      rf"{{\footnotesize\setlength{{\tabcolsep}}{{3pt}}\input{{tables/{table}}}}}"])
    for figure in figures:
        if figure.endswith("_by_seed.pdf"):
            caption = f"Supervisor-verified per-seed paired values for {_tex(figure.removesuffix('_by_seed.pdf'))}."
        elif figure.endswith("_effect_ci.pdf"):
            caption = ("Approved effect size and 95% confidence interval for "
                       f"{_tex(figure.removesuffix('_effect_ci.pdf'))}.")
        else:
            continue
        lines.extend([r"\begin{figure}[H]\centering",
                      rf"\includegraphics[width=.9\linewidth]{{figures/{figure}}}",
                      rf"\caption{{{caption}}}",
                      r"\end{figure}"])
    if _CITATION_RE.search(markdown):
        lines.extend([r"\clearpage", r"\bibliographystyle{plain}", r"\bibliography{refs}"])
    else:
        lines.extend([r"\section*{References}", "The report does not cite any literature."])
    lines.extend([r"\end{document}", ""])
    return "\n".join(lines)


def _markdown_title(markdown: str) -> str:
    """读取现有 Writer 报告标题，缺失时用通用标题。"""
    for line in markdown.splitlines():
        if line.startswith("# "):
            return line[2:].strip()
    return "Verified Research Report"


def _markdown_body_tex(markdown: str, citation_keys: dict[str, str]) -> list[str]:
    """保留现有报告事实段落，将 Markdown 标题与注册文献标记转成 LaTeX。"""
    lines = []
    current_list = False
    in_abstract = False
    for line in markdown.splitlines():
        if line.startswith("# "):
            continue
        if line.startswith("## "):
            if current_list:
                lines.append(r"\end{itemize}")
                current_list = False
            heading = line[3:].strip()
            if heading.casefold() == "abstract":
                lines.extend([r"\begin{abstract}"])
                in_abstract = True
            else:
                if in_abstract:
                    lines.append(r"\end{abstract}")
                    in_abstract = False
                lines.append(r"\section{" + _tex(heading) + "}")
            continue
        text = line.strip()
        if not text:
            if current_list:
                lines.append(r"\end{itemize}")
                current_list = False
            lines.append("")
            continue
        if text.startswith("- "):
            if not current_list:
                lines.append(r"\begin{itemize}")
                current_list = True
            lines.append(r"\item " + _inline_tex(text[2:], citation_keys))
            continue
        if current_list:
            lines.append(r"\end{itemize}")
            current_list = False
        lines.append(_inline_tex(text, citation_keys))
    if current_list:
        lines.append(r"\end{itemize}")
    if in_abstract:
        lines.append(r"\end{abstract}")
    return lines


def _inline_tex(text: str, citation_keys: dict[str, str]) -> str:
    """转义普通文字，同时只保留 WriterInputPackage 登记的引用命令。"""
    parts = []
    cursor = 0
    for match in _CITATION_RE.finditer(text):
        identifier = match.group(1)
        key = citation_keys.get(identifier)
        if not key:
            raise ContractError(f"LaTeX report contains an unregistered citation: {identifier}")
        parts.append(_tex(text[cursor:match.start()]))
        parts.append(r"\cite{" + key + "}")
        cursor = match.end()
    parts.append(_tex(text[cursor:]))
    return "".join(parts)


def _tex(value: Any, *, table_cell: bool = False) -> str:
    """转义 LaTeX 特殊字符，保留 Unicode 文本与报告数值。"""
    mapping = {"\\": r"\textbackslash{}", "&": r"\&", "%": r"\%", "$": r"\$",
               "#": r"\#", "_": r"\_\allowbreak{}", "{": r"\{", "}": r"\}",
               "~": r"\textasciitilde{}", "^": r"\textasciicircum{}"}
    if table_cell:
        mapping["/"] = r"/\allowbreak{}"
    return "".join(mapping.get(character, character) for character in str(value if value is not None else ""))


def _bib_escape(value: Any) -> str:
    """转义 BibTeX 元数据中的结构字符。"""
    return str(value).replace("{", "(").replace("}", ")").replace("\\", "")


def _number(value: Any) -> str:
    """格式化 Dossier/AnalysisReport 的现存有限数值，不改变其含义。"""
    if type(value) not in (int, float) or not math.isfinite(float(value)):
        raise ContractError("Academic paper table contains a non-finite or non-numeric value")
    return format(float(value), ".7g")


def _result_sha256(result: dict) -> str:
    """复用 ExperimentDossier 规范化 JSON 算法核对 ResearchTree 结果。"""
    payload = json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _safe_slug(value: str) -> str:
    """为图表文件名生成只含 ASCII 字母、数字和下划线的短标识。"""
    slug = re.sub(r"[^A-Za-z0-9]+", "_", value).strip("_").lower()
    if slug == value and len(slug) <= 48:
        return slug
    return f"{slug[:36] or 'metric'}_{hashlib.sha256(value.encode('utf-8')).hexdigest()[:10]}"


def _render_readme(package: dict, tables: list[str], figures: list[str], figure_issue: str,
                   citation_count: int) -> str:
    """记录生成来源、可选图表状态和手动编译步骤。"""
    lines = ["# Paper artifacts", "",
             "`paper.md`, `claims.jsonl`, and `checklist.md` remain the evidence-gated report outputs.",
             "This directory adds a deterministic LaTeX rendering of `paper.md` and source-bound tables.",
             "All results and citations are read through the hashed `writer_input.json` source allowlist.", "",
             f"- research: `{package['research_id']}`",
             f"- outcome: `{package['research_outcome']}`",
             f"- registered citations: {citation_count}",
             f"- tables: {', '.join(tables)}",
             f"- figures: {', '.join(figures) if figures else 'none'}"]
    if figure_issue:
        lines.append(f"- figure status: {figure_issue}")
    lines.extend(["", "Tables display up to seven significant digits. Exact values are available through `writer_input.json`.",
                  "", "## Compile PDF manually", "",
                  "Run the PDF build after WRITE. It uses Tectonic when available or XeLaTeX and `ctex` with BibTeX for citations.", "",
                  "```powershell", "./build.ps1", "```", "",
                  "```bash", "make", "```", "",
                  "With Tectonic, run `tectonic -X compile paper.tex` from this directory.", "",
                  "`paper.template.tex` is the deterministic source; `paper.tex` is the build entry point.",
                  "`refs.bib` contains only source IDs registered in the WriterInputPackage.", ""])
    return "\n".join(lines)


def _write_build_files(directory: Path, *, bibliography: bool) -> None:
    """提供 Tectonic 和 XeLaTeX/BibTeX 构建命令，供 WRITE 结束后运行。"""
    latex = "xelatex -interaction=nonstopmode -halt-on-error paper.tex"
    commands = [latex, "bibtex paper", latex, latex] if bibliography else [latex, latex]
    (directory / "Makefile").write_text(
        "PAPER_FIGURES := $(wildcard figures/*.pdf)\n\n"
        "paper.pdf: paper.tex refs.bib tables/*.tex $(PAPER_FIGURES)\n"
        "\t@if command -v tectonic >/dev/null 2>&1; then \\\n"
        "\t  tectonic -X compile --untrusted paper.tex; \\\n"
        "\telse \\\n"
        + "".join(f"\t  {command} && \\\n" for command in commands[:-1])
        + f"\t  {commands[-1]}; \\\n\tfi\n\n"
        "clean:\n"
        "\trm -f paper.aux paper.bbl paper.blg paper.log paper.out paper.pdf\n",
        encoding="utf-8",
    )
    (directory / "build.ps1").write_text(
        "$ErrorActionPreference = 'Stop'\n"
        "Push-Location -LiteralPath $PSScriptRoot\n"
        "try {\n"
        "  if (Get-Command tectonic -ErrorAction SilentlyContinue) {\n"
        "    tectonic -X compile --untrusted paper.tex\n"
        "    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }\n"
        "  } else {\n"
        + "".join(f"    {command}\n    if ($LASTEXITCODE -ne 0) {{ exit $LASTEXITCODE }}\n" for command in commands)
        + "  }\n} finally {\n  Pop-Location\n}\n",
        encoding="utf-8",
    )


def _append_checklist(path: Path, checks: list[dict]) -> None:
    """把阶段实际返回的排版门禁写入正式 checklist。"""
    existing = path.read_text(encoding="utf-8") if path.is_file() else "# 写作门禁\n"
    base = existing.split(_CHECKLIST_MARKER, 1)[0].rstrip()
    lines = [base, "", _CHECKLIST_MARKER, "", "| 检查 | 状态 | 详情 |", "|---|---|---|"]
    for check in checks:
        verdict = "PASS" if check["ok"] else check["severity"].upper()
        detail = check["detail"].replace("|", r"\|").replace("\n", " ")
        lines.append(f"| {check['id']} | {verdict} | {detail} |")
    lines.append("| PAPER-PDF | NOT RUN | PDF 编译由作者单独运行 `build.ps1` 或 `make` |")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _has_valid_tex_structure(tex: str, tables: list[str], figures: list[str]) -> bool:
    """检查 LaTeX 文档边界、生成输入和 bibliography 路径能被项目产物满足。"""
    if "\\begin{document}" not in tex or "\\end{document}" not in tex:
        return False
    inputs = set(re.findall(r"\\input\{tables/([^}]+)\}", tex))
    included_figures = set(re.findall(r"\\includegraphics(?:\[[^]]*\])?\{figures/([^}]+)\}", tex))
    return inputs == set(tables) and included_figures == {name for name in figures if name.endswith(".pdf")}


def _citations_resolve(tex: str, keys: dict[str, str], references: list[str]) -> bool:
    """确认正文 citation keys 均由当前已登记文献生成。"""
    used = {key for group in re.findall(r"\\cite\{([^}]+)\}", tex) for key in group.split(",")}
    return (not used or r"\bibliography{refs}" in tex) and used <= set(keys.values()) == set(references)
