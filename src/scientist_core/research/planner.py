"""Research Planner 的多个科学工作模式，共用一个模型配置。"""

from __future__ import annotations

import json
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional

from ..capabilities import llm
from ..contracts.loader import validate_artifact
from .budget import BudgetError
from .models import ResearchBrief

ChatJson = Callable[[List[Dict[str, str]]], Dict[str, Any]]

LITERATURE_SYSTEM = """你是 Research Planner 的文献综合模式。只根据提供的文献证据回答。
区分论文作者报告、带原文位置的全文证据、摘要线索和未知信息。不要补造文献或结果。
只返回 JSON 对象，字段为 summary、research_gaps、existing_methods、existing_baselines、datasets、metrics、conflicts、unknowns、evidence_refs。
所有 evidence_refs 必须是输入中出现的 evidence_id 或 paper_id。
"""

HYPOTHESIS_SYSTEM = """你是 Research Planner 的假设生成模式。提出 2 到 5 个可证伪且有文献依据的候选假设。
每个假设必须给出机制、明确预测、证伪条件、混杂因素、候选数据集/基线/指标、预估成本与可行性/价值说明。
每项必须含 hypothesis_id (H1 等)、claim、mechanism、novelty_gap、related_evidence_ids、predictions、
falsification_criteria、confounders、dataset_candidates、baseline_candidates、method_candidates、metric_candidates、
expected_cost (wall_minutes、api_cost_usd)、feasibility、performance_value、discovery_value (各含 0–1 的 score 和 reason)。
candidate_experiment_id 只能使用输入中的实验目录 ID 或 unsupported。related_evidence_ids 只能引用输入证据 ID。
如果已有证据不足，明确把缺项写入 novelty_gap 和 confounders，不要把未知内容写成事实。
只返回 JSON 对象，格式为 {"hypotheses": [...]}。
"""

RECOMMEND_SYSTEM = """你是 Research Planner 的假设评议模式。比较候选的创新证据、科学价值、可行性、成本和失败后的信息价值。
只给出科学维度推荐，不修改假设状态、不越过用户预算。推荐候选必须来自输入列表。
只返回 JSON 对象，字段为 recommended_hypothesis_id、reason、risks、evidence_refs。
"""

PILOT_SYSTEM = """你是 Research Planner 的实验设计模式。按输入指定类型设计 Pilot 或确认实验。
必须从输入的实验目录选择 executor_id、dataset_ref、baseline、候选方法、evaluator 和指标。
对照组与干预组必须使用同一数据划分、评价器和配对随机种子。Pilot 只提供可行性信号，不能宣称最终证实。
返回 executor_id、dataset_ref、split_ref、baseline_ref、method_ref、evaluator_ref、
primary_metric、secondary_metrics、benchmark_context、seeds、
resource_budget (max_wall_seconds、max_evaluator_calls，每个 cell 的评价次数等于指标数)、
controls (same_data_split、paired_seed 为 true)、promotion_conditions、stop_conditions。
Pilot 恰用一个种子；确认只需返回 seeds 和 resource_budget，使用 3–5 个不同种子，首个与 Pilot 相同。
benchmark_context 应说明基准是否与本实验的数据划分、指标及基线可比。缺少可比数值时，写明局限。可选的 min_effect 用实验指标的原生单位表示最小有意义改善。
"""

ASSESSMENT_SYSTEM = """你是 Research Planner 的实验评价模式。只能基于已通过 Supervisor 核验的 EvaluationRecord 和实验协议作判断。
Pilot 结果只允许标为 PRELIMINARY_SUPPORT、CONTRADICTED 或 INCONCLUSIVE，不写成最终科学结论。
推荐动作只能是 PROMOTE_TO_FEASIBILITY、REVISE_EXPERIMENT、SWITCH_HYPOTHESIS、TERMINATE_INCONCLUSIVE 或 REPAIR_AND_RETRY。修订与重试建议只用于 Pilot。
只返回 scientific_status、recommended_action、supporting_evidence_ids、contradicting_evidence_ids、
limitations 和 reasoning_summary。证据 ID 只能引用核验记录中的 ID，建议晋升时至少引用一条。
使用预登记的评价标准，解释相对基线的差值、方向、一致性和领域实际意义。仅在 benchmark 可比时参考其分数。
improvement 指按登记方向换算的改善量，正值表示改善。用每组种子的配对成绩核查改善是否一致。
单次 Pilot 信号可以支持确认实验，不能充当确认结果。
"""


class PlannerError(RuntimeError):
    """Planner 缺少 API 配置或模型输出未通过契约校验。"""


class ResearchPlanner:
    """按不同模式执行科学推理；每个模式共享 llm.py 的 endpoint、model 和 API key。"""

    def __init__(self, chat_json: Optional[ChatJson] = None) -> None:
        """创建 Planner；测试可注入确定性 JSON 生成器。"""
        self._chat_json = chat_json or (lambda messages: llm.chat_json(messages, enable_thinking=False))
        self.calls = 0

    def synthesize_literature(
        self, brief: ResearchBrief, evidence: Iterable[Mapping[str, Any]], paper_evidence: Iterable[Mapping[str, Any]]
    ) -> Dict[str, Any]:
        """综合已有方法、证据缺口和不确定项，供假设生成模式使用。"""
        rows = list(evidence)
        enriched = list(paper_evidence)
        ids = {
            str(row.get("evidence_id")) for row in rows if row.get("evidence_id")
        } | {
            str(row.get("paper_id")) for row in enriched if row.get("paper_id")
        }
        payload = self._ask(LITERATURE_SYSTEM, {
            "research_question": brief.research_question,
            "domain": brief.domain,
            "background": brief.background,
            "evidence": _compact(rows[:30], 900),
            "paper_enrichment": _compact(enriched[:12], 1200),
        })
        result = {key: _string_list(payload.get(key)) for key in (
            "research_gaps", "existing_methods", "existing_baselines", "datasets",
            "metrics", "conflicts", "unknowns", "evidence_refs",
        )}
        summary = payload.get("summary")
        if not isinstance(summary, str) or not summary.strip():
            raise PlannerError("literature synthesis has no summary")
        result["summary"] = summary.strip()
        if not set(result["evidence_refs"]) <= ids:
            raise PlannerError("literature synthesis cited an unknown evidence ID")
        return result

    def generate_hypotheses(
        self,
        brief: ResearchBrief,
        synthesis: Mapping[str, Any],
        evidence: Iterable[Mapping[str, Any]],
        experiment_catalog: Iterable[Mapping[str, Any]],
    ) -> List[Dict[str, Any]]:
        """生成并逐条校验有预测、反证条件和来源的候选假设。"""
        evidence_rows = list(evidence)
        valid_ids = {row.get("evidence_id") or row.get("paper_id") for row in evidence_rows}
        payload = self._ask(HYPOTHESIS_SYSTEM, {
            "research_question": brief.research_question,
            "background": brief.background,
            "budget": dict(brief.budget),
            "hard_constraints": dict(brief.hard_constraints),
            "literature_synthesis": dict(synthesis),
            "abstract_evidence": _compact([row for row in evidence_rows if row.get("evidence_id")][:30], 700),
            "paper_enrichment": _compact([row for row in evidence_rows if row.get("paper_id")][:12], 700),
            "experiment_catalog": list(experiment_catalog),
        })
        hypotheses = payload.get("hypotheses")
        if not isinstance(hypotheses, list) or not 2 <= len(hypotheses) <= 5:
            raise PlannerError("需要 2–5 个候选假设")
        for hypothesis in hypotheses:
            validate_artifact("hypothesis", hypothesis, source="Planner hypothesis")
            if not set(hypothesis["related_evidence_ids"]) <= valid_ids:
                raise PlannerError("hypothesis cited an unknown evidence ID")
        return hypotheses

    def recommend_hypothesis(
        self, hypotheses: List[Mapping[str, Any]], synthesis: Mapping[str, Any], budget: Mapping[str, Any]
    ) -> Dict[str, Any]:
        """提出带证据和风险说明的科学推荐，假设状态仍由 Manager 决定。"""
        payload = self._ask(RECOMMEND_SYSTEM, {
            "hypotheses": list(hypotheses),
            "research_gaps": list(synthesis.get("research_gaps", [])),
            "budget": dict(budget),
        })
        recommended_id = payload.get("recommended_hypothesis_id")
        valid_ids = {str(item.get("hypothesis_id")) for item in hypotheses}
        if not isinstance(recommended_id, str) or recommended_id not in valid_ids:
            raise PlannerError("recommendation selected a hypothesis outside the candidate pool")
        if not str(payload.get("reason", "")).strip():
            raise PlannerError("hypothesis recommendation must include a reason")
        return {
            "recommended_hypothesis_id": recommended_id,
            "reason": str(payload["reason"]).strip(),
            "risks": _string_list(payload.get("risks")),
            "evidence_refs": _string_list(payload.get("evidence_refs")),
        }

    def design_pilot(
        self,
        brief: ResearchBrief,
        hypothesis: Mapping[str, Any],
        research_id: str,
        catalog: Iterable[Mapping[str, Any]],
        experiment_id: str,
        kind: str,
        previous: Mapping[str, Any] | None = None,
        *,
        previous_assessment: Mapping[str, Any] | None = None,
        benchmark_evidence: Iterable[Mapping[str, Any]] = (),
    ) -> Dict[str, Any]:
        """为活跃假设设计 Pilot，并将结果校验为 ExperimentSpec。"""
        entries = list(catalog)
        payload = self._ask(PILOT_SYSTEM, {
            "research_id": research_id,
            "research_question": brief.research_question,
            "background": brief.background,
            "hypothesis": dict(hypothesis),
            "resource_budget": dict(brief.budget),
            "hard_constraints": dict(brief.hard_constraints),
            "experiment_catalog": entries,
            "experiment_kind": kind,
            "previous_experiment": previous,
            "previous_assessment": previous_assessment,
            "benchmark_evidence": _compact(benchmark_evidence, 500),
        })
        if kind == "CONFIRMATION" and previous is not None:
            payload = {**previous, **{key: payload.get(key) for key in ("seeds", "resource_budget")}}
        entry = next((item for item in entries if item["executor_id"] == payload.get("executor_id")), {})
        for key in ("task_type", "dataset_name", "metric_directions"):
            if key in entry:
                payload[key] = entry[key]
        payload.update(schema_version=1, hypothesis_id=hypothesis["hypothesis_id"],
                       source_plan_version="RP_v1", experiment_id=experiment_id,
                       experiment_kind=kind, research_question=brief.research_question)
        validate_artifact("experiment", payload, source="Planner PilotSpec")
        return payload

    def analyze_experiment(
        self, experiment: Mapping[str, Any], verified_result: Mapping[str, Any], research_context: Mapping[str, Any]
    ) -> Dict[str, Any]:
        """只分析已核验的 run，返回供 Manager 检查的状态建议。"""
        if verified_result.get("verification_status") != "VERIFIED":
            raise PlannerError("Planner cannot assess an unverified experiment")
        evidence = {key: verified_result[key] for key in ("run_id", "metrics", "evaluation_ids")}
        evidence["cells"] = [
            {key: cell[key] for key in ("arm", "seed", "metrics", "evaluation_ids")}
            for cell in verified_result.get("cells", [])
        ]
        payload = self._ask(ASSESSMENT_SYSTEM, {
            "experiment_spec": dict(experiment),
            "verified_result": evidence,
            "research_context": dict(research_context),
        })
        payload.update(schema_version=1, run_id=verified_result["run_id"],
                       assessment_id=f"{verified_result['run_id']}-assessment",
                       experiment_id=experiment["experiment_id"], verification_status="VERIFIED",
                       metrics=verified_result["metrics"])
        validate_artifact("run_assessment", payload, source="Planner RunAssessment")
        valid_ids = set(verified_result["evaluation_ids"])
        cited = set(payload["supporting_evidence_ids"] + payload["contradicting_evidence_ids"])
        if not cited <= valid_ids:
            raise PlannerError("结果分析引用了不存在的评价记录")
        return payload

    def _ask(self, system_prompt: str, payload: Mapping[str, Any]) -> Dict[str, Any]:
        """执行一个有界 JSON 模型调用并统计调用次数。"""
        self.calls += 1
        try:
            response = self._chat_json([
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
            ])
        except BudgetError:
            raise
        except Exception as exc:
            raise PlannerError(str(exc)) from exc
        if not isinstance(response, dict):
            raise PlannerError("model response must be a JSON object")
        return response


def _compact(rows: Iterable[Mapping[str, Any]], max_chars: int) -> List[Dict[str, Any]]:
    """去除模型上下文中的长段落，保留 claim、结构化字段和原文引用。"""
    compacted = []
    for row in rows:
        compacted.append(_truncate_value(row, max_chars))
    return compacted


def _truncate_value(value: Any, max_chars: int) -> Any:
    """递归缩短长引文，保持传给模型的结构仍是合法 JSON。"""
    if isinstance(value, str):
        return value[:max_chars]
    if isinstance(value, list):
        return [_truncate_value(item, max_chars) for item in value[:30]]
    if isinstance(value, dict):
        return {str(key): _truncate_value(item, max_chars) for key, item in value.items()}
    return value


def _string_list(value: Any) -> List[str]:
    """筛选模型返回的非空文本数组。"""
    if not isinstance(value, list):
        return []
    return [item.strip() for item in value if isinstance(item, str) and item.strip()]
