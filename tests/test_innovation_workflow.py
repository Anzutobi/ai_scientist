"""覆盖创新 Idea 的限次修订、数据筛选、冻结与恢复路径。"""
from __future__ import annotations

import hashlib
from pathlib import Path
import json
import os
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from scientist_core.contracts.loader import now_iso, read_json, sha256_file, validate_artifact, write_json_atomic
from scientist_core.research.budget import BudgetExhausted
from scientist_core.research.dataset_audit import (
    DataAnalysisError, load_innovation_dataset_audit, research_data_fit,
    prepare_innovation_dataset,
)
from scientist_core.research import claims as claim_lib
from scientist_core.research.innovation import (
    InnovationDiscoveryWorkflow, _attach_prior_full_text, _substantive_revision_fields,
)
from scientist_core.research.execution import SupervisorAdapter
from scientist_core.research.manager import ExperimentManager
from scientist_core.research.models import ResearchBrief
from scientist_core.research.planner import PlannerError, ResearchPlanner
from scientist_core.research.protocol_management import digest
from scientist_core.research.resources import GENERATED, prepare_resources
from scientist_core.research.intent import INNOVATION, select_research_mode
from scientist_core.stages.base import StageContext
from scientist_core.stages.research_plan import ResearchPlanStage
from scientist_core.contracts.loader import write_jsonl_atomic
import time
from tests.test_research_planner import hypothesis, optimization_cards


def innovative_hypothesis(identifier: str) -> dict:
    """构造带公开候选来源和通用执行协议的创新 Idea。"""
    idea = hypothesis(identifier)
    idea.update(
        candidate_experiment_id=GENERATED,
        dataset_candidates=["demo.dataset"],
        baseline_candidates=["baseline"],
        method_candidates=["candidate"],
        metric_candidates=["accuracy"],
        generated_plan={
            "task_type": "classification",
            "dataset": {
                "ref": "demo.dataset", "source": "discover:public", "format": "csv", "target": "label",
            },
            "metrics": {"accuracy": {"recipe": "accuracy", "direction": "maximize"}},
        },
    )
    return idea


class NoveltySearch:
    """为不同 Idea 返回固定且可审计的相近论文检索结果。"""

    def __init__(self):
        self.calls = []

    def search_related_works(self, query):
        self.calls.append(query)
        return ({"status": "FOUND", "query": query},
                [{"paper_id": "R1", "title": "Related result", "source_url": "https://example.org/paper",
                  "abstract": "A relevant limitation."}])


class ScriptedPlanner:
    """以可重复返回值驱动创新工作流的科学裁决边界。"""

    def __init__(self, *, no_sources=False, revise_all=False):
        self.no_sources = no_sources
        self.revise_all = revise_all
        self.reviews = {}
        self.revisions = {}
        self.selections = 0

    def plan_innovation_search_queries(self, brief, hypothesis, *, supplementary=False):
        return [f"{hypothesis['hypothesis_id']} mechanism literature",
                f"{hypothesis['hypothesis_id']} target task literature",
                f"{hypothesis['hypothesis_id']} closest method literature"]

    def assess_innovation_evidence(self, brief, hypothesis, papers):
        return [{"paper_id": paper["paper_id"], "relevance": "HIGH",
                 "reason": "The result covers a related method and setting.",
                 "core_mechanism": {"value": "Related mechanism", "quote": paper["abstract"],
                                    "source": "abstract", "quote_verified": True},
                 "task_setting": {"value": "Small sample classification", "quote": paper["abstract"],
                                  "source": "abstract", "quote_verified": True},
                 "contribution": {"value": "A documented contribution", "quote": paper["abstract"],
                                  "source": "abstract", "quote_verified": True},
                 "limitations": None, "full_text_needed": False} for paper in papers]

    def plan_innovation_search_queries(self, brief, hypothesis, *, supplementary=False):
        suffix = "supplement" if supplementary else "initial"
        return [f"{hypothesis['hypothesis_id']} mechanism {suffix}",
                f"{hypothesis['hypothesis_id']} task setting {suffix}",
                f"{hypothesis['hypothesis_id']} closest method {suffix}"]

    def assess_innovation_evidence(self, brief, hypothesis, papers):
        return [{"paper_id": paper["paper_id"], "relevance": "HIGH",
                 "reason": "The work studies an adjacent method and setting.",
                 "core_mechanism": {"value": "Related mechanism", "quote": paper["abstract"],
                                    "source": "abstract", "quote_verified": True},
                 "task_setting": {"value": "Small sample classification", "quote": paper["abstract"],
                                  "source": "abstract", "quote_verified": True},
                 "contribution": {"value": "A reported contribution", "quote": paper["abstract"],
                                  "source": "abstract", "quote_verified": True},
                 "limitations": None, "full_text_needed": False} for paper in papers]

    def review_innovation_novelty(self, brief, hypothesis, references, evidence, synthesis, iteration,
                                  *, queries=(), paper_assessments=(), evidence_status="INSUFFICIENT"):
        self.reviews[hypothesis["hypothesis_id"]] = self.reviews.get(hypothesis["hypothesis_id"], 0) + 1
        if self.revise_all or hypothesis["hypothesis_id"] == "H1" and iteration == 1:
            decision = "REVISE"
        elif hypothesis["hypothesis_id"] == "H3":
            decision = "REJECT"
        else:
            decision = "ACCEPT"
        if decision == "ACCEPT":
            decision = "PROVISIONAL_PASS"
        if decision == "ACCEPT":
            decision = "PROVISIONAL_PASS"
        return {"decision": decision, "similarity_score": 0.25,
                "comments": "相近研究的条件范围仍有可检验空白。",
                "evidence_refs": ["R1"],
                "paper_assessments": list(paper_assessments),
                "comparison": {"closest_work": ["R1"], "mechanism_overlap": "机制存在可定位的部分重叠。",
                               "problem_solved": "已有工作研究相邻问题。", "research_gap": "当前设置仍有空白。",
                               "difference_is_only_combination": False, "no_meaningful_gap": False,
                               "distinguishing_experiment": "对比已登记的机制和预测。",
                               "reasoning": "当前证据显示部分重叠但保留了可检验差异。"}}

    def revise_innovation_idea(self, brief, hypothesis, review, references):
        self.revisions[hypothesis["hypothesis_id"]] = self.revisions.get(hypothesis["hypothesis_id"], 0) + 1
        mechanisms = (
            "Select pseudo-labeled minority samples by calibrated prediction uncertainty and fold-local reliability.",
            "Measure minority feature-selection stability across resampled training folds and constrain unstable features.",
        )
        mechanism = mechanisms[(self.revisions[hypothesis["hypothesis_id"]] - 1) % len(mechanisms)]
        return {**hypothesis,
                "claim": f"Test whether {mechanism} improves minority generalization in {hypothesis['hypothesis_id']}.",
                "mechanism": mechanism,
                "predictions": [f"The registered minority metric improves when {mechanism}"]}

    def assess_innovation_feasibility(self, brief, hypothesis):
        score = 0.9 if hypothesis["hypothesis_id"] == "H1" else 0.8
        return {"decision": "FEASIBLE", "score": score, "reason": "CPU protocol and current task budget suffice.",
                "expected_cost": {"wall_minutes": 5.0, "api_cost_usd": 0.05}}

    def select_innovation_idea(self, hypotheses, sources, budget, *, brief=None):
        self.selections += 1
        selected = "H2" if "H2" in sources else next(iter(sources))
        available = [item for item in sources[selected] if item["status"] == "AVAILABLE"]
        source_id = available[-1]["source_id"]
        return {"recommended_hypothesis_id": selected, "reason": "H2 has the best available evidence and data.",
                "selected_dataset_source_id": source_id,
                "risks": ["A broader literature search may reveal more work."], "evidence_refs": []}


def source_resolver(no_sources=False):
    """模拟无下载的来源 HEAD 检查，只返回来源状态。"""
    def resolve(idea):
        """模拟一个 Idea 的 HEAD 来源验证结果。"""
        available = not no_sources and idea["hypothesis_id"] == "H2"
        primary = {
            "url": "https://huggingface.co/datasets/demo/data.csv",
            "source_id": hashlib.sha256(b"https://huggingface.co/datasets/demo/data.csv").hexdigest()[:16],
            "file_type": "csv", "size_bytes": 120, "status": "AVAILABLE" if available else "UNAVAILABLE",
            **({} if available else {"reason": "no public file"}),
        }
        if not available:
            return idea, [primary]
        alternate_url = "https://huggingface.co/datasets/demo/revision-2.csv"
        return idea, [primary, {**primary, "url": alternate_url,
                               "source_id": hashlib.sha256(alternate_url.encode("utf-8")).hexdigest()[:16],
                               "sha256": "e" * 64, "version": "b" * 40}]
    return resolve


class InnovationWorkflowTests(unittest.TestCase):
    def setUp(self):
        """创建隔离的研究目录和有引文的 Planner 输入。"""
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        (self.root / "plan").mkdir()
        self.task = {"budget": {"max_wall_minutes": 20, "max_cost_usd": 1}}
        self.state = {"run_id": "research-innovation-001", "created_at": now_iso()}
        self.brief = ResearchBrief("Can a constrained new method improve small-sample accuracy?",
                                   "machine-learning", self.task["budget"], {})
        self.evidence = [{"evidence_id": "EV_001", "claim": "A prior method has a documented limitation."}]
        self.synthesis = {"summary": "The literature leaves a bounded mechanism unclear.",
                          "research_gaps": ["The limited-sample setting."],
                          "unknowns": [], "evidence_refs": ["EV_001"]}

    def workflow(self, planner):
        """绑定测试中的可恢复状态机和检索替身。"""
        return InnovationDiscoveryWorkflow(self.root, self.state, self.task, self.brief, planner, NoveltySearch(),
                                           self.evidence, [], self.synthesis)

    def test_scored_cards_resume_after_expansion_and_try_backup_after_component_failure(self):
        """保留已展开的卡片和复审历史，再按分数选择后备方向。"""
        from scientist_core.analysis.service import DataAnalysisComponentError

        cards = [{**card, "evidence_refs": ["EV_001"]} for card in optimization_cards()]
        screening = {"assessments": [
            {"hypothesis_id": "H1", "decision": "ELIGIBLE", "score": 0.7, "reason": "Feasible backup path."},
            {"hypothesis_id": "H2", "decision": "ELIGIBLE", "score": 0.9, "reason": "Best available test."},
            {"hypothesis_id": "H3", "decision": "ELIGIBLE", "score": 0.8, "reason": "Second-ranked test."},
        ]}
        screen = Mock(return_value=screening)
        planner = ScriptedPlanner()

        def expand(card):
            identifier = card["hypothesis_id"]
            if identifier == "H3":
                raise PlannerError("完整候选经有限修订后仍违反契约")
            return {**innovative_hypothesis(identifier),
                    "research_question": card["research_problem"], "mechanism": card["proposed_mechanism"],
                    "predictions": [card["prediction"]], "falsification_criteria": [card["falsification"]],
                    "related_evidence_ids": card["evidence_refs"]}

        expansion = Mock(side_effect=expand)

        def discover(idea):
            return idea, source_resolver()({"hypothesis_id": "H2"})[1]

        def audit(idea):
            if idea["hypothesis_id"] == "H2":
                if first_attempt:
                    raise BudgetExhausted("研究时间预算已耗尽")
                raise DataAnalysisComponentError("数据审计组件暂时无法完成任务")
            return {"audit": {"directory": "H1/preflight/analysis/dataset_audit/dataset-audit-H1",
                              "task_id": "dataset-audit-H1", "record_sha256": "a" * 64,
                              "artifact_receipt_sha256": "b" * 64,
                              "feasibility": {"verdict": "SUITABLE", "reason": "Dataset supports the test."}}}

        sources = Mock(side_effect=discover)
        first_attempt = True
        workflow = self.workflow(planner)
        paused = workflow.run_cards(cards, screen, expansion, sources, audit)
        self.assertEqual(paused["status"], "BUDGET_PAUSED")
        self.assertEqual([call.args[0]["hypothesis_id"] for call in expansion.call_args_list], ["H2"])
        self.assertEqual(planner.reviews, {"H2": 1})
        first_attempt = False
        workflow = self.workflow(planner)
        result = workflow.run_cards(cards, screen, expansion, sources, audit)
        self.assertEqual(result["status"], "READY")
        self.assertEqual(result["recommendation"]["recommended_hypothesis_id"], "H1")
        self.assertEqual([item["hypothesis_id"] for item in result["hypotheses"]], ["H1"])
        self.assertEqual([call.args[0]["hypothesis_id"] for call in expansion.call_args_list], ["H2", "H3", "H1"])
        self.assertEqual([call.args[0]["hypothesis_id"] for call in sources.call_args_list], ["H2", "H1"])
        self.assertEqual(planner.reviews, {"H2": 1, "H1": 2})
        self.assertEqual(workflow.workflow["card_failures"]["H2"]["status"], "COMPONENT_PAUSED")
        self.assertEqual(workflow.workflow["card_failures"]["H3"]["status"], "EXPANSION_FAILED")
        screen.assert_called_once()
        self.assertEqual(self.workflow(planner).run_cards(cards, screen, expansion, sources, audit), result)
        self.assertEqual(expansion.call_count, 3)
        edited = [{**cards[0], "research_problem": cards[0]["research_problem"] + " 已更改"}, *cards[1:]]
        from scientist_core.contracts.loader import ContractError
        with self.assertRaisesRegex(ContractError, "Idea Card 池已改变"):
            self.workflow(planner).run_cards(edited, screen, expansion, sources, audit)

    def test_expansion_is_persisted_before_review_and_recovered_from_scientific_record(self):
        """科学审查阻塞时不丢完整假设；恢复时复用展开结果而不是重新调用 Planner。"""
        from scientist_core.research.scientific_protocol import DesignPending

        cards = [{**card, "evidence_refs": ["EV_001"]} for card in optimization_cards()]
        screening = {"assessments": [
            {"hypothesis_id": "H1", "decision": "BLOCKED", "score": 0.2, "reason": "Blocked."},
            {"hypothesis_id": "H2", "decision": "ELIGIBLE", "score": 0.9, "reason": "Eligible."},
            {"hypothesis_id": "H3", "decision": "BLOCKED", "score": 0.3, "reason": "Blocked."},
        ]}
        screen = Mock(return_value=screening)
        planner = ScriptedPlanner()
        reviewed = {"done": False}

        def expand(card):
            return {**innovative_hypothesis(card["hypothesis_id"]),
                    "research_question": card["research_problem"],
                    "mechanism": card["proposed_mechanism"],
                    "predictions": [card["prediction"]],
                    "falsification_criteria": [card["falsification"]],
                    "related_evidence_ids": card["evidence_refs"]}

        def review(hypothesis):
            if not reviewed["done"]:
                raise DesignPending("SCIENTIFIC_REVIEW", "仍有阻断问题。",
                                    "H2/protocols/scientific-v001.json")
            return {**hypothesis, "scientific_protocol_ref": {
                "path": "H2/protocols/scientific-v001.json", "version": 1,
                "record_sha256": "a" * 64, "draft_sha256": "b" * 64}}

        def source_probe(idea):
            return idea, source_resolver()(idea)[1]

        def audit(idea):
            return {"audit": {
                "directory": "analysis/dataset_audit/dataset-audit-H2",
                "task_id": "dataset-audit-H2", "record_sha256": "c" * 64,
                "artifact_receipt_sha256": "d" * 64,
                "feasibility": {"verdict": "SUITABLE", "reason": "Dataset supports the test."}}}

        first_expansion = Mock(side_effect=expand)
        first = self.workflow(planner).run_cards(
            cards, screen, first_expansion, Mock(side_effect=source_probe), audit, review_idea=review)
        self.assertEqual(first["status"], "SCIENTIFIC_REVIEW")
        workflow = self.workflow(planner)
        self.assertEqual([idea["idea_id"] for idea in workflow.workflow["ideas"]], ["H2"])
        self.assertTrue((self.root / "plan/hypothesis_pool.jsonl").is_file())
        self.assertEqual(first_expansion.call_count, 1)

        # 模拟旧检查点：假设只存在于科学审查记录中，workflow.ideas 为空。
        hypothesis = expand(next(card for card in cards if card["hypothesis_id"] == "H2"))
        workflow.workflow["ideas"] = []
        workflow._save()
        (self.root / "H2/protocols").mkdir(parents=True, exist_ok=True)
        write_json_atomic(self.root / "H2/protocols/scientific-v001.json",
                          {"context": {"hypothesis": hypothesis}})

        reviewed["done"] = True
        resumed_expansion = Mock(side_effect=AssertionError("不应重新展开已有科学审查的假设"))
        result = workflow.run_cards(
            cards, screen, resumed_expansion, Mock(side_effect=source_probe), audit, review_idea=review)
        self.assertEqual(result["status"], "READY")
        self.assertEqual(result["recommendation"]["recommended_hypothesis_id"], "H2")
        resumed_expansion.assert_not_called()

    def test_unexpected_review_error_for_one_idea_does_not_block_other_candidates(self):
        """单个候选的科学审查意外异常只隔离该候选，其余候选项继续并可选。"""
        class PassingPlanner(ScriptedPlanner):
            def review_innovation_novelty(self, brief, hypothesis, references, evidence, synthesis, iteration,
                                          *, queries=(), paper_assessments=(), evidence_status="INSUFFICIENT"):
                return {"decision": "PROVISIONAL_PASS", "similarity_score": 0.25,
                        "comments": "相近研究的条件范围仍有可检验空白。", "evidence_refs": ["R1"],
                        "paper_assessments": list(paper_assessments),
                        "comparison": {"closest_work": ["R1"],
                                       "mechanism_overlap": "机制存在可定位的部分重叠。",
                                       "problem_solved": "已有工作研究相邻问题。",
                                       "research_gap": "当前设置仍有空白。",
                                       "difference_is_only_combination": False,
                                       "no_meaningful_gap": False,
                                       "distinguishing_experiment": "对比已登记的机制和预测。",
                                       "reasoning": "当前证据显示部分重叠但保留了可检验差异。"}}

        cards = [{**card, "evidence_refs": ["EV_001"]} for card in optimization_cards()]
        screening = {"assessments": [
            {"hypothesis_id": "H1", "decision": "BLOCKED", "score": 0.2, "reason": "Blocked."},
            {"hypothesis_id": "H2", "decision": "ELIGIBLE", "score": 0.9, "reason": "First."},
            {"hypothesis_id": "H3", "decision": "ELIGIBLE", "score": 0.8, "reason": "Backup."},
        ]}

        def expand(card):
            return {**innovative_hypothesis(card["hypothesis_id"]),
                    "research_question": card["research_problem"],
                    "mechanism": card["proposed_mechanism"],
                    "predictions": [card["prediction"]],
                    "falsification_criteria": [card["falsification"]],
                    "related_evidence_ids": card["evidence_refs"]}

        def review(hypothesis):
            if hypothesis["hypothesis_id"] == "H2":
                raise RuntimeError("模拟科学审查组件异常")
            return {**hypothesis, "scientific_protocol_ref": {
                "path": "H3/protocols/scientific-v001.json", "version": 1,
                "record_sha256": "a" * 64, "draft_sha256": "b" * 64}}

        def source_probe(idea):
            if idea["hypothesis_id"] == "H3":
                url = "https://huggingface.co/datasets/demo/h3.csv"
                return idea, [{
                    "url": url, "source_id": hashlib.sha256(url.encode("utf-8")).hexdigest()[:16],
                    "file_type": "csv", "status": "AVAILABLE", "size_bytes": 120,
                    "license": "cc0-1.0", "sha256": "e" * 64, "version": "b" * 40,
                }]
            return idea, source_resolver()(idea)[1]

        def audit(idea):
            return {"audit": {
                "directory": "analysis/dataset_audit/dataset-audit-H3",
                "task_id": "dataset-audit-H3", "record_sha256": "c" * 64,
                "artifact_receipt_sha256": "d" * 64,
                "feasibility": {"verdict": "SUITABLE", "reason": "Dataset supports the test."}}}

        workflow = self.workflow(PassingPlanner())
        result = workflow.run_cards(
            cards, Mock(return_value=screening), Mock(side_effect=expand),
            Mock(side_effect=source_probe), audit, review_idea=review,
        )
        self.assertEqual(result["status"], "READY")
        self.assertEqual(result["recommendation"]["recommended_hypothesis_id"], "H3")
        failure = workflow.workflow["card_failures"]["H2"]
        self.assertEqual(failure["status"], "COMPONENT_PAUSED")
        self.assertIn("RuntimeError", failure["reason"])
        self.assertIn("traceback", failure["diagnostics"])

    def test_expansion_failure_remains_expansion_failure_with_scientific_protocols_enabled(self):
        """新协议开关不应把普通假设展开失败误标为需要人工处理的组件暂停。"""
        self.state["scientific_protocol_version"] = 1
        cards = [{**card, "evidence_refs": ["EV_001"]} for card in optimization_cards()]
        screening = {"assessments": [
            {"hypothesis_id": "H1", "decision": "BLOCKED", "score": 0.2, "reason": "Blocked."},
            {"hypothesis_id": "H2", "decision": "ELIGIBLE", "score": 0.9, "reason": "Eligible."},
            {"hypothesis_id": "H3", "decision": "BLOCKED", "score": 0.3, "reason": "Blocked."},
        ]}
        planner = ScriptedPlanner()
        workflow = self.workflow(planner)
        workflow.run_cards(
            cards, Mock(return_value=screening),
            Mock(side_effect=PlannerError("候选假设未通过结构校验")),
            Mock(), Mock(),
        )
        self.assertEqual(workflow.workflow["card_failures"]["H2"]["status"], "EXPANSION_FAILED")

    def test_resume_revision_reuses_the_completed_novelty_screen(self):
        """预算中断发生在实质修订时，从已完成的新颖性审查恢复。"""
        planner = ScriptedPlanner()
        revise = planner.revise_innovation_idea
        planner.revise_innovation_idea = Mock(side_effect=BudgetExhausted("研究时间预算已耗尽"))
        hypotheses = [innovative_hypothesis(f"H{i}") for i in range(1, 4)]
        workflow = self.workflow(planner)
        with self.assertRaises(BudgetExhausted):
            workflow.run(hypotheses, source_resolver(no_sources=True), Mock())
        checkpoint = read_json(self.root / "plan/innovation_discovery.json")["ideas"][0]
        self.assertEqual(checkpoint["pending_novelty_review"]["decision"], "REVISE")
        planner.revise_innovation_idea = revise
        resumed = self.workflow(planner)
        resumed.run(hypotheses, source_resolver(no_sources=True), Mock())
        self.assertEqual(planner.reviews["H1"], 2)
        self.assertEqual(resumed.workflow["ideas"][0]["revision_count"], 1)
        self.assertNotIn("pending_novelty_review", resumed.workflow["ideas"][0])

    def test_source_fallback_reason_lists_candidate_failure_details(self):
        """数据源回退原因须保留候选编号、约束状态和具体解析失败。"""
        reason = InnovationDiscoveryWorkflow._source_failure_reason([
            {"idea_id": "H1", "hypothesis": {"feasibility": {
                "reason": "未找到可选数据源 · AMBIGUOUS：作用域不明确"}}},
            {"idea_id": "H2", "hypothesis": {"feasibility": {
                "reason": "未找到可选数据源 · AMBIGUOUS：作用域不明确"}},
             "dataset_sources": [{"status": "UNAVAILABLE", "reason": "PROBE_FAILED"}]},
        ])
        self.assertIn("可行创意均没有可访问且符合预算的数据源", reason)
        self.assertIn("H1/H2", reason)
        self.assertIn("作用域不明确", reason)
        self.assertIn("H2：PROBE_FAILED", reason)

    def test_feasible_idea_waits_for_budget_then_continues_data_discovery(self):
        """预算超出时保留可行性审查，追加额度后继续原有创意。"""
        planner = ScriptedPlanner()
        workflow = self.workflow(planner)
        items = [innovative_hypothesis(f"H{index}") for index in range(1, 4)]
        estimate = {"decision": "INFEASIBLE", "budget_only": True, "score": .8,
                    "reason": "执行能力符合要求，预计实验超过当前时间额度。",
                    "expected_cost": {"wall_minutes": 30, "api_cost_usd": .1}}
        with patch.object(planner, "assess_innovation_feasibility", side_effect=lambda *args: dict(estimate)):
            result = workflow.run(items, lambda _: self.fail("预算尚未获准"), lambda _: self.fail("预算尚未获准"))
        self.assertEqual(result["status"], "BUDGET_PAUSED")
        self.brief.budget["max_wall_minutes"] = 31
        class DiscoveryReached(Exception):
            pass
        def found(idea):
            raise DiscoveryReached(idea["hypothesis_id"])
        with self.assertRaises(DiscoveryReached):
            workflow.run(items, found, lambda _: self.fail("已经超出测试阶段"))

    def test_revise_feasibility_select_audit_and_resume_without_repeating_reviews(self):
        planner = ScriptedPlanner()
        workflow = self.workflow(planner)
        audit = {
            "audit": {"status": "APPROVED", "scope": "research",
                      "directory": "analysis/dataset_audit/dataset-audit-H2",
                      "task_id": "dataset-audit-H2", "record_sha256": "a" * 64,
                      "artifact_receipt_sha256": "b" * 64, "artifact_state": "APPROVED",
                      "hypothesis_id": "H2",
                      "feasibility": {"verdict": "SUITABLE", "reason": "Two classes and sufficient rows."}},
            "statistics": {"rows_checked": 40, "blockers": []},
            "resource": {"source": "https://huggingface.co/datasets/demo/data.csv"},
        }
        calls = []
        selected_url = "https://huggingface.co/datasets/demo/revision-2.csv"
        result = workflow.run(
            [innovative_hypothesis(f"H{index}") for index in range(1, 4)],
            source_resolver(),
            lambda idea: calls.append(idea["hypothesis_id"]) or
                         (audit if idea["generated_plan"]["dataset"]["source"] == selected_url
                          else self.fail("Planner's exact source ID was not frozen before download")),
        )
        self.assertEqual(result["status"], "READY")
        self.assertEqual([idea["hypothesis_id"] for idea in result["hypotheses"]], ["H1", "H2", "H3"])
        self.assertEqual(result["recommendation"]["recommended_hypothesis_id"], "H2")
        self.assertEqual(result["hypotheses"][1]["generated_plan"]["dataset"]["source"], selected_url)
        self.assertEqual(result["hypotheses"][1]["generated_plan"]["dataset"]["sha256"], "e" * 64)
        self.assertEqual(result["hypotheses"][1]["candidate_experiment_id"], GENERATED)
        self.assertEqual(result["hypotheses"][0]["candidate_experiment_id"], "unsupported")
        saved = read_json(self.root / "plan/innovation_discovery.json")
        self.assertEqual(saved["phase"], "READY")
        self.assertEqual(saved["ideas"][0]["revision_count"], 1)
        self.assertEqual(len(saved["ideas"][0]["novelty_reviews"]), 2)
        self.assertEqual(saved["ideas"][2]["status"], "NOVELTY_REJECTED")
        self.assertEqual(calls, ["H2"])
        validate_artifact("innovation_discovery", saved)

        resumed = self.workflow(planner).run(
            [innovative_hypothesis(f"H{index}") for index in range(1, 4)],
            lambda _: self.fail("a frozen source must not be rediscovered"),
            lambda _: self.fail("a ready audit must not run twice"),
        )
        self.assertEqual(resumed["status"], "READY")
        self.assertEqual(planner.selections, 1)
        self.assertEqual(planner.reviews, {"H1": 2, "H2": 1, "H3": 1})

    def test_failed_selected_audit_advances_to_another_eligible_idea(self):
        """首选资料审核退回后尝试下一候选，并保留各自的审核原因。"""
        workflow = self.workflow(ScriptedPlanner())
        calls = []
        def discover(idea):
            template = source_resolver()({"hypothesis_id": "H2"})[1]
            return idea, template

        def audit(idea):
            calls.append(idea["hypothesis_id"])
            if calls == ["H2"]:
                raise DataAnalysisError("当前候选缺少有效标签")
            return {"audit": {"directory": "analysis/dataset_audit/dataset-audit-H1",
                              "task_id": "dataset-audit-H1", "record_sha256": "a" * 64,
                              "artifact_receipt_sha256": "b" * 64,
                              "feasibility": {"verdict": "SUITABLE", "reason": "Labels support the pilot."}}}

        result = workflow.run([innovative_hypothesis(f"H{i}") for i in range(1, 5)], discover, audit)
        self.assertEqual(calls, ["H2", "H1"])
        self.assertEqual(result["recommendation"]["recommended_hypothesis_id"], "H1")
        self.assertEqual(result["hypotheses"][1]["candidate_experiment_id"], "unsupported")
        self.assertEqual(result["hypotheses"][3]["candidate_experiment_id"], GENERATED)
        self.assertEqual(workflow.workflow["ideas"][1]["audit_failure"], "当前候选缺少有效标签")

    def test_component_audit_failure_pauses_without_data_verdict(self):
        """审核组件连续失败时保留检查点，不把组件故障写成数据不可用。"""
        from scientist_core.analysis.service import DataAnalysisComponentError

        workflow = self.workflow(ScriptedPlanner())
        calls = []

        def failing(idea):
            calls.append(idea["hypothesis_id"])
            raise DataAnalysisComponentError("Isolated analysis execution failed: PermissionError")

        result = workflow.run([innovative_hypothesis(f"H{index}") for index in range(1, 4)],
                              source_resolver(), failing)
        self.assertEqual(result["status"], "COMPONENT_PAUSED")
        self.assertEqual(calls, ["H2", "H2"], "同一候选只做有界重试")
        saved = read_json(self.root / "plan/innovation_discovery.json")
        self.assertEqual(saved["phase"], "COMPONENT_PAUSED")
        self.assertIn("组件", saved["needs_human_reason"])
        self.assertEqual(saved["component_audit_attempts"]["H2"], 2)
        self.assertTrue(saved.get("selection"), "候选方向仍保留，不转知识综合")
        self.assertTrue(all(idea["status"] != "DATA_BLOCKED" for idea in saved["ideas"]))
        validate_artifact("innovation_discovery", saved)

        audit = {"audit": {"status": "APPROVED", "scope": "research",
                           "directory": "analysis/dataset_audit/dataset-audit-H2",
                           "task_id": "dataset-audit-H2", "record_sha256": "a" * 64,
                           "artifact_receipt_sha256": "b" * 64, "artifact_state": "APPROVED",
                           "hypothesis_id": "H2",
                           "feasibility": {"verdict": "SUITABLE", "reason": "Two classes and sufficient rows."}},
                 "statistics": {"rows_checked": 40, "blockers": []},
                 "resource": {"source": "https://huggingface.co/datasets/demo/data.csv"}}
        resumed = self.workflow(ScriptedPlanner()).run(
            [innovative_hypothesis(f"H{index}") for index in range(1, 4)],
            lambda _: self.fail("已选方向不应重新探测来源"),
            lambda idea: audit,
        )
        self.assertEqual(resumed["status"], "READY")
        self.assertEqual(read_json(self.root / "plan/innovation_discovery.json")["phase"], "READY")

    def test_exhausted_revision_cap_keeps_unresolved_ideas_as_provisional(self):
        """修订上限不被当成科学拒绝，候选带着证据不足状态继续筛选。"""
        planner = ScriptedPlanner(revise_all=True)
        audit = {
            "audit": {"status": "APPROVED", "scope": "research",
                      "directory": "analysis/dataset_audit/dataset-audit-H2",
                      "task_id": "dataset-audit-H2", "record_sha256": "a" * 64,
                      "artifact_receipt_sha256": "b" * 64, "artifact_state": "APPROVED",
                      "hypothesis_id": "H2",
                      "feasibility": {"verdict": "SUITABLE", "reason": "Data supports the pilot."}},
            "statistics": {"rows_checked": 40, "blockers": []},
            "resource": {"source": "https://huggingface.co/datasets/demo/data.csv"},
        }
        result = self.workflow(planner).run(
            [innovative_hypothesis(f"H{index}") for index in range(1, 4)],
            source_resolver(),
            lambda idea: audit if idea["hypothesis_id"] == "H2" else self.fail("only sourced H2 can be audited"),
        )
        self.assertEqual(result["status"], "READY")
        saved = read_json(self.root / "plan/innovation_discovery.json")
        self.assertEqual(saved["phase"], "READY")
        self.assertTrue(all(idea["status"] in {"PROVISIONAL_PASS", "FEASIBLE", "DATA_READY",
                                                "SOURCE_SEARCHED", "UNSELECTED", "SELECTED"}
                            for idea in saved["ideas"]))
        self.assertTrue(all(idea["status"] != "NOVELTY_REJECTED" for idea in saved["ideas"]))
        self.assertTrue(all(idea["revision_count"] == 2 for idea in saved["ideas"]))
        self.assertTrue(all(planner.reviews[idea] == 3 for idea in planner.reviews))

    def test_no_constraint_approved_fallback_stops_for_human_review(self):
        """候选兜底未找到任务约束合格项时停在 NEEDS_HUMAN，不启动数据审核。"""
        class PlannerWithoutFallback(ScriptedPlanner):
            def select_innovation_idea(self, hypotheses, sources, budget, *, brief=None):
                return {"recommended_hypothesis_id": None, "selected_dataset_source_id": None,
                        "reason": "No fallback candidate passed the task-constraint checks.",
                        "selection_source": "score_fallback", "fallback_reason": "invalid IDs twice",
                        "selected_idea_id": None, "task_constraint_check": "failed", "risks": []}

        workflow = self.workflow(PlannerWithoutFallback())
        result = workflow.run(
            [innovative_hypothesis(f"H{index}") for index in range(1, 4)],
            source_resolver(),
            lambda _: self.fail("a human decision is required before data audit"),
        )
        saved = read_json(self.root / "plan/innovation_discovery.json")
        self.assertEqual(result["status"], "NEEDS_HUMAN")
        self.assertEqual(saved["phase"], "NEEDS_HUMAN")
        self.assertIn("task-constraint checks", saved["needs_human_reason"])
        self.assertNotIn("selection", saved)

    def test_innovation_selection_provenance_is_kept_in_workflow_record(self):
        """有约束通过的兜底方向在结构化筛查记录中保留来源和原因。"""
        class FallbackPlanner(ScriptedPlanner):
            def select_innovation_idea(self, hypotheses, sources, budget, *, brief=None):
                result = super().select_innovation_idea(hypotheses, sources, budget, brief=brief)
                return {**result, "selection_source": "score_fallback",
                        "fallback_reason": "Planner returned invalid Idea ID twice",
                        "selected_idea_id": result["recommended_hypothesis_id"],
                        "task_constraint_check": "passed"}

        audit = {
            "audit": {"status": "APPROVED", "scope": "research",
                      "directory": "analysis/dataset_audit/dataset-audit-H2",
                      "task_id": "dataset-audit-H2", "record_sha256": "a" * 64,
                      "artifact_receipt_sha256": "b" * 64, "artifact_state": "APPROVED",
                      "hypothesis_id": "H2",
                      "feasibility": {"verdict": "SUITABLE", "reason": "Labels and fields support a bounded pilot."}},
            "statistics": {"rows_checked": 40, "blockers": []},
            "resource": {"source": "https://huggingface.co/datasets/demo/data.csv"},
        }
        workflow = self.workflow(FallbackPlanner())
        result = workflow.run(
            [innovative_hypothesis(f"H{index}") for index in range(1, 4)], source_resolver(),
            lambda _: audit,
        )
        saved = read_json(self.root / "plan/innovation_discovery.json")
        self.assertEqual(result["status"], "READY")
        self.assertEqual(saved["selection"]["selection_source"], "score_fallback")
        self.assertEqual(saved["selection"]["selected_idea_id"], "H2")
        self.assertEqual(saved["selection"]["task_constraint_check"], "passed")
        self.assertEqual(saved["selection"]["fallback_reason"], "Planner returned invalid Idea ID twice")

    def test_h1_to_h4_historical_ideas_are_rechecked_against_their_papers(self):
        """用保存的 H1–H4 文本与 LIT 引文回归检查误拒、全文门槛和保留不确定性。"""
        historical_specs = [
            ("H1", "A contrastive anchor-based oversampling method with uncertainty-aware anchor selection and a small-sample regularization term improves minority class recognition and generalization stability in small tabular medical data compared to standard SMOTE and existing anchor-based oversampling.",
             "Select minority anchors based on predictive uncertainty from a Bayesian logistic regression model, then generate synthetic samples using a contrastive loss that pulls generated samples toward minority anchors and pushes them away from majority anchors, with an additional regularization term penalizing samples that fall outside the estimated minority manifold to prevent overfitting in few-shot settings.",
             "ev-005", "Anchor-based oversampling for imbalanced tabular data via contrastive and adversarial learning",
             "This study presents a framework based on boundary anchor samples to tackle the imbalance learning challenge. First, we select and use anchor samples to train a multilayer perceptron. We define a new generator loss function based on reprocessed anchor samples and contrastive learning."),
            ("H2", "A self-training approach with class-balanced pseudo-label selection and uncertainty-aware threshold scheduling improves minority recognition and generalization stability on small medical tabular data compared to supervised learning and standard self-training.",
             "Train an initial classifier on labeled data, then add high-confidence pseudo-labels selected with class-balanced thresholds. For each split, draw the unlabeled pool from the training fold and keep held-out evaluation samples outside pseudo-label training.",
             "ev-014", "Weakly-supervised Generative Adversarial Networks for medical image classification",
             "First, we combine with MixMatch to generate pseudo labels for the fake images and unlabeled images to do the classification. The experimental results on four medical image datasets show that WSGAN can obtain relatively high learning performance by using few labeled and unlabeled data."),
            ("H3", "A stability selection variant with class-specific weights and a minority-class-focused base selector improves minority recognition and reduces overfitting in small medical tabular data.",
             "Apply weighted stability selection where bootstrap samples use class-specific weights, then use a balanced-accuracy-focused selector to retain features consistently important for minority discrimination.",
             "ev-002", "AutoML-Med: A Framework for Automated Machine Learning in Medical Tabular Data",
             "This paper introduces AutoML-Med, an Automated Machine Learning tool specifically designed to address class imbalance and small sample counts, identifying combinations of preprocessing techniques and predictive models."),
            ("H4", "A soft-voting ensemble with class weighting and a diversity-aware weighting scheme improves minority-class recognition and generalization stability on small medical tabular data.",
             "Combine diverse classifiers using soft voting and class weights. Optimize ensemble weights using classifier diversity and individual balanced accuracy.",
             "ev-003", "Uncertainty estimation for classification and risk prediction on medical tabular data",
             "This work advances uncertainty estimation for classification and risk prediction on medical tabular data. It observes that ensembles and related techniques perform poorly at detecting out-of-domain examples."),
        ]
        ideas = []
        search_rows = {}
        evidence_rows = []
        for identifier, claim, mechanism, evidence_id, title, abstract in historical_specs:
            idea = innovative_hypothesis(identifier)
            idea.update(
                research_question=self.brief.research_question,
                target_phenomenon="Minority recognition and generalization stability in small medical tabular data.",
                claim=claim,
                mechanism=mechanism,
                novelty_gap=f"The cited work {evidence_id} may leave a mechanism-level question unresolved.",
                related_evidence_ids=[evidence_id],
            )
            if identifier == "H2":
                unsafe = {**idea, "mechanism": (
                    "Iteratively add unlabeled or held-out samples with high-confidence pseudo-labels "
                    "to the training set."
                )}
                with self.assertRaisesRegex(PlannerError, "数据泄漏"):
                    ResearchPlanner._validate_hypothesis(unsafe, {evidence_id}, self.brief)
                ResearchPlanner._validate_hypothesis(idea, {evidence_id}, self.brief)
            ideas.append(idea)
            search_rows[identifier] = {
                "paper_id": f"review-{identifier}", "title": title,
                "source_url": f"https://fixture.invalid/{identifier}", "abstract": abstract,
                "source": "historical-run-fixture",
            }
            evidence_rows.append({"evidence_id": evidence_id, "paper_id": evidence_id,
                                  "title": title, "quote": abstract})

        anchor_method_quote = "This study presents a framework based on boundary anchor samples to tackle the imbalance learning challenge."
        anchor_dataset_quote = "Our experiments on 16 real-world imbalanced datasets illustrate that Anch-SCGAN outperforms the renowned methods in imbalanced learning."
        ensemble_method_quote = "We used this method as an intuitive simple counterpart to the deep ensemble, in order to investigate the influence and added value of model flexibility."
        ensemble_design_quote = "We devised a number of scenarios to simulate clinically-relevant situations and evaluated the uncertainty estimate empirically."
        enrichment_rows = [
            {"paper_id": "title:anchorbasedoversamplingforimbalancedtabulardataviacontrastiveandadversariallearning",
             "title": historical_specs[0][4], "fulltext_status": "ok", "fields": {
                 "methods": [{"value": "Anchor-based oversampling", "quote": anchor_method_quote,
                              "locator": "section:Abstract", "evidence_level": "FULLTEXT_QUOTED"}],
                 "datasets": [{"value": "Sixteen real-world imbalanced datasets", "quote": anchor_dataset_quote,
                               "locator": "section:Abstract", "evidence_level": "FULLTEXT_QUOTED"}],
                 "reported_results": [{"value": "Anch-SCGAN outperforms renowned methods", "quote": anchor_dataset_quote,
                                       "locator": "section:Abstract", "evidence_level": "FULLTEXT_QUOTED"}],
             }},
            {"paper_id": "title:uncertaintyestimationforclassificationandriskpredictiononmedicaltabulardata",
             "title": historical_specs[3][4], "fulltext_status": "ok", "fields": {
                 "methods": [{"value": "Bootstrapped logistic regression", "quote": ensemble_method_quote,
                              "locator": "section:Method", "evidence_level": "FULLTEXT_QUOTED"}],
                 "experimental_design": [{"value": "Clinically relevant uncertainty scenarios", "quote": ensemble_design_quote,
                                          "locator": "section:Evaluation methods", "evidence_level": "FULLTEXT_QUOTED"}],
             }},
            {"paper_id": "title:automlmedaframeworkforautomatedmachinelearninginmedicaltabulardata",
             "title": historical_specs[2][4], "fulltext_status": "partial", "fields": {}},
        ]

        class Search:
            def __init__(self):
                self.queries = []
                self.deep_read_requests = []

            def search_related_works(self, query):
                self.queries.append(query)
                identifier = query.split()[0]
                return ({"status": "FOUND", "query": query}, [dict(search_rows[identifier])])

            def deep_read_related_works(self, papers, *, limit=2):
                self.deep_read_requests.extend(paper["paper_id"] for paper in papers[:limit])
                results = []
                for paper in papers[:limit]:
                    if paper["paper_id"] == "review-H3":
                        results.append({"paper_id": paper["paper_id"], "deep_read_status": "unavailable",
                                        "full_text_sections": [], "full_text_fields": {}})
                    elif paper["paper_id"] == "review-H1":
                        results.append({"paper_id": paper["paper_id"], "deep_read_status": "ok",
                                        "full_text_sections": [{"name": "Abstract", "text": paper["abstract"]}],
                                        "full_text_fields": {
                                            "methods": [{"value": "Anchor-based oversampling",
                                                          "quote": anchor_method_quote,
                                                          "locator": "section:Abstract",
                                                          "evidence_level": "FULLTEXT_QUOTED"}],
                                            "datasets": [{"value": "Sixteen real-world imbalanced datasets",
                                                          "quote": anchor_dataset_quote,
                                                          "locator": "section:Abstract",
                                                          "evidence_level": "FULLTEXT_QUOTED"}],
                                            "reported_results": [{"value": "Anch-SCGAN outperforms renowned methods",
                                                                  "quote": anchor_dataset_quote,
                                                                  "locator": "section:Abstract",
                                                                  "evidence_level": "FULLTEXT_QUOTED"}],
                                        }})
                    else:
                        results.append({"paper_id": paper["paper_id"], "deep_read_status": "ok",
                                        "full_text_sections": [{"name": "Method", "text": ensemble_method_quote}],
                                        "full_text_fields": {
                                            "methods": [{"value": "Bootstrapped logistic regression",
                                                          "quote": ensemble_method_quote,
                                                          "locator": "section:Method",
                                                          "evidence_level": "FULLTEXT_QUOTED"}],
                                            "experimental_design": [{"value": "Clinically relevant uncertainty scenarios",
                                                                     "quote": ensemble_design_quote,
                                                                     "locator": "section:Evaluation methods",
                                                                     "evidence_level": "FULLTEXT_QUOTED"}],
                                        }})
                return results

        class NoveltyPlanner(ScriptedPlanner):
            def __init__(self):
                super().__init__()
                self.planned_queries = {}
                self.reviewed = []

            def plan_innovation_search_queries(self, brief, idea, *, supplementary=False):
                identifier = idea["hypothesis_id"]
                queries = [f"{identifier} {idea['research_question']}",
                           f"{identifier} {idea['mechanism'][:70]}",
                           f"{identifier} closest related method"]
                if supplementary:
                    queries = [f"{query} supplementary" for query in queries]
                self.planned_queries.setdefault(identifier, []).append(queries)
                return queries

            def assess_innovation_evidence(self, brief, idea, papers):
                identifier = idea["hypothesis_id"]
                rows = []
                for paper in papers:
                    abstract = paper["abstract"]
                    verified = paper.get("verified_full_text_fields", {})
                    if identifier == "H1":
                        source_mechanism = verified["core_mechanism"][0]
                        mechanism = {**source_mechanism, "source": "full_text", "quote_verified": True}
                        task_quote = "boundary anchor samples"
                        contribution_quote = "contrastive learning"
                        relevance, need_full_text = "HIGH", True
                    elif identifier == "H2":
                        mechanism = {"value": "MixMatch pseudo-labeling for unlabeled images",
                                     "quote": "generate pseudo labels for the fake images and unlabeled images",
                                     "source": "abstract", "quote_verified": True}
                        task_quote = "four medical image datasets"
                        contribution_quote = "few labeled and unlabeled data"
                        relevance, need_full_text = "MEDIUM", False
                    elif identifier == "H3":
                        mechanism = None
                        task_quote = "medical tabular data"
                        contribution_quote = "optimal combination of preprocessing techniques and predictive models"
                        relevance, need_full_text = "MEDIUM", True
                    else:
                        source_mechanism = verified["core_mechanism"][0]
                        mechanism = {**source_mechanism, "source": "full_text", "quote_verified": True}
                        source_task = verified["task_setting"][0]
                        task_quote = source_task["quote"]
                        contribution_quote = "ensembles and related techniques perform poorly when it comes to detecting out-of-domain examples"
                        relevance, need_full_text = "MEDIUM", True
                    def abstract_fact(value, quote):
                        return {"value": value, "quote": quote, "source": "abstract",
                                "quote_verified": True}
                    rows.append({
                        "paper_id": paper["paper_id"], "relevance": relevance,
                        "reason": "The source is compared with the candidate's mechanism and task setting.",
                        "core_mechanism": (mechanism if mechanism is None or "quote_verified" in mechanism
                                           else {**mechanism, "source": "full_text", "quote_verified": True}),
                        "task_setting": ({**verified["task_setting"][0], "source": "full_text",
                                          "quote_verified": True} if identifier in {"H1", "H4"}
                                         else abstract_fact("Medical image datasets" if identifier == "H2"
                                                            else "Medical tabular data", task_quote)),
                        "contribution": abstract_fact("Reported contribution", contribution_quote),
                        "limitations": None, "full_text_needed": need_full_text,
                    })
                return rows

            def review_innovation_novelty(self, brief, idea, references, evidence, synthesis, iteration,
                                          *, queries=(), paper_assessments=(), evidence_status="INSUFFICIENT"):
                identifier = idea["hypothesis_id"]
                self.reviewed.append((identifier, iteration, list(queries)))
                if identifier == "H1" and iteration == 1:
                    decision, comments = "REVISE", "Anchor-based contrastive generation overlaps, while the added selection question needs a clearer test."
                elif identifier == "H1":
                    decision, comments = "PASS", "The revised question tests an evidence-grounded mechanism distinction."
                elif identifier == "H2" and iteration == 1:
                    decision, comments = "INSUFFICIENT_EVIDENCE", "The image-domain abstract does not resolve the tabular threshold mechanism."
                elif identifier == "H2":
                    decision, comments = "PROVISIONAL_PASS", "No retrieved work directly covers fold-local class-balanced thresholds for this setting."
                elif identifier == "H4":
                    decision, comments = "PROVISIONAL_PASS", "The closest work studies ensemble uncertainty, not diversity-aware weights."
                else:
                    raise AssertionError("H3 must remain unreviewed while its mechanism evidence is incomplete")
                closest = [f"review-{identifier}"]
                return {"decision": decision, "similarity_score": 0.45,
                        "comments": comments, "evidence_refs": closest,
                        "comparison": {"closest_work": closest,
                                       "mechanism_overlap": "The work shares the broad task but differs in the specified mechanism.",
                                       "problem_solved": "The cited work addresses its reported task.",
                                       "research_gap": "No cited quote establishes the candidate mechanism as already covered.",
                                       "difference_is_only_combination": False,
                                       "no_meaningful_gap": False,
                                       "distinguishing_experiment": "Compare the proposed mechanism with the cited approach under the same folds.",
                                       "reasoning": "The decision follows quoted mechanism and task evidence."}}

            def revise_innovation_idea(self, brief, idea, review, references):
                return {**idea,
                        "research_question": "How does minority anchor stability across training subsets relate to recall?",
                        "target_phenomenon": "Minority-anchor stability across training subsets.",
                        "claim": "Minority-anchor stability across training subsets predicts recall.",
                        "mechanism": "Estimate anchor selection stability within each training fold and test its relation to minority recall.",
                        "novelty_gap": "The cited anchor method does not report how uncertainty-selected anchors vary across training subsets.",
                        "predictions": ["More stable uncertainty-selected anchors predict higher minority recall."],
                        "falsification_criteria": ["Anchor stability does not predict recall across held-out folds."]}

        planner = NoveltyPlanner()
        workflow = self.workflow(planner)
        workflow.evidence = [*evidence_rows, *enrichment_rows]
        workflow.enrichment = enrichment_rows
        workflow.workflow["ideas"] = [workflow._idea(item) for item in ideas]
        search = Search()
        workflow.protocol = search
        self.assertIsNone(workflow._review_ideas(workflow.workflow["ideas"]))
        states = {item["idea_id"]: item for item in workflow.workflow["ideas"]}
        self.assertEqual(states["H1"]["status"], "PASS")
        self.assertEqual(states["H1"]["revision_count"], 1)
        self.assertIn("research_question", states["H1"]["novelty_reviews"][0]["changed_elements"])
        self.assertIn("novelty_gap", states["H1"]["novelty_reviews"][0]["changed_elements"])
        revision_diff = states["H1"]["novelty_reviews"][0]["revision_diff"]
        self.assertEqual(revision_diff["research_question"]["before"], self.brief.research_question)
        self.assertIn("minority anchor stability", revision_diff["research_question"]["after"].lower())
        self.assertIn("novelty_gap", revision_diff)
        self.assertNotEqual(planner.planned_queries["H1"][0], planner.planned_queries["H1"][1])
        self.assertIn("minority anchor stability", " ".join(planner.planned_queries["H1"][1]).lower())
        self.assertEqual(states["H2"]["status"], "PROVISIONAL_PASS")
        self.assertTrue(states["H2"]["novelty_reviews"][0]["supplementary_search"])
        self.assertEqual(states["H3"]["status"], "PROVISIONAL_PASS")
        self.assertEqual(states["H3"]["novelty_reviews"][-1]["evidence_status"], "INSUFFICIENT")
        self.assertEqual(states["H4"]["status"], "PROVISIONAL_PASS")
        self.assertIn("review-H1", search.deep_read_requests)
        self.assertIn("review-H3", search.deep_read_requests)
        self.assertIn("review-H4", search.deep_read_requests)
        self.assertIn("H3", workflow.workflow["unresolved_idea_ids"])
        from scientist_core.stages.research_plan import _write_innovation_markdown

        report_path = self.root / "plan" / "innovation.md"
        _write_innovation_markdown(report_path, workflow.workflow)
        report = report_path.read_text(encoding="utf-8")
        self.assertIn("当前研究问题", report)
        self.assertIn("修订对比（research_question）", report)
        self.assertIn("Minority recognition and generalization stability", report)

    def test_no_search_hits_are_not_rejected_and_second_round_is_provisional(self):
        """初次与补充检索均无命中时保留不确定记录，不能伪装成重复拒绝。"""
        class EmptySearch:
            calls = 0

            def search_related_works(self, query):
                self.calls += 1
                return {"status": "NO_RESULTS", "query": query}, []

        planner = ScriptedPlanner()
        workflow = self.workflow(planner)
        search = EmptySearch()
        workflow.protocol = search
        workflow.workflow["ideas"] = [workflow._idea(innovative_hypothesis(f"H{i}")) for i in range(1, 4)]
        self.assertIsNone(workflow._review_ideas(workflow.workflow["ideas"]))
        self.assertEqual(search.calls, 18)
        self.assertTrue(all(idea["status"] == "PROVISIONAL_PASS" for idea in workflow.workflow["ideas"]))
        self.assertTrue(all(idea["novelty_reviews"][0]["decision"] == "INSUFFICIENT_EVIDENCE"
                            for idea in workflow.workflow["ideas"]))

    def test_revision_without_material_change_does_not_consume_revision_budget(self):
        """Planner 原样重复 Idea 时保留候选，不计一次实质修订。"""
        class NoMaterialRevisionPlanner(ScriptedPlanner):
            def revise_innovation_idea(self, brief, hypothesis, review, references):
                if hypothesis["hypothesis_id"] == "H1":
                    return dict(hypothesis)
                return super().revise_innovation_idea(brief, hypothesis, review, references)

        planner = NoMaterialRevisionPlanner()
        workflow = self.workflow(planner)
        workflow.workflow["ideas"] = [workflow._idea(innovative_hypothesis(f"H{i}")) for i in range(1, 4)]
        reason = workflow._review_ideas(workflow.workflow["ideas"])
        first = next(item for item in workflow.workflow["ideas"] if item["idea_id"] == "H1")
        self.assertIsNone(reason)
        self.assertIn("H1", workflow.workflow["unresolved_idea_ids"])
        self.assertEqual(first["revision_count"], 0)
        self.assertEqual(first["status"], "PROVISIONAL_PASS")
        self.assertEqual(first["novelty_reviews"][-1]["candidate_status"], "PROVISIONAL_PASS")
        self.assertEqual(first["novelty_reviews"][-1]["changed_elements"], [])

    def test_substantive_revision_tracks_question_and_evidence_gap(self):
        """研究问题或文献差异发生实质变化时记录对应的修订要素。"""
        before = {
            "research_question": "Does stability selection improve minority-class recall?",
            "target_phenomenon": "Minority recall under limited training data.",
            "mechanism": "Select features that persist across bootstrap samples.",
            "novelty_gap": "Prior work does not examine class-specific selection stability.",
            "predictions": ["Stable minority features improve recall."],
            "falsification_criteria": ["Recall does not improve on confirmation folds."],
        }
        after = {
            **before,
            "research_question": (
                "How does minority-discriminative feature stability across training subsets "
                "relate to recall?"
            ),
            "novelty_gap": (
                "The cited AutoML pipeline reports preprocessing search but no stability "
                "measurement for minority features."
            ),
        }
        changed = _substantive_revision_fields(before, after)
        self.assertIn("research_question", changed)
        self.assertIn("novelty_gap", changed)
        self.assertFalse(_substantive_revision_fields(before, dict(before)))

    def test_resume_migrates_old_idea_cards_to_the_focused_question(self):
        """旧检查点保留已完成的 Idea，同时补齐新版本的研究问题字段。"""
        old_workflow = self.workflow(ScriptedPlanner())
        old_workflow.workflow["ideas"] = [old_workflow._idea(innovative_hypothesis(f"H{index}"))
                                           for index in range(1, 4)]
        old_workflow.workflow["ideas"][0]["evidence_research_retries"] = 2
        old_workflow._save()
        saved = read_json(old_workflow.path)
        saved["source_sha256"] = digest({
            "research_id": self.state["run_id"], "task": self.task,
            "question": self.brief.research_question,
            "evidence": old_workflow.evidence, "paper_evidence": old_workflow.enrichment,
            "synthesis": old_workflow.synthesis,
        })
        for idea in saved["ideas"]:
            idea["hypothesis"].pop("research_question", None)
        write_json_atomic(old_workflow.path, saved)
        frame = {"research_question": "Does fold-local minority feature stability predict recall?"}

        resumed = InnovationDiscoveryWorkflow(
            self.root, self.state, self.task, self.brief, ScriptedPlanner(), NoveltySearch(),
            self.evidence, [], self.synthesis, innovation_frame=frame,
        )
        self.assertTrue(all(idea["hypothesis"]["research_question"] == frame["research_question"]
                            for idea in resumed.workflow["ideas"]))

    def test_lit_full_text_fields_are_reused_for_novelty_quotes(self):
        """把 LIT 的方法、数据和结果引文映射给新颖性逐篇审核。"""
        title = "Anchor-based oversampling for imbalanced tabular data"
        method_quote = "This study presents a framework based on boundary anchor samples."
        dataset_quote = "Our experiments use 16 real-world imbalanced datasets."
        result_quote = "Anch-SCGAN outperforms established methods in imbalanced learning."
        prior = {
            "paper_id": "title:anchorbasedoversampling",
            "title": title,
            "fulltext_status": "ok",
            "fields": {
                "methods": [{"value": "Anchor-based oversampling", "quote": method_quote,
                             "locator": "section:Abstract", "evidence_level": "FULLTEXT_QUOTED"}],
                "datasets": [{"value": "Imbalanced tabular datasets", "quote": dataset_quote,
                              "locator": "section:Abstract", "evidence_level": "FULLTEXT_QUOTED"}],
                "reported_results": [{"value": "Outperforms established methods", "quote": result_quote,
                                      "locator": "section:Abstract", "evidence_level": "FULLTEXT_QUOTED"}],
            },
        }
        paper = _attach_prior_full_text([{"paper_id": "review-H1", "title": title,
                                          "abstract": "Short abstract without the method details."}], [prior])[0]
        self.assertEqual(paper["source_evidence_id"], prior["paper_id"])
        self.assertIn("core_mechanism", paper["verified_full_text_fields"])
        response = {"paper_assessments": [{
            "paper_id": "review-H1", "relevance": "HIGH",
            "reason": "The work uses the same anchor-based mechanism.",
            "core_mechanism": {"value": "Anchor-based oversampling", "quote": method_quote,
                               "source": "full_text", "quote_verified": True},
            "task_setting": {"value": "Imbalanced tabular datasets", "quote": dataset_quote,
                             "source": "full_text", "quote_verified": True},
            "contribution": {"value": "Outperforms established methods", "quote": result_quote,
                             "source": "full_text", "quote_verified": True},
            "limitations": None, "full_text_needed": False,
        }]}
        assessment = ResearchPlanner(lambda _: response).assess_innovation_evidence(
            self.brief, innovative_hypothesis("H1"), [paper],
        )[0]
        self.assertTrue(assessment["core_mechanism"]["quote_verified"])
        self.assertEqual(assessment["core_mechanism"]["source"], "full_text")

    def test_manager_supplies_verified_audit_to_pilot_design(self):
        """Manager 在调用 Pilot 设计前复核并传入所选 Idea 的 DA Worker 统计。"""
        plan_dir = self.root / "plan"
        plan_dir.mkdir(exist_ok=True)
        write_json_atomic(plan_dir / "research_mode.json", {
            "mode": INNOVATION, "reason": "测试创新方向。", "source": "PLANNER",
        })
        idea = innovative_hypothesis("H1")
        idea["related_evidence_ids"] = ["EV_001"]
        planner = SimpleNamespace(design_pilot=Mock(
            side_effect=PlannerError("stop after validating design context"),
        ))
        manager = ExperimentManager(self.root, self.state, self.task, planner, object())
        manager.claim_contract = claim_lib.CLAIM_MODE_REQUIRED
        manager.claim_registry = claim_lib.build_registry(self.state["run_id"], [idea])
        manager._benchmark_evidence = lambda _: []
        tree = {"research_id": self.state["run_id"], "nodes": [{"node_type": "RESEARCH_ROOT"}],
                "budget": {"cells_used": 0}}
        bundle = {"statistics": {"rows_checked": 40, "blockers": []},
                  "audit": {"feasibility": {"verdict": "SUITABLE", "reason": "Labels are balanced."}},
                  "resource": {"source": "https://example.org/data.csv"}}
        with patch("scientist_core.research.manager.load_innovation_dataset_audit", return_value=bundle):
            with self.assertRaisesRegex(PlannerError, "stop after validating"):
                manager._reserve(tree, idea, "PILOT", None)
        planner.design_pilot.assert_called_once()
        self.assertEqual(planner.design_pilot.call_args.kwargs["dataset_audit"]["statistics"], bundle["statistics"])

    def test_mode_router_persists_innovation_discovery(self):
        """Planner 结构化路由结果写入任务快照并通过模式契约。"""
        decision = select_research_mode(
            self.root, self.brief,
            lambda _: {"mode": INNOVATION, "reason": "提出并审查新的研究机制。"},
        )
        self.assertEqual(decision["mode"], INNOVATION)
        validate_artifact("research_mode", decision)


class LocalAnalysisGateway:
    """在测试进程执行已登记的只读 CSV Skill，并模拟封存的 Supervisor 回执。"""

    def execute_analysis_action(self, action, *, workspace):
        """用受控子进程执行已登记的数据质量脚本。"""
        script = (Path(__file__).resolve().parents[1] / "src/da_worker/skills/dataset-quality/scripts/audit_dataset.py")
        result = subprocess.run(
            [sys.executable, str(script)], cwd=workspace, text=True, encoding="utf-8",
            input=json.dumps({"arguments": action["arguments"]}), capture_output=True, check=True, timeout=10,
        )
        return {"ok": True, "exit_code": 0, "stdout": result.stdout}

    def validate_analysis_artifacts(self, record, workspace):
        """写入与 DataAnalysisService 输出哈希匹配的 Supervisor 回执。"""
        audit_path = workspace / "supervisor/audit.jsonl"
        audit_path.parent.mkdir(parents=True, exist_ok=True)
        audit_path.write_text('{"kind":"ANALYSIS_ACTION_COMPLETED","ok":true}\n', encoding="utf-8")
        receipt = {
            "analysis_id": record["task_id"], "artifact_state": "APPROVED",
            "analysis_record_sha256": sha256_file(workspace / "analysis_record.json"),
            "source_sha256": record["source_sha256"], "audit_sha256": sha256_file(audit_path),
            "file_hashes": record["output_files"],
        }
        write_json_atomic(workspace / "supervisor/artifact_receipt.json", receipt)
        return receipt


class DatasetAuditFieldTests(unittest.TestCase):
    """验证声明特征名称与 CSV 表头的无歧义分隔符映射。"""

    def test_dataset_audit_resolves_underscores_to_csv_spaces(self):
        with TemporaryDirectory(prefix="audit-fields-") as temporary:
            root = Path(temporary)
            data_dir = root / "data"
            data_dir.mkdir()
            dataset = data_dir / "dataset"
            dataset.write_text(
                "id,diagnosis,concave points_mean,empty column\n"
                "1,M,0.1,\n2,B,0.2,\n3,M,0.3,\n4,B,0.4,\n"
                "5,M,0.5,\n6,B,0.6,\n7,M,0.7,\n8,B,0.8,\n"
                "9,M,0.9,\n10,B,1.0,\n11,M,1.1,\n12,B,1.2,\n",
                encoding="utf-8",
            )
            script = (Path(__file__).resolve().parents[1] /
                      "src/da_worker/skills/dataset-quality/scripts/audit_dataset.py")
            result = subprocess.run(
                [sys.executable, str(script)], cwd=root, text=True, encoding="utf-8",
                input=json.dumps({"arguments": {
                    "format": "csv", "target": "diagnosis", "task_type": "classification",
                    "features": ["concave_points_mean"], "path": "data/dataset",
                }}), capture_output=True, check=True, timeout=10,
            )
            stats = json.loads(result.stdout)
        self.assertEqual(stats["rows_checked"], 12)
        self.assertNotIn("数据缺少协议指定的输入特征", stats["blockers"])
        self.assertEqual(stats["possible_target_leakage"], [])


class DatasetReadinessPlanner:
    """以确定性 Planner 裁定测试数据是否适合 Pilot。"""

    def assess_innovation_dataset(self, brief, hypothesis, audit, resource):
        """按结构统计阻断项给出可确定复现的数据适用性意见。"""
        return {"verdict": "SUITABLE" if not audit["blockers"] else "UNSUITABLE",
                "reason": "字段和标签支持受限的 Pilot。" if not audit["blockers"]
                else "结构化统计发现数据阻断。"}


class DatasetReadinessTests(unittest.TestCase):
    def test_digits_scope_and_balanced_source(self):
        """同一数据可用于受控缺失实验，但临床及少数类任务有额外条件。"""
        idea = innovative_hypothesis("H1")
        stats = {"rows_checked": 1797, "class_counts_by_encoded_id": [178, 182, 177]}
        resource = {"source": "builtin:sklearn.digits"}
        clinical = ResearchBrief("研究临床表格数据的缺失机制。", "ML", {}, {})
        missing = ResearchBrief("研究小样本表格数据的缺失机制。", "ML", {}, {})
        minority = ResearchBrief("研究小样本分类的少数类增强。", "ML", {}, {})
        self.assertEqual(research_data_fit(clinical, idea, stats, resource)["verdict"], "UNSUITABLE")
        self.assertEqual(research_data_fit(missing, idea, stats, resource)["verdict"], "PENDING_SEMANTIC_REVIEW")
        self.assertEqual(research_data_fit(minority, idea, stats, resource)["verdict"], "UNSUITABLE")
        idea["generated_plan"]["data_interventions"] = [
            {"type": "class_downsampling", "mechanism": "stratified", "class_id": 1,
             "rate": .6, "scope": "training_fold"},
        ]
        self.assertEqual(research_data_fit(minority, idea, stats, resource)["verdict"], "PENDING_SEMANTIC_REVIEW")

    def test_data_is_downloaded_audited_and_reused_before_pilot_planning(self):
        """确认 DA Worker 统计经 Supervisor 封存，并绑定冻结的数据契约。"""
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            inputs = root / "inputs"
            inputs.mkdir()
            (inputs / "dataset.csv").write_text(
                "feature,label\n" + "".join(f"{row},{row % 2}\n" for row in range(40)), encoding="utf-8",
            )
            idea = innovative_hypothesis("H1")
            idea["generated_plan"]["dataset"].update(
                source="local:dataset.csv", format="csv", target="label",
            )
            task = {"budget": {"max_wall_minutes": 20, "max_cost_usd": 1},
                    "constraints": {"max_dataset_gb": 0.01}}
            state = {"run_id": "research-audit-001", "created_at": now_iso()}
            brief = ResearchBrief("Can a new controlled method work?", "machine-learning",
                                  task["budget"], {}, "The test file is authorized.")
            protocol = type("Review", (), {
                "review_analysis": lambda _self, task_spec, source_sha: {
                    "verdict": "APPROVED",
                    "draft": {"task": task_spec, "dataset_sha256": source_sha},
                },
            })()
            audit_root = root / "H1" / "preflight"
            with patch.dict(os.environ, {"SCIENTIST_RESOURCE_ROOT": str(inputs)}):
                result = prepare_innovation_dataset(
                    audit_root, idea, task, state, brief, DatasetReadinessPlanner(), protocol,
                    lambda **_: LocalAnalysisGateway(), byte_limit=100_000, offline=False, research_root=root,
                )
                self.assertEqual(result["audit"]["preflight_root"], "H1/preflight")
                verified = load_innovation_dataset_audit(audit_root, idea, require_suitable=True)
                write_json_atomic(root / "plan/research_plan.v1.json", {"hypotheses": [idea]})
                revised = {**idea, "generated_plan": {**idea["generated_plan"], "metrics": {
                    "balanced_accuracy": {"recipe": "balanced_accuracy", "direction": "maximize"},
                }}}
                reused = load_innovation_dataset_audit(audit_root, revised, require_suitable=True)
                self.assertEqual(reused["resource"]["sha256"], verified["resource"]["sha256"])
                pilot = root / "H1" / "runs" / "research-audit-001-EXP001-H1-R01"
                frozen = prepare_resources(
                    pilot, {"hypothesis_id": "H1", "generated_plan": revised["generated_plan"]},
                    deadline=time.monotonic() + 10, byte_limit=100_000, offline=True, pilot=None,
                    frozen_from=audit_root,
                )
                SupervisorAdapter._verify_dataset_audit(pilot, frozen)
                changed = {**revised, "generated_plan": {**revised["generated_plan"], "dataset": {
                    **revised["generated_plan"]["dataset"], "target": "feature",
                }}}
                with self.assertRaisesRegex(DataAnalysisError, "未批准当前 Idea"):
                    load_innovation_dataset_audit(audit_root, changed, require_suitable=True)
            self.assertEqual(result["audit"]["artifact_state"], "APPROVED")
            self.assertEqual(verified["statistics"]["rows_checked"], 40)
            self.assertEqual(verified["audit"]["feasibility"]["verdict"], "SUITABLE")
            self.assertTrue((audit_root / "resources/dataset").is_file())
            self.assertTrue((audit_root / verified["audit"]["directory"] / "analysis_record.json").is_file())
            self.assertEqual(frozen["files"][0]["sha256"], verified["resource"]["sha256"])


class InnovationPlanStageTests(unittest.TestCase):
    def test_plan_freezes_one_idea_only_after_source_probe_and_data_audit(self):
        """PLAN 只把完成来源探测和数据审核的首选 Idea 交给 EXP。"""
        self._run_plan(legacy=False)

    def test_legacy_plan_reuses_complete_candidate_pool(self):
        """旧版完整创新候选池恢复时仍保留原有多候选审查。"""
        self._run_plan(legacy=True)

    def _run_plan(self, *, legacy):
        """覆盖同一正式 PLAN 入口上两种候选来源和审计顺序。"""
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "literature").mkdir()
            (root / "plan").mkdir()
            evidence = [{"evidence_id": "EV_001", "claim": "The prior method has a measured limitation."}]
            write_jsonl_atomic(root / "literature/evidence.jsonl", evidence)
            (root / "task.yaml").write_text("task: fixture\n", encoding="utf-8")
            task = {
                "question": "Can a new constrained mechanism improve the outcome?",
                "domain": "machine-learning", "budget": {"max_wall_minutes": 30, "max_cost_usd": 1,
                    "max_reading_rounds": 0, "max_deep_reads": 0, "max_deep_read_rounds": 0},
                "constraints": {"max_dataset_gb": 1, "offline": False},
            }
            state = {"run_id": "research-innovation-plan", "workflow": "research",
                     "created_at": now_iso(), "supplement_round": 0, "deep_read_round": 0}

            class Chat:
                config = SimpleNamespace(model="fixture-model")

            hypotheses = []
            for index in range(1, 4):
                idea = innovative_hypothesis(f"H{index}")
                idea["related_evidence_ids"] = ["EV_001"]
                idea["generated_plan"]["dataset"].update(source="discover:public")
                hypotheses.append(idea)
            cards = [{**card, "evidence_refs": ["EV_001"]} for card in optimization_cards("EV_001")]
            events = []
            if legacy:
                write_jsonl_atomic(root / "plan/hypothesis_pool.jsonl", hypotheses)
                write_json_atomic(root / "plan/research_mode.json",
                                  {"mode": INNOVATION, "reason": "已保存的创新研究模式。"})

            class Planner:
                validate_idea_cards = staticmethod(ResearchPlanner.validate_idea_cards)

                def __init__(self, _chat=None):
                    pass

                def classify_intent(self, _brief):
                    return {"mode": INNOVATION, "reason": "开放问题要求研究新的机制。"}

                def synthesize_literature(self, _brief, _evidence, _enrichment):
                    return {"summary": "The prior evidence leaves a testable mechanism open.",
                            "research_gaps": ["The mechanism is untested."], "unknowns": [],
                            "evidence_refs": ["EV_001"]}

                def generate_innovative_ideas(self, *_args, **_kwargs):
                    raise AssertionError("All new innovation work starts from cards")

                def generate_idea_cards(self, *_args, research_mode, innovation_frame, **_kwargs):
                    assert research_mode == INNOVATION and innovation_frame["candidate_gaps"]
                    events.append("cards")
                    return cards

                def screen_innovation_cards(self, _brief, _synthesis, _rows, received, **_kwargs):
                    assert received == cards
                    events.append("screen")
                    return {"assessments": [
                        {"hypothesis_id": "H1", "decision": "BLOCKED", "score": 0.2, "reason": "Low feasibility."},
                        {"hypothesis_id": "H2", "decision": "ELIGIBLE", "score": 0.9, "reason": "Strong evidence."},
                        {"hypothesis_id": "H3", "decision": "ELIGIBLE", "score": 0.7, "reason": "Feasible alternate."},
                    ]}

                def expand_selected_idea(self, *_args, selected_idea, **_kwargs):
                    identifier = selected_idea["hypothesis_id"]
                    events.append(f"expand-{identifier}")
                    idea = next(x for x in hypotheses if x["hypothesis_id"] == identifier)
                    return {**idea, "research_question": selected_idea["research_problem"],
                            "mechanism": selected_idea["proposed_mechanism"],
                            "predictions": [selected_idea["prediction"]],
                            "falsification_criteria": [selected_idea["falsification"]]}

                def review_innovation_novelty(self, *_args):
                    return {"decision": "ACCEPT", "similarity_score": 0.1,
                            "comments": "No obvious duplicate appears in current evidence.",
                            "evidence_refs": ["EV_001"]}

                def assess_innovation_feasibility(self, _brief, idea):
                    return {"decision": "FEASIBLE", "score": 0.9,
                            "reason": "The bounded CPU experiment is executable.",
                            "expected_cost": {"wall_minutes": 4.0, "api_cost_usd": 0.1}}

                def select_innovation_idea(self, _ideas, sources, _budget, *, brief=None):
                    source_id = next(item["source_id"] for item in sources["H2"]
                                     if item["status"] == "AVAILABLE")
                    return {"recommended_hypothesis_id": "H2", "reason": "H2 has the best evidence and source.",
                            "selected_dataset_source_id": source_id, "risks": [], "evidence_refs": []}

            class Protocol:
                def __init__(self, *_args):
                    pass

                def charter(self):
                    return {"verdict": "APPROVED"}

                def search_related_works(self, _query):
                    return {"status": "NO_RESULTS"}, []

            class Supervisor:
                def __init__(self, *_args, **_kwargs):
                    pass

                def create_analysis_gateway(self, **_kwargs):
                    raise AssertionError("PLAN audit was stubbed at its reviewed service boundary")

            dataset_source = {
                "url": "https://huggingface.co/datasets/demo/data/resolve/" + "a" * 40 + "/data.csv",
                "source_id": hashlib.sha256(b"https://huggingface.co/datasets/demo/data/resolve/" + b"a" * 40 + b"/data.csv").hexdigest()[:16],
                "status": "AVAILABLE", "file_type": "csv", "version": "a" * 40,
                "license": "cc0-1.0", "size_bytes": 120, "sha256": "b" * 64,
            }
            audit = {"scope": "research", "directory": "analysis/dataset_audit/dataset-audit-H2",
                     "task_id": "dataset-audit-H2", "record_sha256": "c" * 64,
                     "artifact_receipt_sha256": "d" * 64, "artifact_state": "APPROVED",
                     "hypothesis_id": "H2", "feasibility": {"verdict": "SUITABLE",
                                                                    "reason": "The labels are balanced."}}

            def write_audit(run_root, idea, *_args, **_kwargs):
                events.append(f"audit-{idea['hypothesis_id']}")
                write_json_atomic(run_root / "resources/manifest.json", {
                    "files": [{"path": "dataset", "source": dataset_source["url"],
                               "sha256": dataset_source["sha256"], "bytes": dataset_source["size_bytes"]}],
                    "dataset_audit": audit,
                })
                return {"audit": audit, "statistics": {"rows_checked": 40, "blockers": []},
                        "resource": dataset_source}

            context = StageContext(root, task, state)
            with patch("scientist_core.stages.research_plan.ResearchChat", return_value=Chat()), \
                 patch("scientist_core.stages.research_plan.ResearchPlanner", Planner), \
                 patch("scientist_core.stages.research_plan.ProtocolManagement", Protocol), \
                 patch("scientist_core.stages.research_plan.SupervisorAdapter", Supervisor), \
                 patch("scientist_core.stages.research_plan.evaluate",
                       return_value=SimpleNamespace(search_sufficient=True)), \
                 patch("scientist_core.stages.research_plan.enrichment_summary",
                       return_value={"missing_fields": []}), \
                 patch("scientist_core.stages.research_plan.discover_sources", return_value=[dataset_source]), \
                 patch("scientist_core.stages.research_plan.prepare_innovation_dataset", side_effect=write_audit):
                gate = ResearchPlanStage().run(context)

            self.assertTrue(gate.checks[0].ok, gate.checks)
            plan = read_json(root / "plan/research_plan.v1.json")
            frame = read_json(root / "plan/innovation_frame.json")
            self.assertEqual(plan["claim_contract"], "REQUIRED")
            self.assertEqual(frame["research_question"], task["question"])
            self.assertEqual(frame["evidence_refs"], ["EV_001"])
            self.assertEqual(read_json(root / "plan/recommendation.json")["recommended_hypothesis_id"], "H2")
            self.assertEqual([item["hypothesis_id"] for item in plan["hypotheses"]
                              if item["candidate_experiment_id"] == GENERATED],
                             ["H1", "H2", "H3"] if legacy else ["H2"])
            workflow = read_json(root / "plan/innovation_discovery.json")
            self.assertEqual(events, ["audit-H2"] if legacy else ["cards", "screen", "expand-H2", "audit-H2"])
            if not legacy:
                self.assertEqual({row["hypothesis_id"] for row in workflow["card_screen"]["assessments"]},
                                 {"H1", "H2", "H3"})
                self.assertTrue(workflow["ideas"][0]["novelty_reviews"])
                self.assertIn("plan/idea_pool.jsonl", gate.artifacts)
            self.assertTrue((root / "plan/innovation.md").is_file())


if __name__ == "__main__":
    unittest.main()
