"""基于核验结果和实验前登记计划，生成可追溯的统计证据。"""
from __future__ import annotations

import hashlib
import json
import random
from typing import Any
from statistics import mean

from .statistics import adjust_pvalues, describe, paired_t_test, sign_test, signed_rank_test
from ..research_result_adapter import AnalysisInput
from ...contracts.loader import now_iso
from ...research.protocol_compiler import validate_statistical_plan


class StatisticalAnalysisEngine:
    """分析配对实验结果，并保留样本单位与适用范围限制。"""

    def analyze(self, verified: AnalysisInput) -> dict:
        """在 ErrorAnalysis 阶段读取已核验数据及冻结的统计计划。"""
        plan = verified.statistical_plan
        if plan is not None and validate_statistical_plan(plan):
            raise ValueError("统计计划未通过协议编译，拒绝执行推断分析")
        if plan and "comparisons" in plan:
            return self._analyze_comparisons(verified, plan)
        return self._analyze_legacy(verified, plan)

    def _analyze_legacy(self, verified: AnalysisInput, plan: dict | None) -> dict:
        """执行旧版单一对照统计计划，保留既有分析产物结构。"""
        pilot = verified.experiment_kind == "PILOT"
        descriptive = pilot or bool(verified.condition_indexes) or bool(plan and plan["test"] == "descriptive_only")
        metrics: dict[str, Any] = {}
        p_values = []
        alpha = float(plan["alpha"]) if plan else 0.05
        alternative = plan["alternative"] if plan else "two-sided"
        confidence_level = float(plan["confidence_level"]) if plan else 0.95
        for name in verified.metrics:
            pair = verified.paired_values[name]
            comparator = plan.get("comparator", "baseline") if plan else "baseline"
            baseline, candidate = pair[comparator], pair["candidate"]
            differences = [right - left for left, right in zip(baseline, candidate)]
            direction = 1.0 if verified.directions[name] == "maximize" else -1.0
            improvements = [direction * value for value in differences]
            test_name = plan["test"] if plan else "paired_t_test"
            test = ({"test": "not_run_descriptive_only", "n": len(improvements), "mean_diff": mean(improvements),
                     "p_value": None, "ci95": None, "effect_size": None, "usable": False,
                     "reason": "Descriptive analysis of the paired outcomes. No inferential test was run."}
                    if descriptive else _run_test(test_name, improvements, alpha, alternative, confidence_level))
            fallback = None
            if plan is None and not descriptive and not test["usable"] and len(improvements) >= 2:
                fallback = sign_test(improvements)
            p_value = (test["p_value"] if test["usable"] else
                       fallback.get("p_value") if fallback and fallback.get("usable") else None)
            p_values.append(p_value)
            metrics[name] = {
                "direction": verified.directions[name], "baseline": describe(baseline),
                "candidate": describe(candidate), "paired_delta": describe(differences),
                "paired_improvement": describe(improvements),
                "paired_by_seed": [
                    {"seed": seed, "baseline": base, "candidate": cand, "improvement": gain,
                     **({"condition_index": verified.condition_indexes[index]}
                        if verified.condition_indexes else {})}
                    for index, (seed, base, cand, gain) in enumerate(
                        zip(verified.seeds, baseline, candidate, improvements))],
                "test": test, "fallback_test": fallback, "p_value": p_value, "p_adjusted": None,
                "confidence_interval": test.get("confidence_interval"),
                "direction_consistency": sum(v > 0 for v in improvements) / len(improvements),
                "ci95": test.get("ci95") if test["usable"] else None,
                "effect_size": test.get("effect_size") if test["usable"] else None,
                "sensitivity_leave_one_seed_out": (_sensitivity(improvements) if not descriptive
                                                      else _sensitivity([])),
            }
        correction = plan["multiplicity_correction"] if plan else "holm"
        adjusted, used = adjust_pvalues(p_values, correction)
        for metric, value in zip(verified.metrics, adjusted):
            if metrics[metric]["p_value"] is not None:
                metrics[metric]["p_adjusted"] = value
        limitations = []
        if len(set(verified.seeds)) < 2:
            limitations.append("Fewer than two paired seeds prevent an uncertainty interval and a seed-level significance test.")
        if verified.condition_indexes:
            limitations.append("Pooled metrics are descriptive; consult the condition-level Supervisor summaries.")
        elif not pilot:
            limitations.append("Few seeds and a potentially shared holdout limit inference; seed-level intervals do not measure population generalization.")
        if plan is None and not pilot:
            limitations.append("The active experiment protocol has no registered statistical plan, so tests are diagnostic and exploratory.")
        return {
            "schema_version": 1, "run_id": verified.run_id, "research_id": verified.research_id,
            "hypothesis_id": verified.hypothesis_id, "experiment_id": verified.experiment_id,
            "experiment_kind": verified.experiment_kind, "primary_metric": verified.primary_metric,
            "seed_count": len(set(verified.seeds)), "sample_level_available": verified.sample_level_available,
            "features_available": any(cell.features is not None for cell in verified.candidate_samples),
            "analysis_plan": {
                **(plan or {}),
                "comparator": plan.get("comparator", "baseline") if plan else "baseline",
                "test": "descriptive_only" if descriptive else (plan["test"] if plan else "paired_t_test"),
                "analysis_unit": plan["analysis_unit"] if plan else "paired_seed",
                "alternative": alternative if plan else None,
                "fallback": None if plan or descriptive else "sign_test_when_t_test_is_unusable",
                "alpha": alpha if not descriptive else None,
                "confidence_level": confidence_level if plan else 0.95,
                "p_adjustment": used,
                "preregistered": plan is not None,
                "interpretation": "feasibility_signal_only" if pilot else
                                 "descriptive_by_condition" if verified.condition_indexes else
                                 "descriptive_only" if descriptive else
                                 "preregistered" if plan else "diagnostic_only",
            },
            "metrics": metrics, "limitations": limitations, "generated_at": now_iso(),
        }

    def _analyze_comparisons(self, verified: AnalysisInput, plan: dict) -> dict:
        """按登记的每个组间比较分析多组实验，并统一校正所有比较的 p 值。"""
        pilot = verified.experiment_kind == "PILOT"
        alpha = float(plan["alpha"])
        alternative = plan["alternative"]
        confidence_level = float(plan["confidence_level"])
        planned = {row["comparison_id"]: row for row in plan["comparisons"]}
        roles = {row["comparison_id"]: row.get("role") for row in verified.comparisons}
        primary_id = next((identifier for identifier, role in roles.items() if role == "primary"),
                          next(iter(planned), None))
        metrics: dict[str, Any] = {}
        p_values: list[float | None] = []
        pending: list[tuple[str, str, dict]] = []
        for name in verified.metrics:
            values = verified.paired_values[name]
            direction = 1.0 if verified.directions[name] == "maximize" else -1.0
            records = {}
            for comparison_id, row in planned.items():
                reference, target = row["reference_group"], row["target_group"]
                baseline, candidate = values[reference], values[target]
                differences = [right - left for left, right in zip(baseline, candidate)]
                improvements = [direction * value for value in differences]
                test_name = row["test"]
                comparison_alternative = row.get("alternative", alternative)
                descriptive = pilot or bool(verified.condition_indexes) or test_name == "descriptive_only"
                test = ({"test": "not_run_descriptive_only", "n": len(improvements),
                         "mean_diff": mean(improvements), "p_value": None, "ci95": None,
                         "effect_size": None, "usable": False,
                         "reason": "Descriptive analysis of the paired outcomes. No inferential test was run."}
                        if descriptive else _run_test(test_name, improvements, alpha,
                                                      comparison_alternative, confidence_level))
                p_value = test["p_value"] if test["usable"] else None
                p_values.append(p_value)
                record = {
                    "comparison_id": comparison_id, "role": roles.get(comparison_id),
                    "reference_group": reference, "target_group": target,
                    "reference": describe(baseline), "target": describe(candidate),
                    "paired_delta": describe(differences), "paired_improvement": describe(improvements),
                    "paired_by_seed": [
                        {"seed": seed, "reference_group": reference, "target_group": target,
                         "reference": left, "target": right, "improvement": gain,
                         **({"condition_index": verified.condition_indexes[index]}
                            if verified.condition_indexes else {})}
                        for index, (seed, left, right, gain) in enumerate(
                            zip(verified.seeds, baseline, candidate, improvements))],
                    "test": test, "p_value": p_value, "p_adjusted": None,
                    "confidence_interval": test.get("confidence_interval"),
                    "direction_consistency": sum(value > 0 for value in improvements) / len(improvements),
                    "ci95": test.get("ci95") if test["usable"] else None,
                    "effect_size": test.get("effect_size") if test["usable"] else None,
                    "sensitivity_leave_one_seed_out": (_sensitivity(improvements) if not descriptive
                                                        else _sensitivity([])),
                }
                records[comparison_id] = record
                pending.append((name, comparison_id, record))
            primary = records.get(primary_id) or next(iter(records.values()))
            metrics[name] = {
                **primary,
                "comparisons": records,
                "baseline": primary["reference"], "candidate": primary["target"],
            }
        correction = plan["multiplicity_correction"]
        adjusted, used = adjust_pvalues(p_values, correction)
        for (name, comparison_id, record), value in zip(pending, adjusted):
            if record["p_value"] is not None:
                record["p_adjusted"] = value
                if comparison_id == primary_id:
                    metrics[name]["p_adjusted"] = value
        limitations = []
        if len(set(verified.seeds)) < 2:
            limitations.append("Fewer than two paired seeds prevent an uncertainty interval and a seed-level significance test.")
        if verified.condition_indexes:
            limitations.append("Pooled metrics are descriptive; consult the condition-level Supervisor summaries.")
        elif not pilot:
            limitations.append("Few seeds and a potentially shared holdout limit inference; seed-level intervals do not measure population generalization.")
        return {
            "schema_version": 1, "run_id": verified.run_id, "research_id": verified.research_id,
            "hypothesis_id": verified.hypothesis_id, "experiment_id": verified.experiment_id,
            "experiment_kind": verified.experiment_kind, "primary_metric": verified.primary_metric,
            "seed_count": len(set(verified.seeds)), "sample_level_available": verified.sample_level_available,
            "features_available": any(cell.features is not None for cell in verified.candidate_samples),
            "analysis_plan": {
                **plan,
                "comparator": (planned[primary_id]["reference_group"]
                               if primary_id in planned else
                               next(iter(next(iter(verified.paired_values.values()), {})), "")),
                "primary_comparison_id": primary_id,
                "test": "descriptive_only" if pilot or verified.condition_indexes else None,
                "analysis_unit": "paired_seed",
                "alternative": alternative,
                "fallback": None,
                "alpha": None if pilot or verified.condition_indexes else alpha,
                "confidence_level": confidence_level,
                "p_adjustment": used,
                "preregistered": True,
                "interpretation": "feasibility_signal_only" if pilot else
                                 "descriptive_by_condition" if verified.condition_indexes else
                                 "preregistered_multi_group",
            },
            "metrics": metrics, "limitations": limitations, "generated_at": now_iso(),
        }


def _run_test(name: str, values: list[float], alpha: float, alternative: str,
              confidence_level: float) -> dict:
    """执行已编译允许的统计检验，空结果不产生显著性结论。"""
    moments = paired_t_test(values, alpha, alternative, confidence_level)
    if name == "paired_t_test":
        return moments
    if name == "sign_test":
        test = sign_test(values, alternative)
    else:
        test = signed_rank_test(values, alternative)
    return {**moments, **test, "mean_diff": mean(values),
            "reason": "" if test["usable"] else "All paired changes are zero."}


def _sensitivity(values: list[float]) -> dict:
    """逐次移除一个配对重复，核对平均改善的方向。"""
    if len(values) < 2:
        return {"available": False, "leave_one_seed_out_means": [], "direction_stable": None}
    means = [mean(values[:index] + values[index + 1:]) for index in range(len(values))]
    overall = mean(values)
    return {"available": True, "leave_one_seed_out_means": means,
            "direction_stable": all((value >= 0) == (overall >= 0) for value in means)}
