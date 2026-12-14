"""Fine-grained exploration actions under ``REVISE_EXPERIMENT``.

The workflow decision answers *what stage the branch is in*.  This module
answers *what concrete operation should be run next*.  It only produces
structured candidates; Manager still performs the deterministic checks.
"""

from __future__ import annotations

import copy
import hashlib
import json
from typing import Any, Dict, Iterable, List, Mapping, Sequence

ACTION_TYPES = (
    "PROFILE",
    "ABLATION",
    "PARAMETER_SEARCH",
    "COMPONENT_REPLACEMENT",
    "ROLLBACK_RESCUE",
)
DIAGNOSIS_STATUSES = (
    "BOTTLENECK_IDENTIFIED",
    "BOTTLENECK_UNCLEAR",
    "REGRESSION",
    "NO_ACTION_NEEDED",
)
BOTTLENECK_TYPES = (
    "DATA",
    "MODEL",
    "OPTIMIZATION",
    "PARAMETER",
    "RESOURCE",
    "IMPLEMENTATION",
    "UNKNOWN",
)
RISK_LEVELS = ("LOW", "MEDIUM", "HIGH")
DEFAULT_WEIGHTS = {
    "improvement": 0.35,
    "information_gain": 0.35,
    "diversity": 0.10,
    "cost": 0.10,
    "regression_risk": 0.10,
}
DEFAULT_MAX_CANDIDATES = 4
EXECUTABLE_ACTIONS = set(ACTION_TYPES)
RISK_PENALTY = {"LOW": 0.0, "MEDIUM": 0.15, "HIGH": 0.30}


class ExplorationError(ValueError):
    """An exploration plan or action violates the deterministic contract."""


# ---------------------------------------------------------------------------
# diagnosis
# ---------------------------------------------------------------------------
def build_diagnosis(
    assessment: Mapping[str, Any],
    analysis_report: Mapping[str, Any] | None,
    context: Mapping[str, Any] | None = None,
) -> Dict[str, Any]:
    """Turn a verified RunAssessment + ErrorAnalysis into an exploration diagnosis."""
    context = dict(context or {})
    report = analysis_report or {}
    findings = [item for item in report.get("findings") or [] if isinstance(item, Mapping)]
    evidence_ids = list(context.get("evidence_ids") or [])
    for finding in findings:
        evidence_ids.extend(f"analysis:{finding.get('finding_id')}" for finding in [finding]
                            if finding.get("finding_id"))
    targets = [str(item) for item in context.get("candidate_targets") or []]
    status = "BOTTLENECK_IDENTIFIED"
    bottleneck = "UNKNOWN"
    if assessment.get("scientific_status") == "CONTRADICTED":
        bottleneck = "MODEL"
    if assessment.get("recommended_action") == "REVISE_EXPERIMENT":
        status = "BOTTLENECK_UNCLEAR" if not findings and not targets else "BOTTLENECK_IDENTIFIED"
    categories = {str(item.get("category")) for item in findings}
    if not findings and not targets:
        status = "BOTTLENECK_UNCLEAR"
        bottleneck = "UNKNOWN"
    elif "error_case" in categories:
        bottleneck = "MODEL"
    elif "analysis_factor" in categories:
        bottleneck = "PARAMETER"
    if context.get("regression"):
        status = "REGRESSION"
        bottleneck = "IMPLEMENTATION"
    summary = str(assessment.get("reasoning_summary") or "需要更细粒度的实验探索").strip()
    return {
        "status": status,
        "bottleneck_type": bottleneck,
        "summary": summary[:1200],
        "evidence_ids": list(dict.fromkeys(evidence_ids)),
        "candidate_targets": targets[:8],
        "uncertainty": context.get("uncertainty"),
        "limitations": [str(item) for item in assessment.get("limitations") or []][:8],
    }


def validate_diagnosis(diagnosis: Mapping[str, Any]) -> List[str]:
    """Return a list of contract errors; empty means valid."""
    errors: List[str] = []
    if not isinstance(diagnosis, Mapping):
        return ["diagnosis must be an object"]
    if diagnosis.get("status") not in DIAGNOSIS_STATUSES:
        errors.append("diagnosis.status is invalid")
    if diagnosis.get("bottleneck_type") not in BOTTLENECK_TYPES:
        errors.append("diagnosis.bottleneck_type is invalid")
    if not isinstance(diagnosis.get("summary"), str) or len(diagnosis["summary"].strip()) < 8:
        errors.append("diagnosis.summary is too short")
    if not isinstance(diagnosis.get("evidence_ids"), list):
        errors.append("diagnosis.evidence_ids must be a list")
    if not isinstance(diagnosis.get("candidate_targets"), list):
        errors.append("diagnosis.candidate_targets must be a list")
    return errors


# ---------------------------------------------------------------------------
# actions
# ---------------------------------------------------------------------------
def validate_action(action: Mapping[str, Any]) -> List[str]:
    """Validate one structured exploration action."""
    errors: List[str] = []
    if not isinstance(action, Mapping):
        return ["action must be an object"]
    action_type = action.get("action_type")
    if action_type not in ACTION_TYPES:
        return [f"unknown action_type: {action_type!r}"]
    if not isinstance(action.get("action_id"), str) or not action["action_id"].strip():
        errors.append("action_id is required")
    if not isinstance(action.get("target"), str) or len(action["target"].strip()) < 2:
        errors.append("target must name a concrete component, parameter or diagnosis object")
    if not isinstance(action.get("rationale"), str) or len(action["rationale"].strip()) < 8:
        errors.append("rationale is too short")
    if not isinstance(action.get("evidence_ids"), list):
        errors.append("evidence_ids must be a list")
    if not isinstance(action.get("preconditions"), list):
        errors.append("preconditions must be a list")
    parameters = action.get("parameters")
    if not isinstance(parameters, Mapping):
        errors.append("parameters must be an object")
    if action.get("risk_level") not in RISK_LEVELS:
        errors.append("risk_level is invalid")
    cost = action.get("estimated_cost")
    if not isinstance(cost, Mapping):
        errors.append("estimated_cost must be an object")
    else:
        for key in ("experiments", "wall_minutes", "api_usd"):
            value = cost.get(key, 0)
            if not isinstance(value, (int, float)) or value < 0:
                errors.append(f"estimated_cost.{key} must be non-negative")
    for key in ("predicted_improvement", "predicted_information_gain", "predicted_regression_risk"):
        value = action.get(key)
        if not isinstance(value, (int, float)) or not 1 <= value <= 5:
            errors.append(f"{key} must be between 1 and 5")
    if not isinstance(action.get("expected_observation"), str):
        errors.append("expected_observation must be a string")
    errors.extend(_validate_parameters(action_type, parameters))
    return errors


def _validate_parameters(action_type: str, parameters: Mapping[str, Any]) -> List[str]:
    """Per-operation parameter schemas."""
    errors: List[str] = []
    if action_type == "PROFILE":
        if not isinstance(parameters.get("metrics", []), list):
            errors.append("PROFILE.metrics must be a list")
    elif action_type == "ABLATION":
        if not isinstance(parameters.get("component"), str) or not parameters["component"].strip():
            errors.append("ABLATION.component is required")
        if parameters.get("disable_key") is not None and not isinstance(parameters["disable_key"], str):
            errors.append("ABLATION.disable_key must be a string")
    elif action_type == "PARAMETER_SEARCH":
        if not isinstance(parameters.get("parameter"), str) or not parameters["parameter"].strip():
            errors.append("PARAMETER_SEARCH.parameter is required")
        values = parameters.get("values")
        if not isinstance(values, list) or not values:
            errors.append("PARAMETER_SEARCH.values must be a non-empty list")
        if not isinstance(parameters.get("max_trials", 1), int) or parameters.get("max_trials", 1) < 1:
            errors.append("PARAMETER_SEARCH.max_trials must be a positive integer")
    elif action_type == "COMPONENT_REPLACEMENT":
        if not isinstance(parameters.get("replacement"), str) or not parameters["replacement"].strip():
            errors.append("COMPONENT_REPLACEMENT.replacement is required")
    elif action_type == "ROLLBACK_RESCUE":
        if not isinstance(parameters.get("field_path"), str) or not parameters["field_path"].strip():
            errors.append("ROLLBACK_RESCUE.field_path is required")
        if "before_value" not in parameters:
            errors.append("ROLLBACK_RESCUE.before_value is required")
    return errors


def score_action(
    action: Mapping[str, Any],
    *,
    weights: Mapping[str, float] | None = None,
    history: Iterable[Mapping[str, Any]] = (),
) -> float:
    """Explainable score for candidate ranking; predictions stay separate from measurements."""
    weights = {**DEFAULT_WEIGHTS, **dict(weights or {})}
    improvement = float(action.get("predicted_improvement", 1)) / 5.0
    information = float(action.get("predicted_information_gain", 1)) / 5.0
    risk = RISK_PENALTY.get(str(action.get("risk_level")), 0.5)
    cost = action.get("estimated_cost") or {}
    cost_penalty = (
        float(cost.get("experiments", 0)) * 0.04
        + float(cost.get("wall_minutes", 0)) / 60.0 * 0.04
        + float(cost.get("api_usd", 0)) * 0.10
    )
    seen = {
        (str(item.get("action_type")), str(item.get("target")))
        for item in history
        if isinstance(item, Mapping)
    }
    diversity = 0.0 if (str(action.get("action_type")), str(action.get("target"))) in seen else 1.0
    return (
        weights["improvement"] * improvement
        + weights["information_gain"] * information
        + weights["diversity"] * diversity
        - weights["cost"] * cost_penalty
        - weights["regression_risk"] * risk
    )


def build_candidates(
    diagnosis: Mapping[str, Any],
    context: Mapping[str, Any] | None = None,
) -> List[Dict[str, Any]]:
    """Deterministic candidate generation from a diagnosis.

    The LLM may propose candidates elsewhere, but this path is always available
    and is what tests exercise.
    """
    context = dict(context or {})
    spec = context.get("spec") or {}
    targets = list(diagnosis.get("candidate_targets") or [])
    default_target = targets[0] if targets else str(spec.get("primary_metric") or "primary_metric")
    bottleneck = diagnosis.get("bottleneck_type")
    status = diagnosis.get("status")
    candidates: List[Dict[str, Any]] = []

    def add(candidate: Dict[str, Any]) -> None:
        candidate.setdefault("action_id", f"ACT-{len(candidates) + 1:03d}")
        candidate.setdefault("evidence_ids", list(diagnosis.get("evidence_ids") or []))
        candidate.setdefault("preconditions", [])
        candidate.setdefault("expected_observation", "更新后的核验指标与诊断")
        candidate.setdefault("estimated_cost", {"experiments": 1, "wall_minutes": 2, "api_usd": 0.0})
        candidate.setdefault("risk_level", "LOW")
        candidate.setdefault("predicted_improvement", 3)
        candidate.setdefault("predicted_information_gain", 3)
        candidate.setdefault("predicted_regression_risk", 2)
        candidate.setdefault("fallback_action_id", None)
        change = to_protocol_change(candidate, spec)
        candidate["executable"] = change is not None
        candidate["protocol_change_request"] = change
        candidates.append(candidate)

    if status in {"BOTTLENECK_UNCLEAR", "NO_ACTION_NEEDED"} or bottleneck == "UNKNOWN":
        add({
            "action_type": "PROFILE",
            "target": default_target,
            "rationale": "诊断不足以定位瓶颈，先采集阶段耗时、资源与错误分布。",
            "parameters": {"metrics": ["wall_seconds", "memory_mb", "error_rate"], "scope": "current_spec"},
            "predicted_improvement": 2,
            "predicted_information_gain": 5,
            "risk_level": "LOW",
        })
    if bottleneck in {"PARAMETER", "OPTIMIZATION"} or context.get("parameter_values"):
        values = context.get("parameter_values") or {}
        parameter = context.get("parameter")
        if not parameter:
            parameter = next(
                (key for key in values if str(key).startswith(f"{default_target}.")),
                next(iter(values), None),
            )
        if parameter:
            options = list(values.get(parameter) or values.get("default") or [])[:8]
            add({
                "action_type": "PARAMETER_SEARCH",
                "target": default_target,
                "rationale": f"在声明的参数空间内探索 {parameter}，避免无上限网格搜索。",
                "parameters": {
                    "parameter": parameter,
                    "values": options,
                    "max_trials": max(1, len(options)),
                },
                "predicted_improvement": 3,
                "predicted_information_gain": 3,
                "risk_level": "LOW",
            })
    if bottleneck in {"MODEL", "DATA"}:
        add({
            "action_type": "ABLATION",
            "target": default_target,
            "rationale": "关闭或移除一个明确组件，检查它是否对当前指标有贡献。",
            "parameters": {"component": default_target, "disable_key": context.get("disable_key")},
            "predicted_improvement": 2,
            "predicted_information_gain": 4,
            "risk_level": "MEDIUM",
        })
        replacement = context.get("replacement")
        if replacement:
            add({
                "action_type": "COMPONENT_REPLACEMENT",
                "target": context.get("replacement_target") or "method_ref",
                "rationale": f"用 {replacement} 替换当前单一组件，保持其他条件不变。",
                "parameters": {"replacement": replacement},
                "predicted_improvement": 3,
                "predicted_information_gain": 3,
                "risk_level": "MEDIUM",
            })
    if status == "REGRESSION" or context.get("rollback"):
        change = context.get("rollback") or {}
        add({
            "action_type": "ROLLBACK_RESCUE",
            "target": str(change.get("field_path") or default_target),
            "rationale": "最近修改造成明确退化，先恢复到已知可运行状态再做局部修复。",
            "parameters": {
                "field_path": change.get("field_path") or "",
                "before_value": change.get("before_value"),
                "repair": change.get("repair"),
            },
            "predicted_improvement": 3,
            "predicted_information_gain": 2,
            "risk_level": "LOW",
        })
    return candidates[: int(context.get("max_candidates", DEFAULT_MAX_CANDIDATES))]


def select_action(
    candidates: Sequence[Mapping[str, Any]],
    *,
    history: Iterable[Mapping[str, Any]] = (),
    budget: Mapping[str, Any] | None = None,
    weights: Mapping[str, float] | None = None,
    config: Mapping[str, Any] | None = None,
) -> Dict[str, Any] | None:
    """Filter invalid / over-budget / duplicate candidates, then rank the rest."""
    config = dict(config or {})
    budget = dict(budget or {})
    history_list = [dict(item) for item in history]
    remaining_experiments = budget.get("remaining_experiment_cells")
    remaining_seconds = budget.get("remaining_wall_seconds")
    remaining_api = budget.get("remaining_api_usd")
    allowed = set(config.get("allowed_actions") or ACTION_TYPES)
    seen = {
        (str(item.get("action_type")), str(item.get("target")))
        for item in history_list
        if isinstance(item, Mapping)
    }
    valid: List[Dict[str, Any]] = []
    for candidate in candidates:
        candidate = dict(candidate)
        action_type = str(candidate.get("action_type"))
        target = str(candidate.get("target"))
        if action_type not in allowed or validate_action(candidate):
            candidate["rejection_reason"] = "invalid_action"
            continue
        if candidate.get("executable") is False:
            candidate["rejection_reason"] = "not_executable"
            continue
        if action_type == "COMPONENT_REPLACEMENT" and not config.get("allow_component_replacement", True):
            candidate["rejection_reason"] = "component_replacement_disabled"
            continue
        if action_type == "ROLLBACK_RESCUE" and not config.get("allow_rollback_rescue", True):
            candidate["rejection_reason"] = "rollback_disabled"
            continue
        cost = candidate.get("estimated_cost") or {}
        if remaining_experiments is not None and cost.get("experiments", 0) > remaining_experiments:
            candidate["rejection_reason"] = "experiment_budget_exceeded"
            continue
        if remaining_seconds is not None and cost.get("wall_minutes", 0) * 60 > remaining_seconds:
            candidate["rejection_reason"] = "wall_budget_exceeded"
            continue
        if remaining_api is not None and cost.get("api_usd", 0) > remaining_api:
            candidate["rejection_reason"] = "api_budget_exceeded"
            continue
        if (action_type, target) in seen and not config.get("allow_repeat_with_new_reason"):
            candidate["rejection_reason"] = "duplicate_without_new_reason"
            continue
        candidate["score"] = round(score_action(candidate, weights=weights, history=history_list), 4)
        valid.append(candidate)
    if not valid:
        return None
    valid.sort(key=lambda item: (
        -item["score"],
        RISK_LEVELS.index(str(item.get("risk_level"))),
        float((item.get("estimated_cost") or {}).get("experiments", 0)),
        str(item.get("action_id")),
    ))
    return valid[0]


# ---------------------------------------------------------------------------
# planning
# ---------------------------------------------------------------------------
def build_plan(
    action: Mapping[str, Any],
    *,
    diagnosis: Mapping[str, Any],
    context: Mapping[str, Any],
    candidates: Sequence[Mapping[str, Any]] = (),
) -> Dict[str, Any]:
    """Wrap the selected action into an auditable single-step plan."""
    spec = context.get("spec") or {}
    parent_run_id = str(context.get("parent_run_id") or "run")
    decision_id = str(context.get("decision_id") or "decision")
    baseline = str(
        context.get("baseline_artifact_id")
        or spec.get("baseline_ref")
        or "baseline"
    )
    evaluation = str(
        context.get("evaluation_protocol_id")
        or (spec.get("protocol_binding") or {}).get("version")
        or spec.get("evaluator_ref")
        or "evaluation"
    )
    cost = action.get("estimated_cost") or {}
    action_payload = {
        key: value for key, value in action.items()
        if key not in {"score", "rejection_reason", "new_reason"}
    }
    plan = {
        "schema_version": 1,
        "plan_id": f"PLAN-{parent_run_id}-{action.get('action_id')}",
        "parent_run_id": parent_run_id,
        "created_from_decision_id": decision_id,
        "baseline_artifact_id": baseline,
        "evaluation_protocol_id": evaluation,
        "budget": {
            "max_experiments": int(cost.get("experiments", 1)),
            "max_wall_seconds": int(float(cost.get("wall_minutes", 0)) * 60),
            "max_api_usd": float(cost.get("api_usd", 0.0)),
        },
        "success_criteria": {
            "metric": str(context.get("primary_metric") or spec.get("primary_metric") or "primary_metric"),
            "direction": str(context.get("direction") or "maximize"),
            "min_delta": float(context.get("min_effect") or spec.get("min_effect") or 0.0),
        },
        "stop_conditions": list(context.get("stop_conditions") or [
            "budget exhausted", "verification failed", "target component unavailable",
        ]),
        "diagnosis": dict(diagnosis),
        "action": action_payload,
        "candidates": [dict(item) for item in candidates],
    }
    change = to_protocol_change(action_payload, spec)
    plan["action"]["protocol_change_request"] = change
    plan["action"]["executable"] = change is not None
    return plan


def validate_plan(plan: Mapping[str, Any] | None) -> List[str]:
    """Validate the full plan, not just the action."""
    if not isinstance(plan, Mapping):
        return ["exploration plan must be an object"]
    errors: List[str] = []
    for key in ("plan_id", "parent_run_id", "created_from_decision_id",
                "baseline_artifact_id", "evaluation_protocol_id"):
        if not isinstance(plan.get(key), str) or not plan[key].strip():
            errors.append(f"plan.{key} is required")
    if not isinstance(plan.get("budget"), Mapping):
        errors.append("plan.budget is required")
    else:
        if int(plan["budget"].get("max_experiments", 0)) < 1:
            errors.append("plan.budget.max_experiments must be >= 1")
    criteria = plan.get("success_criteria")
    if not isinstance(criteria, Mapping) or not criteria.get("metric"):
        errors.append("plan.success_criteria.metric is required")
    if not isinstance(plan.get("stop_conditions"), list) or not plan["stop_conditions"]:
        errors.append("plan.stop_conditions is required")
    errors.extend(validate_diagnosis(plan.get("diagnosis") or {}))
    action = plan.get("action")
    errors.extend(validate_action(action or {}))
    if isinstance(action, Mapping) and action.get("executable") is False:
        errors.append("selected exploration action is not executable")
    return errors


def to_protocol_change(
    action: Mapping[str, Any],
    spec: Mapping[str, Any],
) -> Dict[str, Any] | None:
    """Map an action to the existing protocol-change contract when possible."""
    action_type = str(action.get("action_type"))
    parameters = dict(action.get("parameters") or {})
    reason = str(action.get("rationale") or "exploration action")
    if action_type == "PARAMETER_SEARCH":
        procedure = copy.deepcopy(spec.get("experimental_procedure"))
        if not isinstance(procedure, dict):
            return None
        parameter = str(parameters.get("parameter") or "")
        values = list(parameters.get("values") or [])
        if "." not in parameter or not values:
            return None
        step_name, param_name = parameter.rsplit(".", 1)
        step = _find_step(procedure, step_name)
        if step is None:
            return None
        step.setdefault("parameters", {})[param_name] = values[0]
        return {"field_path": "experimental_procedure", "reason": reason, "proposed_value": procedure}
    if action_type == "COMPONENT_REPLACEMENT":
        replacement = str(parameters.get("replacement") or "")
        if not replacement:
            return None
        target = str(action.get("target") or "method_ref")
        if target in {"method_ref", "baseline_ref", "evaluator_ref"}:
            return {"field_path": target, "reason": reason, "proposed_value": replacement}
        procedure = copy.deepcopy(spec.get("experimental_procedure"))
        if not isinstance(procedure, dict):
            return None
        step = _find_step(procedure, target)
        if step is None:
            return None
        step["method"] = replacement
        return {"field_path": "experimental_procedure", "reason": reason, "proposed_value": procedure}
    if action_type == "ABLATION":
        procedure = copy.deepcopy(spec.get("experimental_procedure"))
        if not isinstance(procedure, dict):
            return None
        step = _find_step(procedure, str(action.get("target") or ""))
        key = parameters.get("disable_key")
        if step is None or not key:
            return None
        step.setdefault("parameters", {})[str(key)] = False
        return {"field_path": "experimental_procedure", "reason": reason, "proposed_value": procedure}
    if action_type == "ROLLBACK_RESCUE":
        field_path = str(parameters.get("field_path") or "")
        if not field_path or "before_value" not in parameters:
            return None
        return {"field_path": field_path, "reason": reason, "proposed_value": parameters["before_value"]}
    if action_type == "PROFILE":
        procedure = copy.deepcopy(spec.get("experimental_procedure"))
        if not isinstance(procedure, dict):
            return None
        step = _find_step(procedure, str(action.get("target") or ""))
        if step is None or "diagnostics" not in step:
            return None
        metrics = [str(item) for item in parameters.get("metrics") or []]
        if not metrics:
            return None
        step["diagnostics"] = list(dict.fromkeys([*step.get("diagnostics", []), *metrics]))
        return {"field_path": "experimental_procedure", "reason": reason, "proposed_value": procedure}
    return None


def _find_step(procedure: Mapping[str, Any], step_name: str) -> Dict[str, Any] | None:
    """Find a step by output name or index across baseline/candidate/control."""
    for arm in ("candidate", "baseline", "control"):
        value = procedure.get(arm)
        steps = value.get("steps") if isinstance(value, Mapping) else None
        if not isinstance(steps, list):
            continue
        for index, step in enumerate(steps):
            if not isinstance(step, dict):
                continue
            if str(step.get("output")) == step_name or str(index) == step_name:
                return step
    return None


# ---------------------------------------------------------------------------
# outcome + history
# ---------------------------------------------------------------------------
def build_outcome(
    plan: Mapping[str, Any],
    *,
    run_id: str,
    result: Mapping[str, Any],
    assessment: Mapping[str, Any],
    execution_status: str = "COMPLETED",
) -> Dict[str, Any]:
    """Record a verified exploration result for the next decision round."""
    metrics = assessment.get("metrics") or {}
    deltas = {
        str(key): float(value)
        for key, value in metrics.items()
        if str(key).startswith("delta_") and isinstance(value, (int, float))
    }
    return {
        "schema_version": 1,
        "plan_id": plan["plan_id"],
        "run_id": run_id,
        "execution_status": execution_status,
        "verification_status": str(result.get("verification_status") or assessment.get("verification_status") or "UNVERIFIED"),
        "metric_deltas": deltas,
        "cost_actual": {"experiments": 1},
        "code_or_config_diff": (plan.get("action") or {}).get("protocol_change_request", {}).get("field_path")
        if isinstance((plan.get("action") or {}).get("protocol_change_request"), Mapping) else None,
        "observations": [str(item) for item in assessment.get("limitations") or []],
        "diagnosis_update": {
            "scientific_status": assessment.get("scientific_status"),
            "recommended_action": assessment.get("recommended_action"),
        },
        "conclusion": f"{assessment.get('scientific_status')} / {assessment.get('recommended_action')}",
    }


def recent_actions(nodes: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """Flatten prior plans into a compact history for duplicate detection."""
    history: List[Dict[str, Any]] = []
    for node in nodes:
        plan = node.get("exploration_plan")
        if not isinstance(plan, Mapping):
            continue
        action = plan.get("action") or {}
        outcome = node.get("exploration_outcome") or {}
        history.append({
            "plan_id": plan.get("plan_id"),
            "action_type": action.get("action_type"),
            "target": action.get("target"),
            "parameters": action.get("parameters"),
            "run_id": outcome.get("run_id") or node.get("run_id"),
            "metric_deltas": outcome.get("metric_deltas") or {},
            "conclusion": outcome.get("conclusion"),
        })
    return history


def plan_digest(plan: Mapping[str, Any]) -> str:
    """Stable fingerprint for audit logs."""
    payload = json.dumps(plan, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
