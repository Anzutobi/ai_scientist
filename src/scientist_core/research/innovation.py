"""在 PLAN 阶段持久化创新创意审查、排序和数据审核状态。"""
from __future__ import annotations
from .scientific_protocol import DesignPending, science_reference

import hashlib
import re
import traceback
from difflib import SequenceMatcher
from pathlib import Path
from typing import Callable, Iterable, Mapping

from ..analysis.service import DataAnalysisComponentError, DataAnalysisError
from .budget import BudgetError, CallRetryExhausted
from .dataset_resolver import freeze_dataset_source
from ..contracts.loader import ContractError, read_json, read_yaml, validate_artifact, write_json_atomic, write_jsonl_atomic
from .models import ResearchBrief
from .layout import hypothesis_directory
from .planner import PlannerError, ResearchPlanner
from .protocol_management import ProtocolManagement, digest

MAX_IDEA_REVISIONS = 2
MAX_DATASET_AUDIT_ATTEMPTS = 2
WORKFLOW_PATH = "plan/innovation_discovery.json"


class InnovationDiscoveryWorkflow:
    """维护可恢复的 Idea 状态转移，不让 Planner 决定流程顺序或重试上限。"""

    def __init__(self, root: Path, state: Mapping, task: Mapping, brief: ResearchBrief,
                 planner: ResearchPlanner, protocol: ProtocolManagement,
                 evidence: Iterable[Mapping], enrichment: Iterable[Mapping], synthesis: Mapping,
                 *, innovation_frame: Mapping | None = None) -> None:
        """绑定不可变任务证据和 PLAN 运行时服务。"""
        self.root = Path(root)
        self.path = self.root / WORKFLOW_PATH
        self.state, self.task, self.brief = dict(state), dict(task), brief
        self.planner, self.protocol = planner, protocol
        evidence_rows, enrichment_rows = list(evidence), list(enrichment)
        self.evidence, self.enrichment = [*evidence_rows, *enrichment_rows], enrichment_rows
        self.synthesis = dict(synthesis)
        self.innovation_frame = dict(innovation_frame or {})
        # 新增额度另有哈希凭据，创新审查始终绑定初始任务文件。
        frozen_task = read_yaml(self.root / "task.yaml") if (self.root / "task.yaml").is_file() else self.task
        self.source_sha256 = digest({"research_id": state["run_id"], "task": frozen_task,
                                     "question": brief.research_question,
                                     "evidence": self.evidence, "paper_evidence": self.enrichment,
                                     "synthesis": self.synthesis, "innovation_frame": self.innovation_frame})
        legacy_source_sha256 = digest({"research_id": state["run_id"], "task": frozen_task,
                                       "question": brief.research_question,
                                       "evidence": self.evidence, "paper_evidence": self.enrichment,
                                       "synthesis": self.synthesis})
        if self.path.is_file():
            self.workflow = read_json(self.path)
            validate_artifact("innovation_discovery", self.workflow, source=WORKFLOW_PATH)
            if self.workflow["source_sha256"] == legacy_source_sha256:
                self.workflow["source_sha256"] = self.source_sha256
                self._save()
            elif self.workflow["source_sha256"] != self.source_sha256:
                raise PlannerError("创新工作流绑定的文献证据已改变，请为更新后的证据创建新研究任务")
        else:
            self.workflow = {"schema_version": 1, "research_id": state["run_id"],
                             "source_sha256": self.source_sha256, "phase": "IDEA_GENERATION",
                             "ideas": [self._idea(item) for item in []]}
        question = str(self.innovation_frame.get("research_question") or brief.research_question).strip()
        migrated = False
        for idea in self.workflow["ideas"]:
            hypothesis = idea["hypothesis"]
            if not isinstance(hypothesis.get("research_question"), str) or not hypothesis["research_question"].strip():
                hypothesis["research_question"] = question
                migrated = True
        if migrated:
            self._save()

    def run(self, hypotheses: list[dict], discover_sources: Callable[[dict], tuple[dict, list[dict]]],
            audit_dataset: Callable[[dict], dict]) -> dict:
        """从旧任务的完整假设池继续原有多候选评审。"""
        if not self.workflow["ideas"]:
            self.workflow["ideas"] = [self._idea(item) for item in hypotheses]
            self._save()
        return self._run_expanded(self.workflow["ideas"], discover_sources, audit_dataset)

    def run_cards(self, cards, screen_cards, expand_card, discover_sources, audit_dataset,
                  *, review_idea: Callable[[dict], dict] | None = None) -> dict:
        """按持久化评分逐条展开候选，继续沿用正式审查与数据审核状态。"""
        card_hash = digest(cards)
        if "idea_pool_sha256" not in self.workflow:
            screening = screen_cards()
            ResearchPlanner.validate_innovation_card_screen(screening, cards)
            self.workflow.update(idea_pool_sha256=card_hash, card_screen=screening, card_failures={})
            self._save()
        elif self.workflow["idea_pool_sha256"] != card_hash:
            raise ContractError("创新工作流绑定的 Idea Card 池已改变")
        screening = self.workflow["card_screen"]
        ResearchPlanner.validate_innovation_card_screen(screening, cards)
        catalog = {card["hypothesis_id"]: card for card in cards}
        expanded = {idea["idea_id"]: idea for idea in self.workflow["ideas"]}
        failures = self.workflow["card_failures"]
        ranked = sorted((row for row in screening["assessments"] if row["decision"] == "ELIGIBLE"),
                        key=lambda row: (-row["score"], row["hypothesis_id"]))
        eligible = [row["hypothesis_id"] for row in ranked]
        if len(expanded) != len(self.workflow["ideas"]) or not (expanded.keys() | failures.keys()) <= set(eligible):
            raise ContractError("创新检查点包含未通过初审或重复的候选 ID")
        for identifier, idea in expanded.items():
            if idea["hypothesis"].get("hypothesis_id") != identifier:
                raise ContractError("创新假设与初审卡片 ID 不一致")
        self._write_hypothesis_pool()
        if self.workflow["phase"] == "READY":
            return self._run_expanded(list(expanded.values()), discover_sources, audit_dataset)

        pause_states = ("BUDGET_PAUSED", "COMPONENT_PAUSED", "SCIENTIFIC_REVIEW", "NEEDS_HUMAN", "CAPABILITY_UNSUPPORTED")
        candidates = ([identifier for identifier in eligible if identifier not in failures]
                      or [identifier for identifier in eligible if failures[identifier]["status"] in pause_states])
        for identifier in candidates:
            selection = self.workflow.get("selection")
            if selection and selection["hypothesis_id"] != identifier:
                expanded[selection["hypothesis_id"]]["status"] = "DATA_READY"
                self.workflow.pop("selection")
                self.workflow.pop("dataset_audit", None)
                self.workflow.pop("needs_human_reason", None)
                self.workflow["phase"] = "IDEA_GENERATION"
                self._save()
            try:
                if identifier not in expanded:
                    try:
                        recovered = self._recover_hypothesis(identifier)
                        hypothesis = (recovered if recovered is not None
                                      else expand_card(catalog[identifier]))
                        ResearchPlanner.validate_idea_expansion([hypothesis], catalog[identifier])
                    except DesignPending as error:
                        failures[identifier] = {"status": error.code,
                                                "reason": f"{error.code} · {error} · {error.path}"}
                        self._save()
                        continue
                    except (ContractError, PlannerError) as error:
                        failures[identifier] = self._failure("EXPANSION_FAILED", error)
                        self._save()
                        continue
                    idea = expanded[identifier] = self._idea(hypothesis)
                    self.workflow["ideas"].append(idea)
                    self._save()
                    self._write_hypothesis_pool()
                idea = expanded[identifier]
                if review_idea is not None and not idea["hypothesis"].get("scientific_protocol_ref"):
                    try:
                        reviewed = review_idea(dict(idea["hypothesis"]))
                    except (ContractError, PlannerError) as error:
                        failures[identifier] = self._failure("COMPONENT_PAUSED", error)
                        self._save()
                        continue
                    if reviewed is not None:
                        idea["hypothesis"] = reviewed
                        self._update_card(idea, reviewed)
                        self._save()
                        self._write_hypothesis_pool()
                result = self._run_expanded([expanded[identifier]], discover_sources, audit_dataset)
            except DesignPending as error:
                result = {"status": error.code, "reason": f"{error.code} · {error} · {error.path}"}
            except CallRetryExhausted as error:
                result = {"status": "COMPONENT_PAUSED", "reason": str(error)}
            except BudgetError as error:
                # 全局额度不足时后备卡片也需要等待同一额度。
                return {"status": "BUDGET_PAUSED", "reason": str(error)}
            except Exception as error:
                # 单个候选的科学审查或组件异常只隔离到该候选，其他候选项继续推进。
                result = self._failure("COMPONENT_PAUSED", error)
                result["reason"] = f"{type(error).__name__}: {error}"
                diagnostics = dict(result.get("diagnostics") or {})
                diagnostics.update({
                    "exception_type": type(error).__name__,
                    "traceback": traceback.format_exc()[-4000:],
                })
                result["diagnostics"] = diagnostics
            if result["status"] == "READY":
                return result
            failures[identifier] = result
            self._save()
        for status in pause_states:
            pending = [(identifier, failures[identifier]["reason"]) for identifier in eligible
                       if failures[identifier]["status"] == status]
            if pending:
                return {"status": status, "reason": "；".join(f"{identifier} · {reason}" for identifier, reason in pending)}
        reasons = "；".join(f"{identifier} · {failures[identifier]['reason']}" for identifier in eligible)
        return self._fallback(reasons or "所有创意卡片均未通过创新初审")

    def _run_expanded(self, ideas, discover_sources, audit_dataset) -> dict:
        """在本次启用的完整假设上执行正式评审、选源和审计。"""
        migrated_uncertainty = False
        for idea in ideas:
            idea.setdefault("selected_dataset_source_id", None)
            if idea["status"] == "INSUFFICIENT_EVIDENCE" and self.workflow["phase"] != "READY":
                idea["status"] = "PROVISIONAL_PASS"
                if idea.get("novelty_reviews"):
                    review = idea["novelty_reviews"][-1]
                    review["candidate_status"] = "PROVISIONAL_PASS"
                migrated_uncertainty = True
        if self.workflow["phase"] == "NEEDS_HUMAN" and migrated_uncertainty:
            self.workflow["phase"] = "NOVELTY_REVIEW"
            self.workflow.pop("needs_human_reason", None)
        if migrated_uncertainty:
            self._save()
        if self.workflow["phase"] == "READY" and self.workflow.get("selection"):
            selected = next((idea for idea in ideas
                             if idea["idea_id"] == self.workflow["selection"]["hypothesis_id"]), None)
            if selected is None:
                raise PlannerError("已冻结的创新 Idea 不在状态记录中")
            return self._ready_plan(selected)
        for idea in ideas:
            check = idea.get("feasibility") or {}
            cost = check.get("expected_cost", {})
            if (idea["status"] == "INFEASIBLE" and check.get("budget_only")
                    and cost["wall_minutes"] <= self.brief.budget["max_wall_minutes"]
                    and cost["api_cost_usd"] <= self.brief.budget["max_cost_usd"]):
                idea["status"] = check["decision"] = "FEASIBLE"
                check.pop("budget_only")
                self._save()
        needs_human = self._review_ideas(ideas)
        if needs_human:
            return {"status": "NEEDS_HUMAN", "reason": needs_human}
        eligible_states = {"NOVELTY_ACCEPTED", "PASS", "PROVISIONAL_PASS", "FEASIBLE", "DATA_READY", "SOURCE_SEARCHED",
                           "SELECTED", "UNSELECTED"}
        if not any(idea["status"] in eligible_states for idea in ideas):
            if any((idea.get("feasibility") or {}).get("budget_only") for idea in ideas):
                return {"status": "BUDGET_PAUSED", "reason": "可行候选预计超出研究额度，等待追加预算"}
            return self._fallback("没有创意通过当前证据下的新颖性初筛")

        self._assess_feasibility([idea for idea in ideas
                                  if idea["status"] in {"NOVELTY_ACCEPTED", "PASS", "PROVISIONAL_PASS"}])
        source_candidates = {"FEASIBLE", "DATA_READY", "SOURCE_SEARCHED"}
        if (not any(idea["status"] in source_candidates for idea in ideas)
                and not self.workflow.get("selection")):
            if any((idea.get("feasibility") or {}).get("budget_only") for idea in ideas):
                return {"status": "BUDGET_PAUSED", "reason": "可行候选预计超出研究额度，等待追加预算"}
            return self._fallback("通过新颖性初筛的创意均不适合当前实验预算或执行能力")

        if (not self.workflow.get("selection") or any(idea["status"] == "FEASIBLE" for idea in ideas)):
            ranked = sorted([idea for idea in ideas
                             if idea["status"] in {"FEASIBLE", "DATA_READY", "SOURCE_SEARCHED"}],
                            key=self._ranking_key)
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
                    first_available = next((item for item in candidates if item.get("status") == "AVAILABLE"), None)
                    if first_available:
                        idea["selected_dataset_source_id"] = first_available["source_id"]
                    idea["status"] = "DATA_READY" if any(
                        item.get("status") == "AVAILABLE" for item in candidates
                    ) else "SOURCE_SEARCHED"
                    self._save()

            available = [idea for idea in ranked if idea["status"] == "DATA_READY"]
            if not available and not self.workflow.get("selection"):
                return self._fallback(self._source_failure_reason(ranked))
            self._select_idea(available)
        if self.workflow["phase"] == "NEEDS_HUMAN":
            return {"status": "NEEDS_HUMAN", "reason": self.workflow["needs_human_reason"]}
        selected = next((idea for idea in ideas
                         if idea["idea_id"] == self.workflow["selection"]["hypothesis_id"]), None)
        if selected is None:
            raise PlannerError("已冻结的创新 Idea 不在状态记录中")
        if self.workflow.get("dataset_audit") and self.workflow["phase"] == "READY":
            return self._ready_plan(selected)
        self.workflow["phase"] = "DATA_AUDIT"
        self._save()
        attempts = 0
        while True:
            try:
                audit = audit_dataset(selected["hypothesis"])["audit"]
            except DataAnalysisComponentError as error:
                # 组件没有完成审核时不作数据结论：有限重试后保留检查点，等待修复后恢复。
                attempts += 1
                counter = self.workflow.setdefault("component_audit_attempts", {})
                counter[selected["idea_id"]] = int(counter.get(selected["idea_id"], 0)) + 1
                self._save()
                if attempts < MAX_DATASET_AUDIT_ATTEMPTS:
                    continue
                self.workflow["phase"] = "COMPONENT_PAUSED"
                self.workflow["needs_human_reason"] = (
                    f"数据质量审核组件连续 {attempts} 次未完成 · {error} · "
                    "该候选的数据适配尚未作出结论；修复组件后用同一命令恢复，已完成的检索、新颖性与可行性结果会保留。")
                self._save()
                return {"status": "COMPONENT_PAUSED", "reason": self.workflow["needs_human_reason"]}
            except (DataAnalysisError, ValueError, OSError) as error:
                if self.workflow.get("dataset_audit"):
                    raise
                failure = str(error)
                break
            else:
                self.workflow["dataset_audit"] = {
                    "status": "APPROVED", "directory": audit["directory"], "task_id": audit["task_id"],
                    "record_sha256": audit["record_sha256"], "receipt_sha256": audit["artifact_receipt_sha256"],
                    "feasibility": audit["feasibility"],
                }
                failure = audit["feasibility"]["reason"] if audit["feasibility"]["verdict"] != "SUITABLE" else ""
                break
        if failure:
            selected.update(status="DATA_BLOCKED", audit_failure=failure)
            self.workflow.pop("dataset_audit", None)
            self.workflow.pop("selection")
            for idea in ideas:
                if idea["status"] == "UNSELECTED":
                    idea["status"] = "DATA_READY" if idea["data_sources_found"] else "FEASIBLE"
            self._save()
            if any(idea["status"] in {"DATA_READY", "FEASIBLE"} for idea in ideas):
                return self._run_expanded(ideas, discover_sources, audit_dataset)
            return self._fallback("通过可行性筛查的候选均缺少适用的数据 · " + failure)
        self.workflow["phase"] = "READY"
        self.workflow.pop("fallback_reason", None)
        self.workflow.pop("needs_human_reason", None)
        self.workflow.get("card_failures", {}).pop(selected["idea_id"], None)
        self._save()
        return self._ready_plan(selected)

    def _review_ideas(self, ideas: list[dict]) -> str | None:
        """逐篇筛查证据、必要时深读，并仅为实质修订消耗最多两次额度。"""
        if any(idea["status"] in {"GENERATED", "REVISING"} for idea in ideas):
            self.workflow["phase"] = "NOVELTY_REVIEW"
            self._save()
        for idea in ideas:
            while idea["status"] in {"GENERATED", "REVISING"}:
                hypothesis = idea["hypothesis"]
                iteration = len(idea["novelty_reviews"]) + 1
                supplementary = any(item.get("supplementary_search") for item in idea["novelty_reviews"])
                record = idea.get("pending_novelty_review")
                if record is None:
                    record = {"iteration": iteration,
                              **self._screen_idea_novelty(hypothesis, iteration, supplementary=supplementary)}
                screening = record
                idea["novelty_score"] = (max(0.0, min(1.0, 1.0 - screening["similarity_score"]))
                                         if screening["evidence_status"] == "SUFFICIENT" else None)
                known_works = {work.get("paper_id") for work in idea["related_works"]}
                idea["related_works"].extend(work for work in screening["related_works"]
                                             if work.get("paper_id") not in known_works)
                decision = screening["decision"]
                if decision == "INSUFFICIENT_EVIDENCE":
                    prior_supplement = any(item.get("supplementary_search")
                                           for item in idea["novelty_reviews"])
                    if not prior_supplement and screening["search_status"] != "UNAVAILABLE":
                        record["supplementary_search"] = True
                        idea["novelty_reviews"].append(record)
                        idea["status"] = "GENERATED"
                        self._save()
                        continue
                    relevant = [item for item in screening["paper_assessments"]
                                if item.get("relevance") in {"HIGH", "MEDIUM"}]
                    unresolved_relevant = [item for item in relevant if not all(item.get(field) for field in
                                          ("core_mechanism", "task_setting", "contribution"))]
                    retry = int(idea.get("evidence_research_retries", 0))
                    if relevant and not unresolved_relevant and retry < 2:
                        refreshed = self._revise_after_checkpoint(idea, record)
                        changed = _substantive_revision_fields(hypothesis, refreshed)
                        if not changed:
                            idea["evidence_research_retries"] = retry + 1
                            record["decision"] = "INSUFFICIENT_EVIDENCE"
                            record["comments"] += " 当前 Idea 未作出新的实质差异；继续补充更窄的领域对照查询。"
                            record["supplementary_search"] = True
                            idea["novelty_reviews"].append(record)
                            self._save()
                            continue
                        idea["hypothesis"] = refreshed
                        self._update_card(idea, refreshed)
                        idea["evidence_research_retries"] = retry + 1
                        record["decision"] = "INSUFFICIENT_EVIDENCE"
                        record["changed_elements"] = changed
                        record["revision_diff"] = _revision_diff(hypothesis, refreshed, changed)
                        record["comments"] += " 仅作为 evidence-directed 查询改写，未计入两次 Idea 实质修订上限。"
                        record["supplementary_search"] = True
                        idea["novelty_reviews"].append(record)
                        self._save()
                        continue
                    if not relevant and screening["search_status"] in {"FOUND", "NO_RESULTS"}:
                        record["decision"] = "PROVISIONAL_PASS"
                    record["candidate_status"] = "PROVISIONAL_PASS"
                    record["comments"] += " 当前证据未能判定重复，保留候选并继续可行性筛查。"
                    idea["status"] = "PROVISIONAL_PASS"
                elif decision == "REVISE":
                    if idea["revision_count"] >= MAX_IDEA_REVISIONS:
                        record["decision"] = "INSUFFICIENT_EVIDENCE"
                        record["comments"] += " 已达到最多两次实质修订上限，但审查意见仍要求修订，不能据此作出科学性拒绝。"
                        idea["novelty_reviews"].append(record)
                        idea["status"] = "PROVISIONAL_PASS"
                        record["candidate_status"] = "PROVISIONAL_PASS"
                        record["comments"] += " 保留为待验证候选。"
                        self._save()
                        break
                    else:
                        revised = self._revise_after_checkpoint(idea, record)
                        changed = _substantive_revision_fields(hypothesis, revised)
                        record["revision_reason"] = screening["comments"]
                        record["changed_elements"] = changed
                        if not changed:
                            record["decision"] = "INSUFFICIENT_EVIDENCE"
                            record["comments"] += " Planner 修订未改变研究问题、核心机制、预测或证伪条件，未消耗修订额度。"
                            idea["novelty_reviews"].append(record)
                            idea["status"] = "PROVISIONAL_PASS"
                            record["candidate_status"] = "PROVISIONAL_PASS"
                            record["comments"] += " 保留为待验证候选。"
                            self._save()
                            break
                        idea["hypothesis"] = revised
                        record["revision_diff"] = _revision_diff(hypothesis, revised, changed)
                        self._update_card(idea, revised)
                        idea["revision_count"] += 1
                        idea["status"] = "REVISING"
                else:
                    idea["status"] = (decision if decision in {"PASS", "PROVISIONAL_PASS"}
                                      else "NOVELTY_REJECTED")
                idea["novelty_reviews"].append(record)
                self._save()
                if idea["status"] == "REVISING":
                    idea["status"] = "GENERATED"
                    self._save()
        unresolved = [idea["idea_id"] for idea in self.workflow["ideas"]
                      if idea.get("status") == "PROVISIONAL_PASS" and idea.get("novelty_reviews")
                      and idea["novelty_reviews"][-1].get("decision") == "INSUFFICIENT_EVIDENCE"]
        if unresolved:
            if "idea_pool_sha256" in self.workflow:
                unresolved = list(dict.fromkeys([*self.workflow.get("unresolved_idea_ids", []), *unresolved]))
            self.workflow["unresolved_idea_ids"] = unresolved
            self._save()
        return None

    def _revise_after_checkpoint(self, idea: dict, record: dict) -> dict:
        """先保存已完成的新颖性审查，避免修订中断后重跑文献检索。"""
        if "pending_novelty_review" not in idea:
            idea["pending_novelty_review"] = record
            self._save()
        evidence = [*record["related_works"], *self.evidence]
        revised = idea.get("pending_hypothesis_revision")
        if revised is None:
            revised = self.planner.revise_innovation_idea(self.brief, idea["hypothesis"], record, evidence)
        if ref := idea["hypothesis"].get("scientific_protocol_ref"):
            if _substantive_revision_fields(idea["hypothesis"], revised):
                revised = {k: v for k, v in revised.items() if k != "scientific_protocol_ref"}
                idea["pending_hypothesis_revision"] = revised
                self._save()
                approved = self.protocol.scientific(self.planner, self.brief, revised, evidence, [], amends=ref)
                revised = {**revised, "scientific_protocol_ref": science_reference(approved)}
                idea.pop("pending_hypothesis_revision")
            else:
                revised["scientific_protocol_ref"] = ref
        idea.pop("pending_novelty_review")
        return revised

    def _screen_idea_novelty(self, hypothesis: dict, iteration: int, *, supplementary: bool) -> dict:
        """收集多条互补查询、筛选相关论文，并在机制证据缺失时深读近邻工作。"""
        return screen_innovation_novelty(
            self.brief, hypothesis, self.planner, self.protocol, self.evidence, self.synthesis,
            iteration, supplementary=supplementary,
        )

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
        for idea in available:
            if idea["idea_id"] == selection["recommended_hypothesis_id"]:
                idea["status"] = "SELECTED"
                selected_source = next((item for item in idea["dataset_sources"]
                                        if item.get("source_id") == selected_source_id
                                        and item.get("status") == "AVAILABLE"), None)
                if selected_source is None:
                    raise PlannerError("冻结的 DatasetSourceCandidate 不在 Idea 的可用来源中")
                freeze_dataset_source(idea["hypothesis"], selected_source)
                idea["selected_dataset_source_id"] = selected_source_id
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
        """保留已通过可行性和来源筛查的后备方向，数据审计由调度时完成。"""
        hypotheses = []
        for idea in self.workflow["ideas"]:
            if "idea_pool_sha256" in self.workflow and idea is not selected:
                continue
            hypothesis = dict(idea["hypothesis"])
            hypothesis["novelty_status"] = _hypothesis_novelty_status(idea)
            source_id = idea.get("selected_dataset_source_id")
            available = [row for row in idea.get("dataset_sources", []) if row["status"] == "AVAILABLE"]
            source = next((row for row in available if row["source_id"] == source_id), None)
            if source is None and available and idea["status"] in {"UNSELECTED", "DATA_READY"}:
                source = available[0]
            executable = idea is selected or (idea["status"] in {"UNSELECTED", "DATA_READY"} and source is not None)
            if idea is not selected and executable and source:
                hypothesis["generated_plan"] = dict(hypothesis["generated_plan"])
                freeze_dataset_source(hypothesis, source)
            if not executable:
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

    @staticmethod
    def _source_failure_reason(ideas: list[dict]) -> str:
        """汇总候选未取得可用数据源的原因，供失败门禁和知识回退说明。"""
        grouped: dict[str, list[str]] = {}
        for idea in ideas:
            identifier = str(idea.get("idea_id") or "候选")
            reasons: list[str] = []
            feasibility = (idea.get("hypothesis") or {}).get("feasibility") or {}
            reason = feasibility.get("reason")
            if isinstance(reason, str) and reason.strip():
                reasons.append(reason.strip())
            for candidate in idea.get("dataset_sources") or []:
                if not isinstance(candidate, dict) or candidate.get("status") == "AVAILABLE":
                    continue
                reason = candidate.get("reason")
                if isinstance(reason, str) and reason.strip() and reason.strip() not in reasons:
                    reasons.append(reason.strip())
            if not reasons:
                reasons.append("未记录具体原因")
            for reason in reasons:
                grouped.setdefault(reason, []).append(identifier)
        detail = "；".join(f"{'/'.join(ids)}：{reason}" for reason, ids in grouped.items())
        return "可行创意均没有可访问且符合预算的数据源" + (f" · {detail}" if detail else "")

    def _save(self) -> None:
        """先验证并原子保存完整 Idea 状态，供 PLAN 恢复时复用。"""
        validate_artifact("innovation_discovery", self.workflow, source=WORKFLOW_PATH)
        write_json_atomic(self.path, self.workflow)
        self._write_hypothesis_pool()

    def _write_hypothesis_pool(self) -> None:
        """将创新复审后的完整 Idea 同步到 Manager 使用的标准假设池。"""
        if self.workflow["ideas"]:
            write_jsonl_atomic(self.root / "plan" / "hypothesis_pool.jsonl",
                               [idea["hypothesis"] for idea in self.workflow["ideas"]])

    def _recover_hypothesis(self, identifier: str) -> dict | None:
        """从已有科学审查上下文恢复同一展开假设，避免恢复时重跑展开造成输入漂移。"""
        directory = hypothesis_directory(self.root, identifier) / "protocols"
        for path in sorted(directory.glob("scientific-v*.json"), reverse=True):
            try:
                record = read_json(path)
            except (OSError, ValueError):
                continue
            hypothesis = (record.get("context") or {}).get("hypothesis")
            if isinstance(hypothesis, dict):
                return hypothesis
        return None

    @staticmethod
    def _failure(status: str, error: Exception) -> dict:
        """记录失败状态，并在可恢复的执行诊断存在时一并保留。"""
        row = {"status": status, "reason": str(error)}
        diagnostics = getattr(error, "diagnostics", None)
        if isinstance(diagnostics, dict) and diagnostics:
            row["diagnostics"] = diagnostics
        return row

    @staticmethod
    def _idea(hypothesis: dict) -> dict:
        """将 Planner 假设包装为有稳定编号和独立审查历史的 IdeaCard。"""
        card = {"idea_id": hypothesis["hypothesis_id"], "hypothesis": hypothesis,
                "related_works": [], "novelty_score": None, "feasibility_score": None,
                "status": "GENERATED", "revision_count": 0, "novelty_reviews": [],
                "dataset_sources": [], "data_sources_found": 0}
        card["selected_dataset_source_id"] = None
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


def _deduplicate_papers(papers: Iterable[Mapping]) -> list[dict]:
    """跨查询按 DOI、URL 或标题合并论文，并补齐任一来源提供的摘要和全文链接。"""
    unique = {}
    for source in papers:
        row = dict(source)
        identity = str(row.get("doi") or row.get("source_url") or row.get("title") or row.get("paper_id"))
        key = re.sub(r"\s+", " ", identity).strip().casefold()
        if not key:
            continue
        old = unique.get(key)
        if old is None:
            unique[key] = row
            continue
        merged = {name: (value if value not in (None, "", []) else old.get(name))
                  for name, value in row.items()}
        if len(str(row.get("abstract") or "")) < len(str(old.get("abstract") or "")):
            merged["abstract"] = old.get("abstract")
        for name in ("html_url", "pdf_url", "authors", "venue", "year", "doi"):
            if not old.get(name) and row.get(name):
                merged[name] = row[name]
        unique[key] = merged
    return list(unique.values())


def _attach_prior_full_text(papers: list[dict], evidence: Iterable[Mapping]) -> list[dict]:
    """把 LIT 已完成的全文引文匹配到定向搜索命中的同一论文记录。"""
    evidence_rows = list(evidence)
    by_doi = {str(row.get("doi")).casefold(): row for row in evidence_rows if row.get("doi")}
    by_title = {_title_identity(str(row.get("title") or "")): row for row in evidence_rows
                if row.get("title")}
    merged = []
    for paper in papers:
        prior = (by_doi.get(str(paper.get("doi")).casefold()) if paper.get("doi") else None)
        prior = prior or by_title.get(_title_identity(str(paper.get("title") or "")))
        if prior and prior.get("fulltext_status") == "ok":
            paper = dict(paper)
            paper["source_evidence_id"] = prior.get("paper_id") or prior.get("evidence_id")
            paper["verified_full_text_fields"] = prior.get("fields", {})
        merged.append(paper)
    return merged


def _title_identity(value: str) -> str:
    """正规化论文标题，供检索记录与 LIT 全文回执连接。"""
    return re.sub(r"[^a-z0-9]+", "", value.casefold())


def _empty_novelty_comparison() -> dict:
    """表示尚无足够论文证据进行机制比较。"""
    return {"closest_work": [], "mechanism_overlap": "Evidence is insufficient to compare mechanisms.",
            "problem_solved": "The retrieved sources do not establish the problem solved.",
            "research_gap": "Supplementary search or verified full text is needed.",
            "difference_is_only_combination": False, "no_meaningful_gap": False,
            "distinguishing_experiment": "Define this after the evidence gap is resolved.",
            "reasoning": "Current evidence is insufficient for an accept or reject decision."}


def _substantive_revision_fields(before: Mapping, after: Mapping) -> list[str]:
    """比较研究问题、机制、目标和检验条件，拒绝只有换说法的修订。"""
    changed = []
    for field in ("research_question", "target_phenomenon", "claim", "mechanism", "novelty_gap"):
        old, new = before.get(field), after.get(field)
        if isinstance(old, str) and isinstance(new, str) and _material_text_change(old, new):
            changed.append(field)
    for field in ("predictions", "falsification_criteria"):
        old, new = before.get(field), after.get(field)
        if isinstance(old, list) and isinstance(new, list) and old != new:
            old_text = " ".join(str(item) for item in old)
            new_text = " ".join(str(item) for item in new)
            if _material_text_change(old_text, new_text):
                changed.append(field)
    return list(dict.fromkeys(changed))


def _revision_diff(before: Mapping, after: Mapping, fields: Iterable[str]) -> dict[str, dict]:
    """把实质修订字段的前后值保存到审查回执，供复核与报告追溯。"""
    return {field: {"before": before.get(field), "after": after.get(field)}
            for field in fields if before.get(field) != after.get(field)}


def _material_text_change(before: str, after: str) -> bool:
    """过滤仅改语序或少量措辞的改写，保留明显改变研究内容的差异。"""
    old = re.findall(r"[^\W_]+", before.casefold(), flags=re.UNICODE)
    new = re.findall(r"[^\W_]+", after.casefold(), flags=re.UNICODE)
    if not old or not new or old == new:
        return False
    left, right = set(old), set(new)
    overlap = len(left & right) / max(1, len(left | right))
    sequence = SequenceMatcher(None, " ".join(old), " ".join(new)).ratio()
    return overlap < 0.72 and sequence < 0.82


def screen_innovation_novelty(
    brief: ResearchBrief, hypothesis: dict, planner: ResearchPlanner, protocol: ProtocolManagement,
    evidence: Iterable[Mapping], synthesis: Mapping, iteration: int, *, supplementary: bool = False,
) -> dict:
    """共享 Idea 与派生假设的新颖性检索、相关性、全文阅读和证据门槛。"""
    query_planner = getattr(planner, "plan_innovation_search_queries", None)
    queries = (query_planner(brief, hypothesis, supplementary=supplementary)
               if callable(query_planner) else [_novelty_query(brief, hypothesis)])
    search_records, papers, unavailable = [], [], []
    for query in queries:
        search, found = protocol.search_related_works(query)
        search_records.append({"query": query, **search})
        if search.get("status") == "UNAVAILABLE":
            unavailable.append(search.get("reason", "检索源不可用"))
        papers.extend(found)
    papers = _attach_prior_full_text(_deduplicate_papers(papers)[:12], evidence)
    if unavailable and not any(item.get("status") in {"FOUND", "NO_RESULTS"} for item in search_records):
        return {"query": queries[0], "queries": queries, "search_status": "UNAVAILABLE",
                "search_records": search_records, "related_works": papers[:4],
                "evidence_status": "INSUFFICIENT", "paper_assessments": [],
                "decision": "INSUFFICIENT_EVIDENCE", "similarity_score": 0.5,
                "comments": "; ".join(str(item) for item in unavailable)[:600],
                "evidence_refs": [], "comparison": _empty_novelty_comparison()}
    if not papers:
        return {"query": queries[0], "queries": queries, "search_status": "NO_RESULTS",
                "search_records": search_records, "related_works": [],
                "evidence_status": "INSUFFICIENT", "paper_assessments": [],
                "decision": "INSUFFICIENT_EVIDENCE", "similarity_score": 0.5,
                "comments": "多条定向查询没有返回可供机制比较的论文记录，不能据此判为重复。",
                "evidence_refs": [], "comparison": _empty_novelty_comparison()}
    assessor = getattr(planner, "assess_innovation_evidence", None)
    assessments = (assessor(brief, hypothesis, papers) if callable(assessor) else
                   [{"paper_id": item.get("paper_id"), "relevance": "MEDIUM",
                     "reason": "兼容评审器未提供逐篇字段级证据，不能用于拒绝 Idea。",
                     "core_mechanism": None, "task_setting": None, "contribution": None,
                     "limitations": None, "full_text_needed": True} for item in papers])
    relevant = [item for item in assessments if item.get("relevance") in {"HIGH", "MEDIUM"}]
    missing_paper_ids = {item.get("paper_id") for item in relevant
                         if item.get("full_text_needed")
                         or not all(item.get(field) for field in
                                    ("core_mechanism", "task_setting", "contribution"))}
    assessment_by_id = {item.get("paper_id"): item for item in assessments}
    paper_positions = {paper.get("paper_id"): index for index, paper in enumerate(papers)}
    to_read = [paper for paper in papers if paper.get("paper_id") in missing_paper_ids]
    to_read.sort(key=lambda paper: (
        -{"HIGH": 2, "MEDIUM": 1}.get(
            assessment_by_id.get(paper.get("paper_id"), {}).get("relevance"), 0,
        ),
        -int(bool(assessment_by_id.get(paper.get("paper_id"), {}).get("full_text_needed"))),
        paper_positions.get(paper.get("paper_id"), len(papers)),
    ))
    to_read = to_read[:2]
    deep_reader = getattr(protocol, "deep_read_related_works", None)
    fulltext_records = []
    if to_read and callable(deep_reader):
        fulltext_records = deep_reader(to_read, limit=2)
        for fulltext in fulltext_records:
            assessment = next((item for item in assessments if item.get("paper_id") == fulltext.get("paper_id")), None)
            if assessment is None:
                continue
            assessment["deep_read_status"] = fulltext.get("deep_read_status", "unavailable")
            fields = fulltext.get("full_text_fields", {})
            for name, target in (("methods", "core_mechanism"), ("datasets", "task_setting"),
                                 ("experimental_design", "task_setting"),
                                 ("reported_results", "contribution"), ("limitations", "limitations")):
                extracted = fields.get(name, [])
                if extracted and not assessment.get(target):
                    fact = extracted[0]
                    assessment[target] = {"value": fact["value"], "quote": fact["quote"],
                                          "source": "full_text", "quote_verified": True,
                                          **({"locator": fact["locator"]} if fact.get("locator") else {})}
    full_text_assessor = getattr(planner, "assess_innovation_full_text", None)
    if fulltext_records and callable(full_text_assessor):
        for item in full_text_assessor(brief, hypothesis, fulltext_records):
            assessment = next((row for row in assessments if row.get("paper_id") == item.get("paper_id")), None)
            if assessment is not None:
                for field in ("core_mechanism", "task_setting", "contribution", "limitations"):
                    if item.get(field) and not assessment.get(field):
                        assessment[field] = item[field]
    relevant = [item for item in assessments if item.get("relevance") in {"HIGH", "MEDIUM"}]
    comparison_ready = [item for item in relevant if all(item.get(field) for field in
                        ("core_mechanism", "task_setting", "contribution"))]
    evidence_status = "SUFFICIENT" if comparison_ready else "INSUFFICIENT"
    references_by_id = {item.get("paper_id"): item for item in papers}
    for assessment in assessments:
        paper = references_by_id.get(assessment.get("paper_id"), {})
        assessment.update({key: paper.get(key) for key in ("title", "year", "venue")})
        if paper.get("source_evidence_id"):
            assessment["source_evidence_id"] = paper["source_evidence_id"]
    if evidence_status == "INSUFFICIENT":
        return {"query": queries[0], "queries": queries, "search_status": "FOUND",
                "search_records": search_records, "related_works": papers[:4],
                "evidence_status": evidence_status, "paper_assessments": assessments,
                "decision": "INSUFFICIENT_EVIDENCE", "similarity_score": 0.5,
                "comments": "相关论文已初筛，但机制、任务设定或贡献缺少可核验的摘要/全文引文；补充全文证据前不能裁定重复。",
                "evidence_refs": [], "comparison": _empty_novelty_comparison()}
    reviewable_ids = {item["paper_id"] for item in relevant}
    reviewable_papers = [paper for paper in papers if paper.get("paper_id") in reviewable_ids]
    review = planner.review_innovation_novelty(
        brief, hypothesis, reviewable_papers, evidence, synthesis, iteration,
        queries=queries, paper_assessments=relevant, evidence_status=evidence_status,
    )
    return {"query": queries[0], "queries": queries, "search_status": "FOUND",
            "search_records": search_records, "related_works": papers[:4], **review,
            "evidence_status": evidence_status, "paper_assessments": assessments}


def _attach_prior_full_text(papers: list[dict], evidence: Iterable[Mapping]) -> list[dict]:
    """将新检索命中的论文匹配到 LIT 已有的全文字段和稳定证据 ID。"""
    rows = list(evidence)
    by_doi = {str(row.get("doi")).casefold(): row for row in rows if row.get("doi")}
    by_title = {_title_identity(str(row.get("title") or "")): row for row in rows if row.get("title")}
    result = []
    for paper in papers:
        prior = by_doi.get(str(paper.get("doi")).casefold()) if paper.get("doi") else None
        prior = prior or by_title.get(_title_identity(str(paper.get("title") or "")))
        if prior and prior.get("fulltext_status") == "ok":
            paper = {**paper, "source_evidence_id": prior.get("paper_id") or prior.get("evidence_id"),
                     "verified_full_text_fields": _prior_novelty_fields(prior.get("fields", {}))}
        result.append(paper)
    return result


def _prior_novelty_fields(fields: Mapping) -> dict[str, list[dict]]:
    """把 LIT 的全文字段映射为新颖性审核所需的逐句证据。"""
    sources = {
        "core_mechanism": ("methods",),
        "task_setting": ("datasets", "experimental_design"),
        "contribution": ("reported_results",),
        "limitations": ("limitations",),
    }
    mapped = {}
    for target, source_fields in sources.items():
        facts = []
        for source in source_fields:
            for fact in fields.get(source, []):
                if (not isinstance(fact, Mapping) or fact.get("evidence_level") != "FULLTEXT_QUOTED"
                        or not isinstance(fact.get("value"), str)
                        or not isinstance(fact.get("quote"), str)
                        or not isinstance(fact.get("locator"), str)):
                    continue
                facts.append({"value": fact["value"], "quote": fact["quote"],
                              "locator": fact["locator"]})
        if facts:
            mapped[target] = facts
    return mapped


def _hypothesis_novelty_status(idea: Mapping) -> str:
    """将 Idea 审查状态映射到 Manager 使用的假设新颖性状态。"""
    reviews = idea.get("novelty_reviews", [])
    decision = reviews[-1].get("decision") if reviews else None
    if decision == "PASS" or decision == "ACCEPT":
        return "ACCEPTED"
    if decision == "PROVISIONAL_PASS" or (reviews and reviews[-1].get("candidate_status") == "PROVISIONAL_PASS"):
        return "PROVISIONAL"
    if decision == "REJECT" or idea.get("status") == "NOVELTY_REJECTED":
        return "REJECTED"
    return "PENDING"
