"""为已登记的配对 ML 执行器编译执行清单并检查数据流。"""
from __future__ import annotations

from typing import Any

from .claims import coverage_issues
from .experiment_procedure import procedure_findings
from .metric_registry import endpoint_problem


def default_statistical_plan(spec: dict) -> dict:
    """旧 Planner 省略计划时，提交可供独立审稿人修订的默认配对设计。"""
    return {"analysis_unit": "paired_seed", "test": "paired_t_test", "alternative": "two-sided",
            "alpha": 0.05, "confidence_level": 0.95, "effect_size": "cohen_dz",
            "multiplicity_correction": "holm" if spec.get("secondary_metrics") else "none"}


def validate_statistical_plan(plan: Any) -> list[tuple[str, str]]:
    """核验统计计划是否明确描述可由当前分析引擎执行的配对设计。"""
    if not isinstance(plan, dict):
        return [("statistical_plan", "确认实验须在结果产生前登记统计分析计划")]
    from jsonschema import Draft7Validator
    from ..contracts.loader import load_schema

    schema = load_schema("experiment")["properties"]["statistical_plan"]
    errors = Draft7Validator(schema).iter_errors(plan)
    return [(".".join(["statistical_plan", *map(str, error.path)]), error.message)
            for error in errors]


def compile_protocol(spec: dict, hypothesis: dict, metric_directions: dict,
                     claim_entry: dict | None = None) -> dict:
    """把假设、配对设计、数据依赖、方法步骤及统计计划编译成版本审核记录。"""
    endpoint = endpoint_problem(hypothesis, metric_directions)
    entry = claim_entry
    if entry is None and hypothesis.get("claims"):
        entry = {"hypothesis_id": hypothesis["hypothesis_id"],
                 "claim_aggregation": hypothesis.get("claim_aggregation") or {},
                 "claims": hypothesis["claims"]}
    design = []
    if "executor_id" in spec and "controls" in spec:
        for key in ("paired_seed", "same_data_split"):
            if spec["controls"].get(key) is not True:
                design.append((f"controls.{key}", "当前执行器按同一划分和种子配对比较"))
    plan = spec.get("statistical_plan")
    statistics = (validate_statistical_plan(plan)
                  if spec.get("experiment_kind") == "CONFIRMATION" or "statistical_plan" in spec else [])
    if isinstance(plan, dict) and plan.get("comparator") == "control" and not spec.get("control_ref"):
        statistics.append(("statistical_plan.comparator", "比较对象须在实验组中登记"))
    procedure = spec.get("experimental_procedure", {})
    generated_plan = spec.get("generated_plan", {})
    registered_inputs = {}
    if (spec.get("executor_id") == "python.generated.v1"
            and isinstance(generated_plan.get("audit_labeled_fraction"), (int, float))
            and 0 < generated_plan["audit_labeled_fraction"] < 1):
        # Worker exposes the training-fold partition only when a prior protocol step does not create it.
        produced = {name for arm in procedure.values() if isinstance(arm, dict)
                    for step in arm.get("steps", []) if isinstance(step, dict)
                    for name in [step.get("output"), *step.get("additional_outputs", [])] if name}
        external_unlabeled_pool = any(
            "unlabeled_pool" in step.get("input", [])
            for arm in procedure.values() if isinstance(arm, dict)
            for step in arm.get("steps", []) if isinstance(step, dict)
        ) and "unlabeled_pool" not in produced
        registered_inputs = {
            **({"unlabeled_pool": {"training"}} if external_unlabeled_pool else {}),
            **({"audit_subset": {"training"}} if "audit_subset" not in produced else {}),
            **({"audit_labels": {"reference"}} if "audit_labels" not in produced else {}),
            **({"labeled_subset": {"training"}} if "labeled_subset" not in produced else {}),
            **({"labeled_subset_labels": {"training"}} if "labeled_subset_labels" not in produced else {}),
        }
    if spec.get("executor_id") == "python.generated.v1":
        registered_inputs.update({f"assets/{item['name']}": {"asset"} for item in generated_plan.get("assets", [])})
    steps = {arm: body["steps"] for arm, body in procedure.items() if isinstance(body, dict)}
    mechanism = []
    if steps and isinstance(plan, dict):
        comparator = plan.get("comparator", "baseline")
        if "candidate" in steps and comparator in steps and steps["candidate"] == steps[comparator]:
            mechanism.append(("experimental_procedure.candidate.steps",
                              "候选与所选对照的执行步骤完全相同，请标明待检验的操作差异"))
    outputs = {arm: [step["output"] for step in sequence] for arm, sequence in steps.items()}
    diagnostics = {arm: [d for step in sequence for d in step.get("diagnostics", [])]
                   for arm, sequence in steps.items()}
    checks = []
    def record(name, problems, applicable, category="execution_finding"):
        """保留每条诊断的来源分类，需科学裁决的发现单独标记。"""
        items = [{"category": category, **item} if isinstance(item, dict)
                 else {"category": category, "field": item[0], "reason": item[1]} for item in problems]
        status = "PASS" if applicable else "NOT_APPLICABLE"
        if items:
            status = "FAIL" if any(item["category"] != "scientific_finding" for item in items) else "REVIEW"
        checks.append({"check": name, "status": status, "issues": items})
    record("primary_endpoint", [("primary_endpoint", endpoint)] if endpoint else [], hypothesis.get("primary_endpoint"))
    record("paired_design", design, spec.get("controls"))
    lineage = procedure_findings(procedure, registered_inputs=registered_inputs)
    record("data_lineage", lineage, steps)
    record("mechanism", mechanism, steps and plan, "scientific_finding")
    record("claim_coverage", coverage_issues(hypothesis, spec, entry) if entry else [], bool(entry))
    record("statistical_plan", statistics, plan)
    statuses = {check["status"] for check in checks}
    return {"schema_version": 2, "status": "FAILED" if "FAIL" in statuses else "REVIEW" if "REVIEW" in statuses else "PASSED",
            "checks": checks, "integrity_fields": sorted({item["field"] for item in lineage if item["category"] == "integrity"}),
            "step_outputs": outputs, "declared_diagnostics": diagnostics,
            "registered_inputs": {name: sorted(roles) for name, roles in registered_inputs.items()}}


def protocol_issues(compilation: dict) -> list[dict]:
    """展平诊断；历史编译记录按当时保留的完整性字段分类。"""
    findings = []
    for check in compilation["checks"]:
        for item in check["issues"]:
            if "category" not in item:
                category = "integrity" if item["field"] in compilation.get("integrity_fields", ()) else "execution_finding"
                item = {**item, "category": category}
            findings.append(item)
    return findings


def validate_ml_manifest(spec: dict, hypothesis: dict, previous: dict | None, entry: dict | None) -> int:
    """在 Manager 预留预算前验证登记 ML 后端的配对、方法、统计和资源契约。"""
    from .backends import GENERATED
    from .data_intervention import experiment_pairs
    from .experiment_procedure import experiment_arms, indicator_control_problem
    from .planner import PlannerError

    if not entry:
        raise PlannerError("当前假设没有可执行的登记资源", "executor_id")
    if spec["executor_id"] != hypothesis["candidate_experiment_id"]:
        raise PlannerError("实验方案更改了假设登记的执行器", "executor_id")
    for field in ("dataset_ref", "split_ref", "baseline_ref", "evaluator_ref"):
        if spec[field] != entry[field]:
            raise PlannerError(f"{field} 与登记资源不一致", field)
    if spec["method_ref"] not in entry["method_refs"]:
        raise PlannerError("method_ref 与登记资源不一致", "method_ref")
    if spec.get("task_type", entry["task_type"]) != entry["task_type"]:
        raise PlannerError("任务类型与登记资源不一致", "task_type")
    if spec["dataset_ref"] not in hypothesis.get("dataset_candidates", []):
        raise PlannerError("数据集未列入假设候选", "dataset_ref")
    if spec["baseline_ref"] not in hypothesis.get("baseline_candidates", []):
        raise PlannerError("基线未列入假设候选", "baseline_ref")
    control = spec.get("control_ref")
    control_steps = spec.get("experimental_procedure", {}).get("control")
    if (bool(control) != bool(control_steps) or control and (
            spec["executor_id"] != GENERATED or control not in hypothesis["baseline_candidates"]
            or control in {spec["baseline_ref"], spec["method_ref"]} or not isinstance(control_steps, dict))):
        raise PlannerError("额外对照须使用独立登记方法及结构化步骤", "control_ref")
    if control and (problem := indicator_control_problem(control, control_steps)):
        raise PlannerError(problem, "experimental_procedure.control")
    if spec["executor_id"] == GENERATED and spec.get("generated_plan") != hypothesis.get("generated_plan"):
        raise PlannerError("generated_plan 与已审核的评价方案不一致", "generated_plan")
    if (spec["executor_id"] == GENERATED and spec["experiment_kind"] == "PILOT"
            and not all(isinstance(spec.get("experimental_procedure", {}).get(arm), dict)
                        for arm in ("baseline", "candidate"))):
        raise PlannerError("通用 Python Pilot 的两臂均须提供结构化算法步骤", "experimental_procedure")
    if problem := endpoint_problem(hypothesis, entry["metric_directions"]):
        raise PlannerError(problem, "primary_endpoint")
    endpoint = hypothesis.get("primary_endpoint")
    if endpoint and (spec.get("primary_endpoint") != endpoint or spec["primary_metric"] != endpoint["metric"]
                     or spec["secondary_metrics"] != hypothesis.get("secondary_endpoints", spec["secondary_metrics"])):
        raise PlannerError("实验须沿用假设登记的主要终点与辅助终点", "primary_endpoint")
    metrics = [spec["primary_metric"], *spec["secondary_metrics"]]
    seeds = spec["seeds"]
    policy = spec["resource_budget"]
    confirmation = spec["experiment_kind"] == "CONFIRMATION"
    if policy["max_wall_seconds"] < entry["minimum_wall_seconds"]:
        raise PlannerError("实验时间低于执行器的最低运行要求", "resource_budget.max_wall_seconds")
    for metric in metrics:
        if spec.get("metric_directions", entry["metric_directions"]).get(metric) != entry["metric_directions"].get(metric):
            raise PlannerError(f"{metric} 的方向与登记定义不一致", f"metric_directions.{metric}")
        if metric not in entry["metrics"]:
            field = "primary_metric" if metric == spec["primary_metric"] else "secondary_metrics"
            raise PlannerError(f"{metric} 未由登记评价器支持", field)
        if metric not in hypothesis["metric_candidates"]:
            field = "primary_metric" if metric == spec["primary_metric"] else "secondary_metrics"
            raise PlannerError(f"{metric} 未列入假设评价候选", field)
    if spec["method_ref"] not in hypothesis.get("method_candidates", []):
        raise PlannerError("候选方法未列入假设", "method_ref")
    if len(set(metrics)) != len(metrics):
        raise PlannerError("主要指标和次要指标不能重复", "secondary_metrics")
    if len(set(seeds)) != len(seeds) or any(not 0 <= seed < 2**32 for seed in seeds):
        raise PlannerError("随机种子必须唯一且为无符号 32 位整数", "seeds")
    confirmation_plan = spec.get("confirmation_plan")
    if confirmation_plan:
        submission = (hypothesis.get("protocol_review") or {}).get("human_submission") or {}
        authorized = submission.get("confirmation_plan")
        definition = spec.get("generated_plan", {}).get("metrics", {}).get(spec["primary_metric"], {})
        if (not confirmation or confirmation_plan != authorized or spec.get("task_type") != "classification"
                or definition.get("recipe") != "class_recall"
                or definition.get("positive_label") != confirmation_plan["positive_label"]
                or spec.get("generated_plan", {}).get("data_interventions")
                or len(seeds) != confirmation_plan["paired_splits"]):
            raise PlannerError("确认计划须符合人工登记的配对次数、少数类编码与适用条件", "confirmation_plan")
    elif not (3 <= len(seeds) <= 5 if confirmation else len(seeds) == 1):
        raise PlannerError("Pilot 需要一个种子，默认确认需要三至五个种子", "seeds")
    if policy["max_evaluator_calls"] != len(metrics):
        raise PlannerError("评价器调用数必须等于指标数", "resource_budget.max_evaluator_calls")
    for key in ("same_data_split", "paired_seed"):
        if spec["controls"].get(key) is not True:
            raise PlannerError(f"配对实验必须启用 {key}", f"controls.{key}")
    if confirmation:
        pilot = previous["spec"]
        comparable = ("dataset_ref", "split_ref", "baseline_ref", "evaluator_ref",
                      "method_ref", "primary_metric", "secondary_metrics", "min_effect",
                      "promotion_conditions", "benchmark_context", "generated_plan", "pilot_sample_fraction",
                      "experimental_procedure", "pilot_feasibility", "control_ref")
        for field in comparable:
            if confirmation_plan and field == "promotion_conditions":
                continue
            if spec.get(field) != pilot.get(field):
                raise PlannerError("确认实验必须沿用 Pilot 的方法、数据与指标", field)
        if seeds[0] != pilot["seeds"][0]:
            raise PlannerError("确认实验首个种子必须沿用 Pilot", "seeds")
    return len(list(experiment_pairs(spec))) * len(experiment_arms(spec))
