"""把 Planner 的科学建议翻译成合法 Research Tree 状态迁移。"""
from __future__ import annotations

from dataclasses import dataclass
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
