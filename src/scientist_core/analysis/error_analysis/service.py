"""Create deterministic diagnostics from verified paired experiment results."""
from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from ...contracts.loader import (now_iso, sha256_file, validate_artifact, write_json_atomic,
                                 write_jsonl_atomic)
from ..models import AnalysisTaskSpec
from ..research_result_adapter import ResearchResultAdapter, SamplePredictions, VerifiedResearchRun
from .statistics import adjust_pvalues, describe, paired_t_test, sign_test

CASE_LIMIT = 3
ALPHA = 0.05


class ErrorAnalysisService:
    """Analyze only a run with an intact Supervisor verification manifest."""

    def __init__(self, adapter: ResearchResultAdapter | None = None) -> None:
        self.adapter = adapter or ResearchResultAdapter()

    def analyze(self, experiment_directory: Path, node: dict) -> dict:
        """Write reproducible statistical records to this experiment run's analysis directory."""
        directory = experiment_directory.resolve()
        verified = self.adapter.adapt(directory, node)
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

        statistics = self._statistics(verified)
        cases = _cases(verified)
        issues = _issues(verified, statistics)
        factors: list[dict[str, Any]] = []
        write_json_atomic(analysis_dir / "stats.json", statistics)
        write_jsonl_atomic(analysis_dir / "issues.jsonl", issues)
        write_jsonl_atomic(analysis_dir / "cases.jsonl", cases)
        write_jsonl_atomic(analysis_dir / "factors.jsonl", factors)
        _ensure_confirmations(analysis_dir / "confirmations.md")
        (analysis_dir / "report.md").write_text(_render_report(verified, statistics, cases, issues), encoding="utf-8")

        output_names = (
            "analysis_task.json", "stats.json", "issues.jsonl", "cases.jsonl", "factors.jsonl",
            "confirmations.md", "report.md",
        )
        output_files = {name: sha256_file(analysis_dir / name) for name in output_names}
        limitations = list(statistics["limitations"])
        if not verified.candidate_samples:
            limitations.append("Supervisor-verified result does not expose reference targets for sample-level error cases.")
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

    @staticmethod
    def _statistics(verified: VerifiedResearchRun) -> dict:
        metrics = {}
        p_values = []
        p_metric_names = []
        for name in verified.metrics:
            pair = verified.paired_values[name]
            baseline = pair["baseline"]
            candidate = pair["candidate"]
            raw_differences = [right - left for left, right in zip(baseline, candidate)]
            sign = 1.0 if verified.directions[name] == "maximize" else -1.0
            improvements = [sign * value for value in raw_differences]
            test = paired_t_test(improvements, ALPHA)
            fallback = None
            if not test["usable"] and len(improvements) >= 2:
                fallback = sign_test(improvements)
            p_value = (test["p_value"] if test["usable"] else
                       fallback.get("p_value") if fallback and fallback.get("usable") else None)
            p_adjusted = None
            if p_value is not None:
                p_values.append(float(p_value))
                p_metric_names.append(name)
            metrics[name] = {
                "direction": verified.directions[name],
                "baseline": describe(baseline),
                "candidate": describe(candidate),
                "paired_delta": describe(raw_differences),
                "paired_improvement": describe(improvements),
                "test": test,
                "fallback_test": fallback,
                "p_value": p_value,
                "p_adjusted": p_adjusted,
                "ci95": test["ci95"] if test["usable"] else None,
                "effect_size": test["effect_size"] if test["usable"] else None,
                "sensitivity_leave_one_seed_out": _sensitivity(improvements),
            }
        adjusted, used = adjust_pvalues(p_values, "holm") if len(p_values) > 1 else (p_values, "none")
        for metric, value in zip(p_metric_names, adjusted):
            metrics[metric]["p_adjusted"] = value
        limitations = []
        if len(verified.paired_values[verified.primary_metric]["baseline"]) < 2:
            limitations.append("Fewer than two paired seeds prevent an uncertainty interval and a seed-level significance test.")
        limitations.append("The active experiment protocol has no registered statistical plan, so tests are diagnostic and exploratory.")
        return {
            "schema_version": 1,
            "run_id": verified.run_id,
            "research_id": verified.research_id,
            "hypothesis_id": verified.hypothesis_id,
            "experiment_id": verified.experiment_id,
            "experiment_kind": verified.experiment_kind,
            "primary_metric": verified.primary_metric,
            "seed_count": len(verified.paired_values[verified.primary_metric]["baseline"]),
            "analysis_plan": {
                "test": "paired_t_test",
                "fallback": "sign_test_when_t_test_is_unusable",
                "alpha": ALPHA,
                "p_adjustment": used,
                "preregistered": False,
                "interpretation": "diagnostic_only",
            },
            "metrics": metrics,
            "limitations": limitations,
            "generated_at": now_iso(),
        }


def _sensitivity(values: list[float]) -> dict:
    if len(values) < 2:
        return {"available": False, "leave_one_seed_out_means": [], "direction_stable": None}
    means = [(sum(values[:index] + values[index + 1:]) / (len(values) - 1))
             for index in range(len(values))]
    overall = sum(values) / len(values)
    stable = all((value >= 0) == (overall >= 0) for value in means)
    return {"available": True, "leave_one_seed_out_means": means, "direction_stable": stable}


def _cases(verified: VerifiedResearchRun) -> list[dict]:
    errors: list[tuple[SamplePredictions, int, str, float]] = []
    correct: list[tuple[SamplePredictions, int, str, float]] = []
    for cell in verified.candidate_samples:
        for index, (sample_id, target, prediction) in enumerate(zip(cell.sample_ids, cell.targets, cell.predictions)):
            if cell.target_name == "labels":
                mismatch = target != prediction
                score = 1.0 if mismatch else 0.0
            else:
                try:
                    error = abs(float(target) - float(prediction))
                except (TypeError, ValueError):
                    continue
                mismatch = not math.isclose(error, 0.0, abs_tol=1e-12)
                score = error
            item = (cell, index, str(sample_id), score)
            (errors if mismatch else correct).append(item)
    errors.sort(key=lambda item: (-item[3], item[0].seed, item[2]))
    correct.sort(key=lambda item: (item[3], item[0].seed, item[2]))
    selected = [("bad", item) for item in errors[:CASE_LIMIT]] + [("good", item) for item in correct[:CASE_LIMIT]]
    records = []
    for number, (kind, (cell, index, sample_id, score)) in enumerate(selected, 1):
        target, prediction = cell.targets[index], cell.predictions[index]
        observation = f"Candidate predicted {prediction!r} for sample {sample_id}, verified target was {target!r}."
        if cell.target_name == "targets":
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
            "gap": "Prediction differs from target." if kind == "bad" else "Prediction matches target.",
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


def _issues(verified: VerifiedResearchRun, statistics: dict) -> list[dict]:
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


def _render_report(verified: VerifiedResearchRun, statistics: dict, cases: list[dict], issues: list[dict]) -> str:
    lines = [
        "# Error Analysis",
        "",
        f"- Research run: `{verified.run_id}`",
        f"- Experiment: `{verified.experiment_id}` ({verified.experiment_kind})",
        f"- Supervisor verification: `{verified.manifest_sha256}`",
        f"- Paired seeds: {statistics['seed_count']}",
        "",
        "Statistical tests are diagnostic only because the active experiment protocol has no registered statistical plan.",
        "",
        "## Metric summaries",
        "",
        "| Metric | Baseline mean | Candidate mean | Mean improvement | 95% CI | p | Holm-adjusted p |",
        "| --- | ---: | ---: | ---: | --- | ---: | ---: |",
    ]
    for metric, item in statistics["metrics"].items():
        interval = item["ci95"]
        ci = "not estimable" if interval is None else f"[{interval[0]:.4g}, {interval[1]:.4g}]"
        p_value = "not tested" if item["p_value"] is None else f"{item['p_value']:.4g}"
        p_adjusted = "not tested" if item["p_adjusted"] is None else f"{item['p_adjusted']:.4g}"
        lines.append(f"| {metric} | {item['baseline']['mean']:.4g} | {item['candidate']['mean']:.4g} | "
                     f"{item['paired_improvement']['mean']:.4g} | {ci} | {p_value} | {p_adjusted} |")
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
    lines.extend(["", "No causal factor was inferred because the current Supervisor result does not carry verified feature metadata.", ""])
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
