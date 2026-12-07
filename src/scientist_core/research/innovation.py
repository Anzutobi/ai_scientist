"""在 PLAN 阶段持久化创新创意审查、排序和数据审核状态。"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Callable, Iterable, Mapping

from ..contracts.loader import read_json, validate_artifact, write_json_atomic, write_jsonl_atomic
from .models import ResearchBrief
from .planner import PlannerError, ResearchPlanner
from .protocol_management import ProtocolManagement, digest

MAX_IDEA_REVISIONS = 2
DATA_SOURCE_SHORTLIST = 3
WORKFLOW_PATH = "plan/innovation_discovery.json"


class InnovationDiscoveryWorkflow:
    """维护可恢复的 Idea 状态转移，不让 Planner 决定流程顺序或重试上限。"""

    def __init__(self, root: Path, state: Mapping, task: Mapping, brief: ResearchBrief,
                 planner: ResearchPlanner, protocol: ProtocolManagement,
                 evidence: Iterable[Mapping], enrichment: Iterable[Mapping], synthesis: Mapping) -> None:
        """绑定不可变任务证据和 PLAN 运行时服务。"""
        self.root = Path(root)
        self.path = self.root / WORKFLOW_PATH
        self.state, self.task, self.brief = dict(state), dict(task), brief
        self.planner, self.protocol = planner, protocol
        evidence_rows, enrichment_rows = list(evidence), list(enrichment)
        self.evidence, self.enrichment = [*evidence_rows, *enrichment_rows], enrichment_rows
        self.synthesis = dict(synthesis)
        self.source_sha256 = digest({"research_id": state["run_id"], "task": self.task,
                                     "question": brief.research_question,
                                     "evidence": self.evidence, "paper_evidence": self.enrichment,
                                     "synthesis": self.synthesis})
        if self.path.is_file():
            self.workflow = read_json(self.path)
            validate_artifact("innovation_discovery", self.workflow, source=WORKFLOW_PATH)
            if self.workflow["source_sha256"] != self.source_sha256:
                raise PlannerError("创新工作流绑定的文献证据已改变，请为更新后的证据创建新研究任务")
        else:
            self.workflow = {"schema_version": 1, "research_id": state["run_id"],
                             "source_sha256": self.source_sha256, "phase": "IDEA_GENERATION",
                             "ideas": [self._idea(item) for item in []]}

    def run(self, hypotheses: list[dict], discover_sources: Callable[[dict], tuple[dict, list[dict]]],
            audit_dataset: Callable[[dict], dict]) -> dict:
        """依序执行新颖性、可行性、来源探测、方向冻结和数据质量审核。"""
        if not self.workflow["ideas"]:
            self.workflow["ideas"] = [self._idea(item) for item in hypotheses]
            self._save()
        if self.workflow["phase"] == "READY" and self.workflow.get("selection"):
            selected = next((idea for idea in self.workflow["ideas"]
                             if idea["idea_id"] == self.workflow["selection"]["hypothesis_id"]), None)
            if selected is None:
                raise PlannerError("已冻结的创新 Idea 不在状态记录中")
            return self._ready_plan(selected)
        needs_human = self._review_ideas()
        if needs_human:
            return {"status": "NEEDS_HUMAN", "reason": needs_human}
        eligible_states = {"NOVELTY_ACCEPTED", "FEASIBLE", "DATA_READY", "SOURCE_SEARCHED",
                           "SELECTED", "UNSELECTED"}
        if not any(idea["status"] in eligible_states for idea in self.workflow["ideas"]):
            return self._fallback("没有创意通过当前证据下的新颖性初筛")

        self._assess_feasibility([idea for idea in self.workflow["ideas"]
                                  if idea["status"] == "NOVELTY_ACCEPTED"])
        source_candidates = {"FEASIBLE", "DATA_READY", "SOURCE_SEARCHED"}
        if (not any(idea["status"] in source_candidates for idea in self.workflow["ideas"])
                and not self.workflow.get("selection")):
            return self._fallback("通过新颖性初筛的创意均不适合当前实验预算或执行能力")

        if not self.workflow.get("selection"):
            ranked = sorted([idea for idea in self.workflow["ideas"]
                             if idea["status"] in {"FEASIBLE", "DATA_READY", "SOURCE_SEARCHED"}],
                            key=self._ranking_key)[:DATA_SOURCE_SHORTLIST]
            self.workflow["phase"] = "DATA_DISCOVERY"
            self._save()
            for idea in ranked:
                if idea["status"] == "FEASIBLE":
                    hypothesis, candidates = discover_sources(idea["hypothesis"])
                    idea["hypothesis"] = hypothesis
                    self._update_card(idea, hypothesis)
                    for candidate in candidates:
                        candidate.setdefault("source_id", hashlib.sha256(
                            str(candidate.get("url", "")).encode("utf-8")
                        ).hexdigest()[:16])
                    idea["dataset_sources"] = candidates
                    idea["data_sources_found"] = sum(item.get("status") == "AVAILABLE" for item in candidates)
                    idea["status"] = "DATA_READY" if any(
                        item.get("status") == "AVAILABLE" for item in candidates
                    ) else "SOURCE_SEARCHED"
                    self._save()

            available = [idea for idea in ranked if idea["status"] == "DATA_READY"]
            if not available:
                return self._fallback("前排可行创意没有可访问且符合预算的数据源")
            self._select_idea(available)
        if self.workflow["phase"] == "NEEDS_HUMAN":
            return {"status": "NEEDS_HUMAN", "reason": self.workflow["needs_human_reason"]}
        selected = next((idea for idea in self.workflow["ideas"]
                         if idea["idea_id"] == self.workflow["selection"]["hypothesis_id"]), None)
        if selected is None:
            raise PlannerError("已冻结的创新 Idea 不在状态记录中")
        if self.workflow.get("dataset_audit") and self.workflow["phase"] == "READY":
            return self._ready_plan(selected)
        self.workflow["phase"] = "DATA_AUDIT"
        self._save()
        audit = audit_dataset(selected["hypothesis"])
        self.workflow["dataset_audit"] = {
            "status": "APPROVED", "directory": audit["audit"]["directory"],
            "task_id": audit["audit"]["task_id"], "record_sha256": audit["audit"]["record_sha256"],
            "receipt_sha256": audit["audit"]["artifact_receipt_sha256"],
            "feasibility": audit["audit"]["feasibility"],
        }
        if audit["audit"]["feasibility"]["verdict"] != "SUITABLE":
            selected["status"] = "DATA_BLOCKED"
            self._save()
            return self._fallback("所选方向的数据质量不足以支持 Pilot · " +
                                   audit["audit"]["feasibility"]["reason"])
        self.workflow["phase"] = "READY"
        self._save()
        return self._ready_plan(selected)

    def _review_ideas(self) -> str | None:
        """对每个 Idea 执行有界学术检索和最多两次 Planner 修订。"""
        if any(idea["status"] in {"GENERATED", "REVISING"} for idea in self.workflow["ideas"]):
            self.workflow["phase"] = "NOVELTY_REVIEW"
            self._save()
        for idea in self.workflow["ideas"]:
            while idea["status"] in {"GENERATED", "REVISING"}:
                hypothesis = idea["hypothesis"]
                iteration = len(idea["novelty_reviews"]) + 1
                query = _novelty_query(self.brief, hypothesis)
                search, references = self.protocol.search_related_works(query)
                if search["status"] == "UNAVAILABLE":
                    self.workflow["phase"] = "NEEDS_HUMAN"
                    self._save()
                    return "针对性新颖性检索暂不可用 · " + str(search.get("reason", "未知原因"))
                review = self.planner.review_innovation_novelty(
                    self.brief, hypothesis, references, self.evidence, self.synthesis, iteration,
                )
                record = {"iteration": iteration, "query": query, "search_status": search["status"],
                          "related_works": references[:4], **review}
                idea["novelty_score"] = max(0.0, min(1.0, 1.0 - review["similarity_score"]))
                known_works = {work.get("paper_id") for work in idea["related_works"]}
                idea["related_works"].extend(work for work in references[:4]
                                             if work.get("paper_id") not in known_works)
                if review["decision"] == "REVISE":
                    if idea["revision_count"] >= MAX_IDEA_REVISIONS:
                        record["decision"] = "REJECT"
                        record["comments"] += " 已达到最多两次修订上限。"
                        idea["status"] = "NOVELTY_REJECTED"
                    else:
                        revised = self.planner.revise_innovation_idea(
                            self.brief, hypothesis, review, [*references, *self.evidence],
                        )
                        record["revision_reason"] = review["comments"]
                        idea["hypothesis"] = revised
                        self._update_card(idea, revised)
                        idea["revision_count"] += 1
                        idea["status"] = "REVISING"
                else:
                    idea["status"] = "NOVELTY_ACCEPTED" if review["decision"] == "ACCEPT" else "NOVELTY_REJECTED"
                idea["novelty_reviews"].append(record)
                self._save()
                if idea["status"] == "REVISING":
                    idea["status"] = "GENERATED"
                    self._save()
        return None

    def _assess_feasibility(self, ideas: list[dict]) -> None:
        """核对 Idea 的技术执行条件和费用、时间估算，再进行数据源检索。"""
        if ideas:
            self.workflow["phase"] = "FEASIBILITY"
            self._save()
        for idea in ideas:
            if idea.get("feasibility") is not None:
                continue
            assessment = self.planner.assess_innovation_feasibility(self.brief, idea["hypothesis"])
            idea["feasibility"] = assessment
            idea["feasibility_score"] = assessment["score"]
            idea["hypothesis"]["feasibility"] = {"score": assessment["score"],
                                                  "reason": assessment["reason"]}
            idea["hypothesis"]["expected_cost"] = assessment["expected_cost"]
            idea["status"] = "DEFERRED" if assessment["decision"] == "DEFER" else assessment["decision"]
            self._save()

    def _select_idea(self, available: list[dict]) -> None:
        """让 Planner 在可行且有数据源的 Idea 中冻结一个方向。"""
        if self.workflow.get("selection"):
            return
        sources = {idea["idea_id"]: idea["dataset_sources"] for idea in available}
        selection = self.planner.select_innovation_idea(
            [idea["hypothesis"] for idea in available], sources, self.brief.budget, brief=self.brief,
        )
        if selection.get("recommended_hypothesis_id") is None:
            self.workflow["phase"] = "NEEDS_HUMAN"
            self.workflow["needs_human_reason"] = selection["reason"]
            self._save()
            return
        selected_source_id = selection["selected_dataset_source_id"]
        for idea in self.workflow["ideas"]:
            if idea["idea_id"] == selection["recommended_hypothesis_id"]:
                idea["status"] = "SELECTED"
                selected_source = next((item for item in idea["dataset_sources"]
                                        if item.get("source_id") == selected_source_id
                                        and item.get("status") == "AVAILABLE"), None)
                if selected_source is None:
                    raise PlannerError("冻结的 DatasetSourceCandidate 不在 Idea 的可用来源中")
                dataset = idea["hypothesis"]["generated_plan"]["dataset"]
                dataset["source"] = selected_source["url"]
                if selected_source.get("size_bytes") is not None:
                    dataset["size_bytes"] = selected_source["size_bytes"]
                else:
                    dataset.pop("size_bytes", None)
                for key, field in (("version", "revision"), ("license", "license"),
                                   ("sha256", "sha256")):
                    if selected_source.get(key) is not None:
                        dataset[field] = selected_source[key]
                self._update_card(idea, idea["hypothesis"])
            elif idea["status"] in {"DATA_READY", "FEASIBLE"}:
                idea["status"] = "UNSELECTED"
        self.workflow["selection"] = {"hypothesis_id": selection["recommended_hypothesis_id"],
                                      "selected_idea_id": selection.get("selected_idea_id",
                                                                         selection["recommended_hypothesis_id"]),
                                      "selection_source": selection.get("selection_source", "planner"),
                                      **({"fallback_reason": selection["fallback_reason"]}
                                         if selection.get("fallback_reason") else {}),
                                      **({"task_constraint_check": selection["task_constraint_check"]}
                                         if selection.get("task_constraint_check") else {}),
                                      "dataset_source_id": selected_source_id,
                                      "reason": selection["reason"], "risks": selection["risks"]}
        self.workflow["phase"] = "IDEA_SELECTION"
        self._save()

    def _ready_plan(self, selected: dict) -> dict:
        """仅把冻结方向设为可调度，保留其他 Idea 的审查结果供人工查看。"""
        hypotheses = []
        for idea in self.workflow["ideas"]:
            hypothesis = dict(idea["hypothesis"])
            if idea["idea_id"] != selected["idea_id"]:
                hypothesis["candidate_experiment_id"] = "unsupported"
                hypothesis.pop("generated_plan", None)
            validate_artifact("hypothesis", hypothesis, source=f"Innovation Idea {idea['idea_id']}")
            hypotheses.append(hypothesis)
        self._write_hypothesis_pool()
        selection = self.workflow["selection"]
        recommendation = {"recommended_hypothesis_id": selected["idea_id"],
                          "reason": selection["reason"], "risks": selection["risks"],
                          "evidence_refs": [ref for ref in selected["hypothesis"]["related_evidence_ids"]
                                            if ref in self.synthesis.get("evidence_refs", [])]}
        return {"status": "READY", "hypotheses": hypotheses, "recommendation": recommendation}

    def _fallback(self, reason: str) -> dict:
        """记录研究依据不足，让调用方转入现有知识综合分支。"""
        self.workflow["phase"] = "KNOWLEDGE_FALLBACK"
        self.workflow["fallback_reason"] = reason
        self._save()
        return {"status": "KNOWLEDGE_FALLBACK", "reason": reason}

    def _save(self) -> None:
        """先验证并原子保存完整 Idea 状态，供 PLAN 恢复时复用。"""
        validate_artifact("innovation_discovery", self.workflow, source=WORKFLOW_PATH)
        write_json_atomic(self.path, self.workflow)
        self._write_hypothesis_pool()

    def _write_hypothesis_pool(self) -> None:
        """将创新复审后的完整 Idea 同步到 Manager 使用的标准假设池。"""
        write_jsonl_atomic(self.root / "plan" / "hypothesis_pool.jsonl",
                           [idea["hypothesis"] for idea in self.workflow["ideas"]])

    @staticmethod
    def _idea(hypothesis: dict) -> dict:
        """将 Planner 假设包装为有稳定编号和独立审查历史的 IdeaCard。"""
        card = {"idea_id": hypothesis["hypothesis_id"], "hypothesis": hypothesis,
                "related_works": [], "novelty_score": None, "feasibility_score": None,
                "status": "GENERATED", "revision_count": 0, "novelty_reviews": [],
                "dataset_sources": [], "data_sources_found": 0}
        InnovationDiscoveryWorkflow._update_card(card, hypothesis)
        return card

    @staticmethod
    def _update_card(card: dict, hypothesis: dict) -> None:
        """使 IdeaCard 的摘要字段随当前有效假设版本同步更新。"""
        card.update(statement=hypothesis["claim"], proposed_method=list(hypothesis["method_candidates"]),
                    expected_benefit=hypothesis["performance_value"]["reason"])

    @staticmethod
    def _ranking_key(idea: dict) -> tuple:
        """优先可行性评分高、价值较高且成本较低的 Idea。"""
        hypothesis = idea["hypothesis"]
        return (-idea["feasibility"]["score"], -hypothesis["discovery_value"]["score"],
                -hypothesis["performance_value"]["score"], hypothesis["expected_cost"]["wall_minutes"],
                idea["idea_id"])


def _novelty_query(brief: ResearchBrief, hypothesis: Mapping) -> str:
    """从问题、主张和机制生成不含路径或私有参数的公共学术检索词。"""
    text = " ".join((brief.research_question, str(hypothesis.get("claim", "")),
                     str(hypothesis.get("mechanism", ""))))
    words = re.findall(r"[^\W_]+", text, flags=re.UNICODE)
    query = " ".join(words)[:180].strip()
    if len(query) < 3:
        raise PlannerError("Idea 无法生成有效的公共学术检索词")
    return query
