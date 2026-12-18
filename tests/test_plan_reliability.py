# -*- coding: utf-8 -*-
"""Minimal reliability tests for PLAN candidate ranking, dedup and expansion."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from scientist_core.contracts.loader import ContractError, validate_artifact
from scientist_core.research.catalog import CATALOG
from scientist_core.research.innovation import screen_innovation_novelty
from scientist_core.research.intent import EXPERIMENTAL
from scientist_core.research.models import ResearchBrief
from scientist_core.research.planner import (
    PlannerError,
    ResearchPlanner,
    _best_optimization_idea_id,
    _idea_duplicate_level,
)
from scientist_core.research.protocol_management import ProtocolManagement
from scientist_core.research.resources import GENERATED
from tests.test_research_planner import (
    optimization_cards,
    optimization_expansion,
    optimization_review,
)


def _assessment(identifier: str, tier: str, probability, value, cost) -> dict:
    return {
        "hypothesis_id": identifier,
        "feasibility_status": tier,
        "feasibility_reason": "A concrete assessment for the ranking test.",
        "blocking_issues": ["blocked"] if tier == "INFEASIBLE" else [],
        "success_probability": probability,
        "performance_value": value,
        "cost_level": cost,
        "risks": [],
    }


def _card(identifier: str, mechanism: str, *, data: str = "需要同一份带标签表格数据。",
          execution: str = "CPU、相同模型与评价流程") -> dict:
    return {
        "hypothesis_id": identifier,
        "research_problem": "研究问题足够具体用于测试。",
        "proposed_mechanism": mechanism,
        "approach_outline": "使用相同模型与评价流程比较新增干预。",
        "prediction": "预测将在独立留出集上观察到稳定改善。",
        "falsification": "若改善低于预登记阈值则证伪该假设。",
        "data_requirements": data,
        "execution_requirements": [execution],
        "evidence_refs": ["EV_001"],
    }


class PlanRankingTests(unittest.TestCase):
    def test_optimization_ranking_prefers_feasible_then_expected_value_and_cost(self):
        assessments = [
            _assessment("H1", "CONDITIONAL", 0.99, 0.99, "LOW"),
            _assessment("H2", "FEASIBLE", 0.90, 0.20, "LOW"),
            _assessment("H3", "FEASIBLE", 0.60, 0.50, "HIGH"),
            _assessment("H4", "INFEASIBLE", None, None, None),
        ]
        self.assertEqual(_best_optimization_idea_id(assessments), "H3")

        same_value = [
            _assessment("H1", "FEASIBLE", 0.60, 0.50, "HIGH"),
            _assessment("H2", "FEASIBLE", 0.60, 0.50, "LOW"),
        ]
        self.assertEqual(_best_optimization_idea_id(same_value), "H2")

        same_cost = [
            _assessment("H1", "FEASIBLE", 0.50, 0.60, "LOW"),
            _assessment("H2", "FEASIBLE", 0.60, 0.50, "LOW"),
        ]
        self.assertEqual(_best_optimization_idea_id(same_cost), "H2")

    def test_optimization_review_rejects_non_optimal_recommendation(self):
        ideas = [{"hypothesis_id": "H1"}, {"hypothesis_id": "H2"}]
        evidence = [{"evidence_id": "EV_001"}]
        review = {
            "status": "SELECTED",
            "recommended_hypothesis_id": "H1",
            "reason": "The lower expected-value candidate was selected.",
            "risks": [],
            "evidence_refs": ["EV_001"],
            "idea_assessments": [
                _assessment("H1", "FEASIBLE", 0.90, 0.20, "LOW"),
                _assessment("H2", "FEASIBLE", 0.60, 0.50, "HIGH"),
            ],
        }
        with self.assertRaisesRegex(ContractError, "确定性排序规则"):
            ResearchPlanner.validate_idea_review(review, ideas, evidence)
        review["recommended_hypothesis_id"] = "H2"
        ResearchPlanner.validate_idea_review(review, ideas, evidence)

    def test_review_entry_reports_clear_validation_failure_after_retry(self):
        ideas = [{"hypothesis_id": "H1"}, {"hypothesis_id": "H2"}]
        review = {
            "status": "SELECTED",
            "recommended_hypothesis_id": "H1",
            "reason": "The lower expected-value candidate was selected.",
            "risks": [],
            "evidence_refs": ["EV_001"],
            "idea_assessments": [
                _assessment("H1", "FEASIBLE", 0.90, 0.20, "LOW"),
                _assessment("H2", "FEASIBLE", 0.60, 0.50, "HIGH"),
            ],
        }
        planner = ResearchPlanner(lambda _: review)
        with self.assertRaises(ContractError):
            planner.review_idea_cards(
                ResearchBrief("提高小样本表格分类的表现。", "machine-learning",
                              {"max_wall_minutes": 20}, {}),
                {"summary": "Comparison of supervised approaches."},
                [{"evidence_id": "EV_001"}],
                CATALOG,
                ideas,
            )
        self.assertEqual(planner.calls, 2)

    def test_non_optimization_review_keeps_feasibility_tier_rule(self):
        ideas = [{"hypothesis_id": "H1"}, {"hypothesis_id": "H2"}]

        def row(identifier: str, status: str) -> dict:
            return {"hypothesis_id": identifier, "feasibility_status": status,
                    "feasibility_reason": "A concrete validation path.", "blocking_issues": [],
                    "risks": []}

        review = {
            "status": "SELECTED", "recommended_hypothesis_id": "H1",
            "reason": "Both cards are conditional; keep the first validation path.",
            "risks": [], "evidence_refs": [],
            "idea_assessments": [row("H1", "CONDITIONAL"), row("H2", "CONDITIONAL")],
        }
        ResearchPlanner.validate_idea_review(
            review, ideas, [], research_mode=EXPERIMENTAL,
        )
        review["idea_assessments"][1]["feasibility_status"] = "FEASIBLE"
        with self.assertRaises(ContractError):
            ResearchPlanner.validate_idea_review(
                review, ideas, [], research_mode=EXPERIMENTAL,
            )


class PlanDuplicateTests(unittest.TestCase):
    def test_duplicate_level_distinguishes_definite_suspected_and_distinct(self):
        paraphrase_a = "根据训练折中的类别频数对损失加权，减少少数类训练偏差"
        paraphrase_b = "减少少数类训练偏差：根据训练折中的类别频数，对损失进行加权"
        self.assertEqual(_idea_duplicate_level(paraphrase_a, paraphrase_b), "DEFINITE")

        partial_a = "在训练折内使用类别频数加权损失来缓解少数类偏差"
        partial_b = "在训练折内使用类别频数加权损失并重采样少数类样本来缓解偏差"
        self.assertEqual(_idea_duplicate_level(partial_a, partial_b), "SUSPECTED")

        distinct = "在训练折内标准化特征，降低尺度差异对正则化项的影响"
        self.assertIsNone(_idea_duplicate_level(paraphrase_a, distinct))

    def test_validate_cards_blocks_definite_duplicate_and_keeps_shared_dataset(self):
        evidence = [{"evidence_id": "EV_001"}]
        paraphrase_a = "根据训练折中的类别频数对损失加权，减少少数类训练偏差"
        paraphrase_b = "减少少数类训练偏差：根据训练折中的类别频数，对损失进行加权"
        cards = [_card("H1", paraphrase_a), _card("H2", paraphrase_b)]
        with self.assertRaisesRegex(ContractError, "核心机制重复"):
            ResearchPlanner.validate_idea_cards(cards, evidence)

        distinct = "在训练折内标准化特征，降低尺度差异对正则化项的影响"
        shared_data = "同一份 sklearn.wine 数据、相同划分和相同逻辑回归超参数"
        shared_execution = "CPU、sklearn logistic regression、C=1"
        cards = [
            _card("H1", paraphrase_a, data=shared_data, execution=shared_execution),
            _card("H2", distinct, data=shared_data, execution=shared_execution),
        ]
        ResearchPlanner.validate_idea_cards(cards, evidence)

    def test_suspected_duplicate_is_left_for_review(self):
        evidence = [{"evidence_id": "EV_001"}]
        cards = [
            _card("H1", "在训练折内使用类别频数加权损失来缓解少数类偏差"),
            _card("H2", "在训练折内使用类别频数加权损失并重采样少数类样本来缓解偏差"),
        ]
        ResearchPlanner.validate_idea_cards(cards, evidence)

    def test_innovation_card_screen_blocks_only_definite_duplicate(self):
        frame = {"candidate_gaps": [{"evidence_refs": ["EV_001"]}]}
        cards = [
            _card("H1", "根据训练折中的类别频数对损失加权，减少少数类训练偏差"),
            _card("H2", "减少少数类训练偏差：根据训练折中的类别频数，对损失进行加权"),
        ]
        result = {"assessments": [
            {"hypothesis_id": "H1", "decision": "ELIGIBLE", "score": 0.9, "reason": "Higher score."},
            {"hypothesis_id": "H2", "decision": "ELIGIBLE", "score": 0.8, "reason": "Lower score."},
        ]}
        ResearchPlanner._apply_innovation_card_checks(
            result, cards, [{"evidence_id": "EV_001"}], frame,
        )
        self.assertEqual([row["decision"] for row in result["assessments"]],
                         ["ELIGIBLE", "BLOCKED"])

        suspected = [
            _card("H1", "在训练折内使用类别频数加权损失来缓解少数类偏差"),
            _card("H2", "在训练折内使用类别频数加权损失并重采样少数类样本来缓解偏差"),
        ]
        result = {"assessments": [
            {"hypothesis_id": "H1", "decision": "ELIGIBLE", "score": 0.9, "reason": "Higher score."},
            {"hypothesis_id": "H2", "decision": "ELIGIBLE", "score": 0.8, "reason": "Lower score."},
        ]}
        ResearchPlanner._apply_innovation_card_checks(
            result, suspected, [{"evidence_id": "EV_001"}], frame,
        )
        self.assertEqual([row["decision"] for row in result["assessments"]],
                         ["ELIGIBLE", "ELIGIBLE"])


class PlanExpansionTests(unittest.TestCase):
    def _selected_and_item(self):
        selected = _card("H1", "在训练折内标准化特征，降低尺度差异对正则化项的影响")
        item = {
            "hypothesis_id": "H1",
            "research_question": selected["research_problem"],
            "mechanism": selected["proposed_mechanism"],
            "falsification_criteria": [selected["falsification"]],
            "related_evidence_ids": ["EV_001"],
            "predictions": ["预测将在独立留出集上观察到稳定改善。"],
            "dataset_candidates": ["sklearn.wine"],
            "baseline_candidates": ["classification.logistic"],
            "method_candidates": ["classification.scaled_logistic"],
            "metric_candidates": ["macro_f1"],
            "candidate_experiment_id": "sklearn.wine.v1",
        }
        return selected, item

    def test_minimal_falsifiable_expansion_passes(self):
        selected, item = self._selected_and_item()
        ResearchPlanner.validate_idea_expansion([item], selected)

    def test_expansion_requires_predictions_candidates_and_executor(self):
        selected, item = self._selected_and_item()
        for field in ("predictions", "dataset_candidates", "baseline_candidates",
                      "method_candidates", "metric_candidates", "candidate_experiment_id"):
            with self.subTest(field=field):
                broken = dict(item)
                broken[field] = []
                with self.assertRaises(PlannerError):
                    ResearchPlanner.validate_idea_expansion([broken], selected)

        generated_without_plan = dict(item)
        generated_without_plan["candidate_experiment_id"] = GENERATED
        with self.assertRaisesRegex(PlannerError, "generated_plan"):
            ResearchPlanner.validate_idea_expansion([generated_without_plan], selected)


class PlanMinimalMockFlowTests(unittest.TestCase):
    def test_mock_card_review_selection_expansion_flow(self):
        brief = ResearchBrief("提高小样本表格分类的表现。", "machine-learning",
                              {"max_wall_minutes": 20}, {})
        synthesis = {"summary": "Comparison of supervised approaches."}
        evidence = [{"evidence_id": "EV_001", "paper_id": "paper-1"}]
        cards = optimization_cards()
        review = optimization_review()
        selected = next(card for card in cards if card["hypothesis_id"] == "H2")
        expanded = optimization_expansion(selected)
        responses = iter([{"ideas": cards}, review, {"hypotheses": [expanded]}])
        planner = ResearchPlanner(lambda _: next(responses))

        generated = planner.generate_idea_cards(brief, synthesis, evidence, CATALOG)
        self.assertEqual([card["hypothesis_id"] for card in generated],
                         ["H1", "H2", "H3"])
        reviewed = planner.review_idea_cards(brief, synthesis, evidence, CATALOG, generated)
        self.assertEqual(reviewed["recommended_hypothesis_id"], "H2")
        result = planner.expand_selected_idea(
            brief, synthesis, evidence, CATALOG, selected_idea=generated[1],
        )
        ResearchPlanner.validate_idea_expansion([result], generated[1])
        validate_artifact("hypothesis", result)
        self.assertEqual(result["hypothesis_id"], "H2")
        self.assertEqual(planner.calls, 3)


ABSTRACT = "The method uses calibrated confidence for tabular classification."


def _relevance_item(identifier: str, relevance: str = "HIGH") -> dict:
    return {
        "paper_id": identifier,
        "relevance": relevance,
        "reason": "The paper compares a nearby mechanism and task setting.",
        "core_mechanism": {"value": "Calibrated confidence", "quote": "uses calibrated confidence",
                           "source": "abstract", "quote_verified": True},
        "task_setting": None,
        "contribution": None,
        "limitations": None,
        "full_text_needed": True,
    }


def _relevance_brief() -> ResearchBrief:
    return ResearchBrief("提高小样本表格分类的表现。", "machine-learning", {"max_wall_minutes": 20}, {})


def _relevance_hypothesis() -> dict:
    return {"hypothesis_id": "H1", "claim": "Calibrated confidence improves tabular classification.",
            "mechanism": "Use calibration to filter noisy labels."}


class RelevanceCoverageTests(unittest.TestCase):
    def test_partial_coverage_retries_only_missing_papers_with_explicit_ids(self):
        papers = [{"paper_id": "P1", "title": "One", "abstract": ABSTRACT},
                  {"paper_id": "P2", "title": "Two", "abstract": ABSTRACT}]
        responses = iter([
            {"paper_assessments": [_relevance_item("P1")]},
            {"paper_assessments": [_relevance_item("P2")]},
        ])
        payloads = []

        def respond(messages):
            payloads.append(json.loads(messages[-1]["content"]))
            return next(responses)

        planner = ResearchPlanner(respond)
        result = planner.assess_innovation_evidence(
            _relevance_brief(), _relevance_hypothesis(), papers,
        )
        self.assertEqual(planner.calls, 2)
        self.assertEqual(payloads[1]["missing_paper_ids"], ["P2"])
        self.assertEqual([paper["paper_id"] for paper in payloads[1]["papers"]], ["P2"])
        self.assertEqual({row["paper_id"] for row in result}, {"P1", "P2"})

    def test_unresolved_paper_after_targeted_retry_is_degraded_not_hard_failure(self):
        papers = [{"paper_id": "P1", "title": "One", "abstract": ABSTRACT},
                  {"paper_id": "P2", "title": "Two", "abstract": ABSTRACT}]
        responses = iter([
            {"paper_assessments": [_relevance_item("P1")]},
            {"paper_assessments": []},
        ])
        planner = ResearchPlanner(lambda _: next(responses))
        result = planner.assess_innovation_evidence(
            _relevance_brief(), _relevance_hypothesis(), papers,
        )
        self.assertEqual(planner.calls, 2)
        by_id = {row["paper_id"]: row for row in result}
        self.assertIsNotNone(by_id["P1"]["core_mechanism"])
        self.assertEqual(by_id["P2"]["relevance"], "MEDIUM")
        self.assertIsNone(by_id["P2"]["core_mechanism"])
        self.assertTrue(by_id["P2"]["full_text_needed"])
        self.assertIn("未覆盖", by_id["P2"]["reason"])


class PlanningOverheadTests(unittest.TestCase):
    def test_screen_skips_full_text_call_when_deep_read_already_filled_fields(self):
        class Protocol:
            def search_related_works(self, query):
                return {"status": "FOUND", "query": query}, [{
                    "paper_id": "P1", "title": "Related method", "abstract": ABSTRACT,
                    "source_url": "https://example.org/paper",
                }]

            def deep_read_related_works(self, papers, *, limit=2):
                paper = papers[0]
                return [{**paper, "deep_read_status": "ok",
                         "full_text_sections": [{"name": "Method", "text": "Full method text."}],
                         "full_text_fields": {
                             "methods": [{"value": "Calibrated confidence", "quote": "uses calibrated confidence",
                                          "locator": "section:Method", "evidence_level": "FULLTEXT_QUOTED"}],
                             "datasets": [{"value": "Tabular classification", "quote": "tabular classification",
                                           "locator": "section:Experiments", "evidence_level": "FULLTEXT_QUOTED"}],
                             "reported_results": [{"value": "Improved confidence calibration",
                                                   "quote": "improves confidence calibration",
                                                   "locator": "section:Results", "evidence_level": "FULLTEXT_QUOTED"}],
                         }}]

        class Planner:
            def __init__(self):
                self.full_text_calls = 0

            def plan_innovation_search_queries(self, brief, hypothesis, *, supplementary=False):
                return ["query one", "query two", "query three"]

            def assess_innovation_evidence(self, brief, hypothesis, papers):
                return [{"paper_id": paper["paper_id"], "relevance": "HIGH",
                         "reason": "The work covers a nearby mechanism and task.",
                         "core_mechanism": None, "task_setting": None, "contribution": None,
                         "limitations": None, "full_text_needed": True} for paper in papers]

            def assess_innovation_full_text(self, brief, hypothesis, papers):
                self.full_text_calls += 1
                raise AssertionError("deep-read fields already cover all required novelty fields")

            def review_innovation_novelty(self, brief, hypothesis, references, evidence, synthesis,
                                          iteration, *, queries=(), paper_assessments=(),
                                          evidence_status="INSUFFICIENT"):
                self.status = evidence_status
                return {"decision": "PROVISIONAL_PASS", "similarity_score": 0.2,
                        "comments": "The known work does not cover the specified mechanism.",
                        "evidence_refs": [], "evidence_status": evidence_status,
                        "paper_assessments": list(paper_assessments),
                        "comparison": {"closest_work": ["P1"],
                                       "mechanism_overlap": "The methods share broad calibration.",
                                       "problem_solved": "The prior work addresses calibration.",
                                       "research_gap": "A tabular selection gap remains.",
                                       "difference_is_only_combination": False,
                                       "no_meaningful_gap": False,
                                       "distinguishing_experiment": "Compare selection thresholds.",
                                       "reasoning": "The mechanism differs in how labels are filtered."}}

        planner = Planner()
        result = screen_innovation_novelty(
            _relevance_brief(), _relevance_hypothesis(), planner, Protocol(), [], {}, 1,
        )
        self.assertEqual(planner.full_text_calls, 0)
        self.assertEqual(planner.status, "SUFFICIENT")
        self.assertEqual(result["decision"], "PROVISIONAL_PASS")

    def test_protocol_caches_repeated_related_work_search_and_deep_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            protocol = ProtocolManagement(Path(tmp), {"run_id": "run-1"}, {}, lambda _: {}, "model")
            paper = SimpleNamespace(
                title="Related Method", url="https://example.org/paper", doi="10.1/x",
                source="openalex", year=2024, venue="Venue", publication_type="article",
                html_url="https://example.org/html", pdf_url="", abstract="Short abstract.",
            )
            search_result = SimpleNamespace(sources=("openalex",), errors={}, papers=[paper])
            with patch("scientist_core.research.protocol_management.remaining_seconds", return_value=60), \
                 patch("scientist_core.research.protocol_management.search_all",
                       return_value=search_result) as search:
                first = protocol.search_related_works("minority stability selection")
                second = protocol.search_related_works("  minority   stability selection ")
            self.assertEqual(search.call_count, 1)
            self.assertEqual(second[1][0]["paper_id"], first[1][0]["paper_id"])
            first[1].clear()
            self.assertEqual(len(second[1]), 1)

            record = SimpleNamespace(
                paper_key="doi:10.1/x", title="Related Method", url="https://example.org/paper",
                status="ok", provider="llm", methods=["Calibrated confidence"], baselines=[],
                datasets=["Tabular classification"], metrics=[], reported_results=[],
                experimental_design=[], useful_methods=[], limitations=[],
                sections=[{"name": "Method", "text": "Full method text."}], error=None,
                field_evidence=[{"field": "methods", "value": "Calibrated confidence",
                                 "quote": "uses calibrated confidence", "locator": "section:Method"}],
                fulltext_url="https://example.org/fulltext",
            )
            with patch("scientist_core.research.protocol_management.remaining_seconds", return_value=60), \
                 patch("scientist_core.research.protocol_management.deep_read",
                       return_value=record) as reader:
                first_rows = protocol.deep_read_related_works(
                    [{"paper_id": "review-1", "title": "Related Method", "doi": "10.1/x"}],
                )
                second_rows = protocol.deep_read_related_works(
                    [{"paper_id": "review-2", "title": "Related Method", "doi": "10.1/x"}],
                )
            self.assertEqual(reader.call_count, 1)
            self.assertEqual(first_rows[0]["paper_id"], "review-1")
            self.assertEqual(second_rows[0]["paper_id"], "review-2")
            self.assertEqual(second_rows[0]["deep_read_status"], "ok")


if __name__ == "__main__":
    unittest.main()
