"""在协议审核和冻结前，对通用实验设计执行确定性编译检查。"""
from __future__ import annotations

from typing import Any

from .claims import coverage_issues
from .experiment_procedure import procedure_problems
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
    def record(name, problems, applicable):
        """区分程序核验、失败和草案未提供该结构三种状态。"""
        pairs = [(item["field"], item["reason"]) if isinstance(item, dict) else item for item in problems]
        checks.append({"check": name, "status": "FAIL" if pairs else "PASS" if applicable else "NOT_APPLICABLE",
                       "issues": [{"field": field, "reason": detail} for field, detail in pairs]})
    record("primary_endpoint", [("primary_endpoint", endpoint)] if endpoint else [], hypothesis.get("primary_endpoint"))
    record("paired_design", design, spec.get("controls"))
    record("data_lineage", procedure_problems(procedure, registered_inputs=registered_inputs), steps)
    record("mechanism", mechanism, steps and plan)
    record("claim_coverage", coverage_issues(hypothesis, spec, entry) if entry else [], bool(entry))
    record("statistical_plan", statistics, plan)
    return {"schema_version": 1, "status": "FAILED" if any(c["issues"] for c in checks) else "PASSED",
            "checks": checks, "step_outputs": outputs, "declared_diagnostics": diagnostics,
            "registered_inputs": {name: sorted(roles) for name, roles in registered_inputs.items()}}


def protocol_issues(compilation: dict) -> list[dict]:
    """收集编译问题，交由协议审核按字段退修。"""
    return [item for check in compilation["checks"] for item in check["issues"]]
