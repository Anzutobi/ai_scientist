"""把 Planner 的科学建议翻译成合法 Research Tree 状态迁移。"""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Mapping, Protocol


class TransitionError(ValueError):
    """Planner 建议与核验状态或当前实验阶段不匹配。"""


@dataclass(frozen=True)
class Transition:
    """供 Manager 原子写入树节点的建议状态。"""

    action: str
    hypothesis_status: str
    tree_status: str | None = None
    termination_reason: str | None = None


class DecisionPolicy(Protocol):
    """可替换的研究状态策略接口，不承担实验指标计算。"""

    def decide(self, spec: Mapping, assessment: Mapping) -> Transition:
        """校验已核验 run 的评估建议，返回候选状态转换。"""
        ...


class PlannerRecommendationPolicy:
    """应用有核验依据的科学建议，检查阶段和状态转换。"""

    def decide(self, spec: Mapping, assessment: Mapping) -> Transition:
        """把假设状态判断委托给 Planner，只检查推荐是否适用于当前状态。"""
        if assessment.get("verification_status") != "VERIFIED":
            raise TransitionError("unverified experiment cannot change a hypothesis status")
        action = assessment.get("recommended_action")
        scientific = assessment.get("scientific_status")
        stage = spec.get("experiment_kind")
        if action == "RUN_CONFIRMATION":
            if (stage != "PILOT" or scientific not in {"PRELIMINARY_SUPPORT", "INCONCLUSIVE"}
                    or not assessment.get("pilot_evidence_ids")):
                raise TransitionError("confirmation requires a feasible, verified Pilot with cited observations")
            return Transition(action, "PROMISING")
        if action == "PROMOTE_TO_FEASIBILITY":
            if scientific != "PRELIMINARY_SUPPORT" or not assessment.get("supporting_evidence_ids"):
                raise TransitionError("promotion requires Planner-supported evidence")
            if stage == "CONFIRMATION":
                return Transition(
                    action, "CONFIRMED_WITHIN_SCOPE", "FEASIBILITY_COMPLETE",
                    "Planner 综合已核验的确认实验，建议在当前适用范围内结束研究。",
                )
            if stage == "PILOT":
                return Transition(action, "PROMISING")
        if (action in {"REVISE_EXPERIMENT", "REPAIR_AND_RETRY"} and stage == "PILOT"
                and scientific == "CONTRADICTED" and assessment.get("contradicting_evidence_ids")):
            return Transition("SWITCH_HYPOTHESIS", "CONTRADICTED")
        if action in {"REVISE_EXPERIMENT", "REPAIR_AND_RETRY"} and stage == "PILOT":
            return Transition(action, "ACTIVE")
        if action in {"SWITCH_HYPOTHESIS", "TERMINATE_INCONCLUSIVE"}:
            contradicted = (scientific == "CONTRADICTED"
                            and assessment.get("contradicting_evidence_ids"))
            status = "CONTRADICTED" if contradicted else "INCONCLUSIVE"
            if action == "TERMINATE_INCONCLUSIVE":
                # 兼容既有 RunAssessment 名称，但只结束当前假设，允许 Manager 继续候选队列。
                return Transition("TERMINATE_BRANCH", status)
            return Transition(action, status)
        raise TransitionError(f"action {action!r} is not valid in {stage!r}")


def optimization_candidates(tree: dict, *, require_promising: bool = True) -> list[dict]:
    """按开发集主指标排序同一可比范围内的核验 Pilot。"""
    eligible = {item["hypothesis_id"] for item in tree.get("hypotheses", [])
                if not require_promising or item["status"] == "PROMISING"}
    latest = {}
    for node in tree.get("nodes", []):
        spec = node.get("spec", {})
        identifier = node.get("hypothesis_id")
        if (identifier in eligible and spec.get("experiment_kind") == "PILOT"
                and node["status"] == "VERIFIED" and node.get("assessment")):
            latest[identifier] = node
    candidates = []
    for node in latest.values():
        spec, result = node["spec"], node["result"]
        metric = spec["primary_metric"]
        score = result["metrics"].get(f"candidate_{metric}")
        if type(score) not in (int, float) or not math.isfinite(score):
            continue
        direction = spec.get("metric_directions", {}).get(metric)
        comparison = result.get("pilot_comparison_sha256")
        if direction not in {"maximize", "minimize"} or not comparison:
            comparison = node["run_id"]
        candidates.append((comparison, score if direction == "minimize" else -score, node))
    if not candidates:
        return []
    scope = candidates[0][0]
    return [node for _, _, node in sorted(
        (row for row in candidates if row[0] == scope), key=lambda row: (row[1], row[2]["run_id"]),
    )]


def optimization_confirmation(tree: dict) -> dict | None:
    """从事件恢复已经冻结的确认对象，后续执行和报告共用这一决定。"""
    return next((event for event in reversed(tree.get("events", []))
                 if event["event"] == "OPTIMIZATION_CONFIRMATION_SELECTED"), None)
