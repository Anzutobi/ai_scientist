"""Create deterministic diagnostics from verified paired experiment results."""
from __future__ import annotations

from collections import Counter
import math
from pathlib import Path
from typing import Any

from ...contracts.loader import (now_iso, sha256_file, validate_artifact, write_json_atomic,
                                 write_jsonl_atomic)
from ..models import AnalysisTaskSpec
from .engine import StatisticalAnalysisEngine
from ..research_result_adapter import (AnalysisInput, ResearchResultAdapter, SamplePredictions,
                                       verified_prediction_jsonl)

CASE_LIMIT = 3


class ErrorAnalysisService:
    """Analyze only a run with an intact Supervisor verification manifest."""

    def __init__(self, adapter: ResearchResultAdapter | None = None) -> None:
        self.adapter = adapter or ResearchResultAdapter()

    def analyze(self, experiment_directory: Path, node: dict) -> dict:
        """Write reproducible statistical records to this experiment run's analysis directory."""
        directory = experiment_directory.resolve()
        return self.analyze_input(directory, self.adapter.adapt(directory, node))

    def analyze_input(self, directory: Path, verified: AnalysisInput) -> dict:
        """Diagnose a typed, verified aggregate result with optional retained sample evidence."""
        task = AnalysisTaskSpec(
            task_id=f"error-analysis-{verified.run_id}",
            research_id=verified.research_id,
            hypothesis_id=verified.hypothesis_id,
            analysis_type="error_diagnostic",
            parameters={
                "experiment_run_id": verified.run_id,
                "experiment_id": verified.experiment_id,
                "experiment_kind": verified.experiment_kind,
                "source_manifest_sha256": verified.manifest_sha256,
                "source_result_sha256": verified.result_sha256,
                "experiment_protocol_sha256": verified.protocol_sha256,
            },
            dataset_ref=verified.dataset_ref,
        )
        analysis_dir = directory / "analysis" / "error_analysis"
        analysis_dir.mkdir(parents=True, exist_ok=True)
        write_json_atomic(analysis_dir / "analysis_task.json", task.to_dict())

        statistics = StatisticalAnalysisEngine().analyze(verified)
        cases = _cases(verified) if verified.experiment_kind == "CONFIRMATION" else []
        issues = _issues(verified, statistics)
        questions = _exploration_questions(verified, statistics)
        if questions:
            # Retain a bounded handoff only when there is a question to approve.
            sample_data = verified_prediction_jsonl(verified.candidate_samples, max_bytes=8_000_000)
            if sample_data is None:
                questions = []
                statistics["limitations"].append("Verified sample export exceeds the supplementary exploration budget.")
            else:
                (analysis_dir / "verified_samples.jsonl").write_bytes(sample_data)
        statistics["exploration_questions"] = questions
        write_json_atomic(analysis_dir / "stats.json", statistics)
        write_jsonl_atomic(analysis_dir / "issues.jsonl", issues)
        write_jsonl_atomic(analysis_dir / "cases.jsonl", cases)
        factors = _factors(questions, cases)
        write_jsonl_atomic(analysis_dir / "factors.jsonl", factors)
        limitations = list(statistics["limitations"])
        if not verified.sample_level_available:
            limitations.append("No eligible sample IDs, targets, and predictions are available; diagnosis uses verified aggregate metrics only.")
        elif len(verified.candidate_samples) < statistics["seed_count"]:
            limitations.append("Sample-level details cover only the seeds with retained verified sidecars.")
        analysis = _analysis_report(verified, statistics, issues, cases, factors, limitations)
        validate_artifact("analysis_report", analysis)
        write_json_atomic(analysis_dir / "analysis.json", analysis)
        _ensure_confirmations(analysis_dir / "confirmations.md")
        (analysis_dir / "report.md").write_text(_render_report(verified, statistics, cases, issues), encoding="utf-8")

        output_names = (
            "analysis_task.json", "analysis.json", "stats.json", "issues.jsonl", "cases.jsonl", "factors.jsonl",
            "confirmations.md", "report.md", *(("verified_samples.jsonl",) if questions else ()),
        )
        output_files = {name: sha256_file(analysis_dir / name) for name in output_names}
        record = {
            "schema_version": 1,
            "task_id": task.task_id,
            "research_id": verified.research_id,
            "hypothesis_id": verified.hypothesis_id,
            "experiment_run_id": verified.run_id,
            "analysis_type": "error_diagnostic",
            "status": "LIMITED" if limitations else "COMPLETED",
            "verification_status": "VERIFIED",
            "source_sha256": verified.source_sha256,
            "source_manifest_sha256": verified.manifest_sha256,
            "source_result_sha256": verified.result_sha256,
            "experiment_protocol_sha256": verified.protocol_sha256,
            "output_files": output_files,
            "generated_at": now_iso(),
            "limitations": limitations,
        }
        validate_artifact("analysis_record", record)
        write_json_atomic(analysis_dir / "analysis_record.json", record)
        return record


def _cases(verified: AnalysisInput) -> list[dict]:
    errors: list[tuple[SamplePredictions, int, str, float]] = []
    correct: list[tuple[SamplePredictions, int, str, float]] = []
    for cell in verified.candidate_samples:
        for index, (sample_id, target, prediction) in enumerate(zip(cell.sample_ids, cell.targets, cell.predictions)):
            if verified.task_type == "classification":
                mismatch = target != prediction
                score = 1.0 if mismatch else 0.0
            else:
                try:
                    error = abs(float(target) - float(prediction))
                except (TypeError, ValueError):
                    continue
                mismatch = True
                score = error
            item = (cell, index, str(sample_id), score)
            (errors if mismatch else correct).append(item)
    errors.sort(key=lambda item: (-item[3], item[0].seed, item[2]))
    correct.sort(key=lambda item: (item[3], item[0].seed, item[2]))
    if verified.task_type == "regression":
        # Contrasting high and low residuals is meaningful even without an exact fit.
        if len(errors) > 1 and errors[0][3] > errors[-1][3]:
            low = errors[-1][3]
            correct = [item for item in reversed(errors) if item[3] == low][:CASE_LIMIT]
            errors = [item for item in errors if item[3] > low]
        else:
            errors = []
    selected = [("bad", item) for item in errors[:CASE_LIMIT]] + [("good", item) for item in correct[:CASE_LIMIT]]
    records = []
    for number, (kind, (cell, index, sample_id, score)) in enumerate(selected, 1):
        target, prediction = cell.targets[index], cell.predictions[index]
        observation = f"Candidate predicted {prediction!r} for sample {sample_id}, verified target was {target!r}."
        if verified.task_type == "regression":
            observation += f" Absolute residual was {score:.6g}."
        relative = f"{cell.cell_id}/evaluator/reference.json#/{cell.target_name}/{index}"
        prediction_ref = f"{cell.cell_id}/worker/predictions.json#/predictions/{index}"
        records.append({
            "case_id": f"case-{number:03d}",
            "kind": kind,
            "source": {"run_id": verified.run_id, "cell_id": cell.cell_id, "seed": cell.seed,
                       "record": index + 1, "path": relative},
            "observation": observation,
            "expectation": "The candidate prediction should match its Supervisor-verified target.",
            "gap": (f"Absolute residual {score:.6g}." if verified.task_type == "regression" else
                    "Prediction differs from target." if kind == "bad" else "Prediction matches target."),
            "selection_rule": ("Largest absolute verified prediction error, ordered by seed and sample ID."
                               if kind == "bad" else "Smallest verified prediction error, ordered by seed and sample ID."),
            "evidence": [relative, prediction_ref],
            "linked_issues": [],
            "exploratory": True,
            "created_at": now_iso(),
        })
    for record in records:
        validate_artifact("case", record)
    return records


def _exploration_questions(verified: AnalysisInput, stats: dict) -> list[dict]:
    """Propose questions tied to observed discrepancies with usable sample evidence."""
    if not verified.sample_level_available:
        return []
    metric = verified.primary_metric
    if stats["metrics"][metric]["sensitivity_leave_one_seed_out"]["direction_stable"] is False:
        return [{"question_id": "seed-instability",
                 "question": "Which verified holdout samples or categories contribute to the change in direction across seeds?",
                 "evidence_refs": [f"stats.json#/metrics/{metric}"]}]
    if verified.task_type != "classification":
        return []
    rows = []
    for cell in verified.candidate_samples:
        counts = Counter(cell.targets)
        errors = Counter(target for target, prediction in zip(cell.targets, cell.predictions) if target != prediction)
        comparable = [errors[label] / count for label, count in counts.items() if count > 1]
        if len(comparable) > 1 and max(comparable) > min(comparable):
            rows.append({"seed": cell.seed, "classes": [
                {"label": label, "sample_count": count, "errors": errors[label]}
                for label, count in sorted(counts.items())
            ]})
    if not rows:
        return []
    return [{"question_id": "class-error-difference",
             "question": "Which verified target categories have higher candidate error rates, and does the pattern repeat across available seeds?",
             "evidence_refs": ["stats.json#/exploration_questions/0"], "observations": rows}]


def _factors(questions: list[dict], cases: list[dict]) -> list[dict]:
    """Document candidate factors with supporting and comparison cases when available."""
    bad = [case["case_id"] for case in cases if case["kind"] == "bad"]
    good = [case["case_id"] for case in cases if case["kind"] == "good"]
    if not questions or not bad or not good or questions[0]["question_id"] != "class-error-difference":
        return []
    factor = {
        "factor_id": "fac-001", "level": "data",
        "statement": "The candidate's error rate varies across verified target categories in at least one seed.",
        "mechanism": "Target category may be associated with prediction difficulty. The underlying mechanism is unknown.",
        "supports": bad, "controls": good, "confidence": "low", "status": "exploratory",
        "evidence": questions[0]["evidence_refs"],
        "falsification": "Compare class-wise error rates and sample counts separately across the available seeds.",
        "feedback": {"action": questions[0]["question"], "target": "verified_samples.jsonl",
                     "verification": "Report each category denominator and consistency across seeds.",
                     "scope": "data", "requires_plan_revision": False, "status": "proposed"},
        "human_confirmed": False, "created_at": now_iso(),
    }
    validate_artifact("factor", factor)
    return [factor]


def _issues(verified: AnalysisInput, statistics: dict) -> list[dict]:
    if statistics["seed_count"] >= 2:
        return []
    record = {
        "issue_id": "iss-001",
        "root_cause": "analysis",
        "retryable": False,
        "learnable": False,
        "severity": "minor",
        "evidence": [f"stats.json#/metrics/{verified.primary_metric}"],
        "impact": "One paired seed does not provide a seed-level uncertainty estimate.",
        "action": "Use the approved confirmation protocol to collect additional paired seeds before drawing a statistical conclusion.",
        "needs_rerun": False,
        "created_at": now_iso(),
    }
    validate_artifact("issue", record)
    return [record]


def _render_report(verified: AnalysisInput, statistics: dict, cases: list[dict], issues: list[dict]) -> str:
    lines = [
        "# Error Analysis",
        "",
        f"- Research run: `{verified.run_id}`",
        f"- Experiment: `{verified.experiment_id}` ({verified.experiment_kind})",
        f"- Supervisor verification: `{verified.manifest_sha256}`",
        f"- Paired seeds: {statistics['seed_count']}",
        "",
        ("Pilot is a feasibility signal. Statistical significance and confidence intervals are not estimated."
         if verified.experiment_kind == "PILOT" else
         "Conditional inference follows the registered analysis plan." if verified.statistical_plan else
         "Statistical tests are diagnostic only because the active experiment protocol has no registered statistical plan."),
        "",
        "## Metric summaries",
        "",
        f"| Metric | {statistics['analysis_plan']['comparator'].title()} mean | Candidate mean | Mean improvement | {statistics['analysis_plan']['confidence_level']:.0%} CI | p | Adjusted p |",
        "| --- | ---: | ---: | ---: | --- | ---: | ---: |",
    ]
    for metric, item in statistics["metrics"].items():
        interval = item["confidence_interval"]
        ci = "not estimable" if interval is None else f"[{interval[0]:.4g}, {interval[1]:.4g}]"
        p_value = "not tested" if item["p_value"] is None else f"{item['p_value']:.4g}"
        p_adjusted = "not tested" if item["p_adjusted"] is None else f"{item['p_adjusted']:.4g}"
        lines.append(f"| {metric} | {item['baseline']['mean']:.4g} | {item['candidate']['mean']:.4g} | "
                     f"{item['paired_improvement']['mean']:.4g} | {ci} | {p_value} | {p_adjusted} |")
    comparisons = [(metric, item, comparison_id, row)
                   for metric, item in statistics["metrics"].items()
                   for comparison_id, row in (item.get("comparisons") or {}).items()]
    if comparisons:
        lines.extend([
            "", "## Group comparisons", "",
            "| Metric | Comparison | Reference group | Target group | Mean improvement | p | Adjusted p |",
            "| --- | --- | --- | --- | ---: | ---: | ---: |",
        ])
        for metric, _, comparison_id, row in comparisons:
            p_value = "not tested" if row["p_value"] is None else f"{row['p_value']:.4g}"
            p_adjusted = "not tested" if row["p_adjusted"] is None else f"{row['p_adjusted']:.4g}"
            lines.append(f"| {metric} | {comparison_id} | {row['reference_group']} | {row['target_group']} | "
                         f"{row['paired_improvement']['mean']:.4g} | {p_value} | {p_adjusted} |")
    lines.extend(["", "## Sensitivity", ""])
    for metric, item in statistics["metrics"].items():
        sensitivity = item["sensitivity_leave_one_seed_out"]
        status = "not available" if not sensitivity["available"] else str(sensitivity["direction_stable"])
        lines.append(f"- {metric} leave-one-seed-out direction stability · {status}")
    lines.extend(["", "## Verified prediction cases", ""])
    lines.append(f"- Selected {sum(case['kind'] == 'bad' for case in cases)} error cases and "
                 f"{sum(case['kind'] == 'good' for case in cases)} correct cases from verified candidate predictions.")
    lines.extend(["", "## Issues", ""])
    lines.extend([f"- {issue['impact']} Next action · {issue['action']}" for issue in issues] or ["- No statistical-analysis issue was recorded."])
    lines.extend(["", "## Limitations", "", *[f"- {item}" for item in statistics["limitations"]]])
    if not verified.sample_level_available:
        lines.append("- Sample-level diagnosis was unavailable. This report uses verified aggregate metrics.")
    lines.extend(["", "## Questions for Planner review", ""])
    lines.extend(f"- {item['question']}" for item in statistics["exploration_questions"])
    lines.append("")
    return "\n".join(lines)


def _ensure_confirmations(path: Path) -> None:
    if path.exists():
        return
    path.write_text(
        "# Confirmations\n\n"
        "| factor_id | decision | reviewer | date | linked_revision | note |\n"
        "|---|---|---|---|---|---|\n",
        encoding="utf-8",
    )


def _analysis_report(verified: AnalysisInput, statistics: dict, issues: list[dict],
                     cases: list[dict], factors: list[dict], limitations: list[str]) -> dict:
    """合并确定性统计与有界证据发现，保留旧产物供当前 Gate 调用。"""
    findings = []
    for item in issues:
        findings.append({
            "finding_id": item["issue_id"], "category": "analysis_issue", "severity": item["severity"],
            "description": f"{item['impact']} 下一步 · {item['action']}",
            "evidence_refs": list(item["evidence"]), "scope": item["root_cause"],
            "exploratory_only": False,
        })
    for item in cases:
        findings.append({
            "finding_id": item["case_id"],
            "category": "error_case" if item["kind"] == "bad" else "correct_case",
            "severity": "info", "description": item["observation"],
            "evidence_refs": list(item["evidence"]), "scope": "verified candidate prediction sample",
            "exploratory_only": True,
        })
    for item in factors[:4]:
        feedback = item.get("feedback", {})
        findings.append({
            "finding_id": item["factor_id"], "category": "analysis_factor", "severity": "info",
            "description": str(feedback.get("action", ""))[:1200],
            "evidence_refs": [str(feedback.get("target"))] if feedback.get("target") else [],
            "scope": str(item.get("scope", "diagnostic")), "exploratory_only": True,
        })
    return {
        "schema_version": 1, "analysis_id": f"AN-{verified.run_id}",
        "research_id": verified.research_id, "hypothesis_id": verified.hypothesis_id,
        "experiment_id": verified.experiment_id, "run_id": verified.run_id, "status": "COMPLETED",
        "source": {"verification_status": "VERIFIED", "manifest_sha256": verified.manifest_sha256,
                   "result_sha256": verified.result_sha256, "protocol_sha256": verified.protocol_sha256},
        "scope": {"experiment_kind": verified.experiment_kind, "primary_metric": verified.primary_metric,
                  "seed_count": statistics["seed_count"],
                  "sample_level_available": verified.sample_level_available},
        "metric_diagnostics": statistics, "findings": findings[:20],
        "exploration_candidates": [{**item, "interpretation": "EXPLORATORY_ONLY"}
                                    for item in statistics["exploration_questions"][:8]],
        "limitations": limitations,
    }
