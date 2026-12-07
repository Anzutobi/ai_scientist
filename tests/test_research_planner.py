"""Research Planner 的结构化结果、证据边界与调用预算测试。"""
from __future__ import annotations

from datetime import datetime, timezone
import sys
from pathlib import Path
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scientist_core.contracts.loader import ContractError, validate_artifact
from scientist_core.research.models import ResearchBrief
from scientist_core.research.planner import PlannerError, ResearchPlanner, _normalize_import_packages


def hypothesis(identifier: str = "H1") -> dict:
    """构造测试用的完整结构化假设。"""
    return {
        "hypothesis_id": identifier,
        "claim": "Feature standardization improves nearest-neighbor accuracy.",
        "mechanism": "Scaling features prevents large units dominating Euclidean distance.",
        "novelty_gap": "Existing results leave the preprocessing contribution uncertain.",
        "related_evidence_ids": ["EV_001", "EV_002"],
        "predictions": ["The paired accuracy improvement will exceed the preregistered threshold."],
        "falsification_criteria": ["Confirmation accuracy change stays below the registered threshold."],
        "confounders": ["Seed variability"],
        "dataset_candidates": ["sklearn.iris"],
        "baseline_candidates": ["knn.raw"],
        "method_candidates": ["knn.standardized"],
        "metric_candidates": ["accuracy", "macro_f1"],
        "expected_cost": {"wall_minutes": 1.0, "api_cost_usd": 0.05},
        "feasibility": {"score": 0.8, "reason": "Available CPU and data."},
        "performance_value": {"score": 0.4, "reason": "A measurable accuracy outcome."},
        "discovery_value": {"score": 0.7, "reason": "Tests a controlled preprocessing factor."},
        "candidate_experiment_id": "iris_knn",
    }


class PlannerTests(unittest.TestCase):
    """测试 Planner 的来源约束、实验 Schema 和共享调用器。"""

    def brief(self):
        return ResearchBrief("Does scaling improve classifier accuracy?", "machine-learning",
                             {"max_wall_minutes": 20}, {})

    def test_distribution_name_is_normalized_to_python_import_name(self):
        """把模型常写的 scikit-learn 发行名转换为 Worker 可验证的 sklearn 导入名。"""
        self.assertEqual(_normalize_import_packages(["scikit-learn", "numpy", "sklearn"]),
                         ["sklearn", "numpy"])
        self.assertEqual(_normalize_import_packages(["imbalanced-learn"]), ["imblearn"])

    def test_idea_revision_preserves_controller_owned_hypothesis_id(self):
        """修订稿即使重写了对象 ID，Planner 仍保留编排器分配的稳定身份。"""
        original = {"hypothesis_id": "H2", "related_evidence_ids": ["EV_001"]}
        revised = {"hypothesis_id": "H4", "claim": "A revised testable mechanism."}
        planner = ResearchPlanner(lambda _: revised)
        with patch.object(ResearchPlanner, "_validate_hypothesis", side_effect=lambda item, *_: item):
            result = planner.revise_innovation_idea(
                self.brief(), original, {"comments": "Revise the mechanism."}, [],
            )
        self.assertEqual(result["hypothesis_id"], "H2")

    def test_idea_revision_can_cite_any_valid_literature_record(self):
        """修订 Idea 可引用 LIT 快照中原候选未引用的合法文献。"""
        revised = {**hypothesis("H2"), "related_evidence_ids": ["EV_003"]}
        planner = ResearchPlanner(lambda _: revised)
        result = planner.revise_innovation_idea(
            self.brief(), hypothesis("H2"), {"comments": "Clarify the distinct mechanism."},
            [{"evidence_id": "EV_001"}, {"evidence_id": "EV_003"},
             {"paper_id": "review-new-1"}],
        )
        self.assertEqual(result["related_evidence_ids"], ["EV_003"])

    def test_idea_revision_repairs_citation_outside_literature_allowlist(self):
        """修订稿使用白名单外 ID 时定向重试并继续验证。"""
        invalid = {**hypothesis("H2"), "related_evidence_ids": ["review-new-1"]}
        valid = {**hypothesis("H2"), "related_evidence_ids": ["EV_003"]}
        requests = []
        responses = iter([invalid, valid])
        planner = ResearchPlanner(lambda messages: requests.append(messages) or next(responses))
        result = planner.revise_innovation_idea(
            self.brief(), hypothesis("H2"), {"comments": "Clarify the distinct mechanism."},
            [{"evidence_id": "EV_003"}, {"paper_id": "review-new-1"}],
        )
        self.assertEqual(result["related_evidence_ids"], ["EV_003"])
        self.assertEqual(planner.calls, 2)
        self.assertIn("valid_literature_evidence_ids", requests[1][-1]["content"])

    def test_innovation_selection_repairs_ids_outside_available_candidates(self):
        """最终选题只接受可行 Idea 与其来源 ID，模型选错时给一次白名单修复。"""
        calls = iter([
            {"selected_idea_id": "H9", "selected_dataset_source_id": "wrong",
             "reason": "An unsupported selection.", "risks": []},
            {"selected_idea_id": "H2", "selected_dataset_source_id": "source-2",
             "reason": "The method is feasible and the source is versioned.", "risks": ["Small sample"]},
        ])
        requests = []
        planner = ResearchPlanner(lambda messages: requests.append(messages) or next(calls))
        result = planner.select_innovation_idea(
            [{"hypothesis_id": "H2"}],
            {"H2": [{"status": "AVAILABLE", "source_id": "source-2"}]},
            {"max_wall_minutes": 90},
        )
        self.assertEqual(result["recommended_hypothesis_id"], "H2")
        self.assertEqual(result["selected_dataset_source_id"], "source-2")
        self.assertEqual(planner.calls, 2)
        self.assertIn("valid_source_ids_by_idea", requests[1][-1]["content"])

    def test_innovation_selection_fallback_checks_task_constraints_before_ranking(self):
        """模型两次选错后，只对通过任务/数据/方法/执行检查的 Idea 按分数兜底。"""
        from tests.test_innovation_workflow import innovative_hypothesis

        ideas = [innovative_hypothesis("H1"), innovative_hypothesis("H2")]
        for index, idea in enumerate(ideas):
            idea["discovery_value"]["score"] = 0.9 if index == 0 else 0.5
            idea["feasibility"]["score"] = 0.9
            idea["expected_cost"] = {"wall_minutes": 2, "api_cost_usd": 0.1}
        source_rows = {
            "H1": [{"status": "AVAILABLE", "source_id": "a" * 16,
                    "url": "https://example.org/h1.csv", "file_type": "csv",
                    "version": "1", "license": "cc0-1.0"}],
            "H2": [{"status": "AVAILABLE", "source_id": "b" * 16,
                    "url": "https://example.org/h2.csv", "file_type": "csv",
                    "version": "1", "license": "cc0-1.0"}],
        }
        responses = iter([
            {"selected_idea_id": "H9", "selected_dataset_source_id": "x",
             "reason": "unknown id", "risks": []},
            {"selected_idea_id": "H9", "selected_dataset_source_id": "x",
             "reason": "unknown id", "risks": []},
            {"checks": [
                {"idea_id": "H1", "task_match": False, "dataset_constraints": True,
                 "method_scope": True, "execution_ready": True, "reason": "Task mismatch detected."},
                {"idea_id": "H2", "task_match": True, "dataset_constraints": True,
                 "method_scope": True, "execution_ready": True, "reason": "All task constraints pass."},
            ]},
        ])
        planner = ResearchPlanner(lambda _: next(responses))
        brief = ResearchBrief("Study small medical classification datasets.", "machine-learning",
                              {"max_wall_minutes": 30, "max_cost_usd": 1}, {},
                              "Use public CSV datasets with verified licenses.")
        result = planner.select_innovation_idea(
            ideas, source_rows, brief.budget, brief=brief,
        )
        self.assertEqual(result["selected_idea_id"], "H2")
        self.assertEqual(result["selection_source"], "score_fallback")
        self.assertEqual(result["task_constraint_check"], "passed")
        self.assertEqual(result["fallback_reason"], "Planner returned invalid Idea ID twice")

    def test_innovation_selection_requests_human_if_no_fallback_candidate_passes(self):
        """任务约束核验未通过时不自动选择分数更高的 Idea。"""
        from tests.test_innovation_workflow import innovative_hypothesis

        idea = innovative_hypothesis("H1")
        idea["expected_cost"] = {"wall_minutes": 2, "api_cost_usd": 0.1}
        source = {"H1": [{"status": "AVAILABLE", "source_id": "a" * 16,
                          "url": "https://example.org/data.csv", "file_type": "csv",
                          "version": "1", "license": "cc0-1.0"}]}
        responses = iter([
            {"selected_idea_id": "H9", "selected_dataset_source_id": "x",
             "reason": "unknown id", "risks": []},
            {"selected_idea_id": "H9", "selected_dataset_source_id": "x",
             "reason": "unknown id", "risks": []},
            {"checks": [{"idea_id": "H1", "task_match": False, "dataset_constraints": True,
                         "method_scope": True, "execution_ready": True,
                         "reason": "The task does not match."}]},
        ])
        planner = ResearchPlanner(lambda _: next(responses))
        brief = ResearchBrief("A constrained medical classification task.", "machine-learning",
                              {"max_wall_minutes": 30, "max_cost_usd": 1}, {}, "No extra constraints.")
        result = planner.select_innovation_idea([idea], source, brief.budget, brief=brief)
        self.assertIsNone(result["recommended_hypothesis_id"])
        self.assertEqual(result["task_constraint_check"], "failed")

    def test_direct_experiment_resolves_registered_single_factor_methods(self):
        """直接实验规格只选择登记的原始/标准化 KNN 方法对。"""
        catalog = [{"executor_id": "sklearn.iris.v1", "dataset_ref": "sklearn.iris",
                    "baseline_ref": "knn.raw", "method_refs": ["knn.standardized"],
                    "metrics": ["accuracy", "macro_f1"]}]
        planner = ResearchPlanner(lambda _: {
            "dataset_ref": "sklearn.iris", "executor_id": "sklearn.iris.v1",
            "baseline_method_ref": "knn.raw", "candidate_method_ref": "knn.standardized",
            "primary_metric": "accuracy", "secondary_metrics": ["macro_f1"],
        })
        spec = planner.resolve_direct_experiment(self.brief(), catalog)
        before = {key: value for key, value in spec["baseline_config"].items() if key != "standardize"}
        after = {key: value for key, value in spec["candidate_config"].items() if key != "standardize"}
        self.assertEqual(before, after)
        self.assertFalse(spec["baseline_config"]["standardize"])
        self.assertTrue(spec["candidate_config"]["standardize"])

    def test_direct_experiment_generates_only_one_locked_hypothesis(self):
        """直接实验只产出一个假设，并将方法和指标绑定到已解析规格。"""
        evidence = [{"evidence_id": "EV_001"}, {"evidence_id": "EV_002"}]
        direct_spec = {"dataset_ref": "sklearn.iris", "executor_id": "sklearn.iris.v1",
                       "baseline_method_ref": "knn.raw", "candidate_method_ref": "knn.standardized",
                       "primary_metric": "accuracy", "secondary_metrics": ["macro_f1"]}
        response = {"hypotheses": [hypothesis("H1")]}
        planner = ResearchPlanner(lambda _: response)
        result = planner.generate_hypotheses(self.brief(), {}, evidence, [],
                                             direct_experiment=True, direct_spec=direct_spec)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["baseline_candidates"], ["knn.raw"])
        self.assertEqual(result[0]["method_candidates"], ["knn.standardized"])
        self.assertEqual(result[0]["metric_candidates"], ["accuracy", "macro_f1"])

    def test_direct_confirmation_freezes_evaluator_calls_to_metric_count(self):
        """Confirmation 增加种子数量时，独立评价器调用配置仍等于指标数量。"""
        from scientist_core.research.catalog import CATALOG

        entry = next(item for item in CATALOG if item["dataset_ref"] == "sklearn.iris")
        user_spec = {
            "dataset": "sklearn.iris", "executor_id": entry["executor_id"],
            "baseline": {"method_ref": "classification.knn"},
            "candidate": {"method_ref": "classification.scaled_knn"},
            "primary_metric": "accuracy", "secondary_metrics": ["macro_f1"],
            "resolved_fields": {"split_ref": "paired-holdout-v1",
                                "confirmation_seeds": [42, 43, 44]},
        }
        previous = {
            "schema_version": 1, "experiment_id": "EXP001-H1", "hypothesis_id": "H1",
            "experiment_kind": "PILOT", "research_question": self.brief().research_question,
            "executor_id": entry["executor_id"], "dataset_ref": entry["dataset_ref"],
            "dataset_name": entry["dataset_name"], "task_type": entry["task_type"],
            "split_ref": entry["split_ref"], "baseline_ref": user_spec["baseline"]["method_ref"],
            "method_ref": user_spec["candidate"]["method_ref"], "evaluator_ref": entry["evaluator_ref"],
            "primary_metric": "accuracy", "secondary_metrics": ["macro_f1"], "seeds": [42],
            "min_effect": 0.02, "metric_directions": entry["metric_directions"],
            "resource_budget": {"max_wall_seconds": 300, "max_evaluator_calls": 2},
            "controls": {"same_data_split": True, "paired_seed": True},
            "promotion_conditions": ["Pilot meets the registered minimum effect."],
            "stop_conditions": ["Stop if the budget is exhausted."], "source_plan_version": "RP_v1",
            "benchmark_context": "No comparable result was found.",
        }
        response = {**previous, "experiment_id": "EXP002-H1", "experiment_kind": "CONFIRMATION",
                    "seeds": [42, 43, 44],
                    "resource_budget": {"max_wall_seconds": 300, "max_evaluator_calls": 6}}
        planner = ResearchPlanner(lambda _: response)
        frozen = planner.design_pilot(
            self.brief(), hypothesis(), "research-001", [entry], "EXP002-H1", "CONFIRMATION", previous,
            user_experiment_spec=user_spec,
        )
        self.assertEqual(frozen["seeds"], [42, 43, 44])
        self.assertEqual(frozen["resource_budget"]["max_evaluator_calls"], 2)

    def test_repairs_plain_text_knowledge_summary_once(self):
        """模型把 summary 写成普通文字时，按知识报告契约定向修复一次。"""
        source = {"id": "ev-001", "title": "Few-shot learning", "url": "https://example.org/paper",
                  "year": 2024, "evidence_level": "ABSTRACT", "locators": ["abstract"]}
        valid = {
            "summary": {"text": "数据增强可能改善小样本分类。", "support": "SYNTHESIS",
                        "scope": "仅适用于所引分类任务", "evidence_refs": ["ev-001"]},
            "comparison_dimensions": [], "recommendations": [],
            "limitations": ["证据来自摘要，尚需全文核对。"], "unanswered_questions": [],
        }
        responses = iter([{
            "summary": "数据增强可能改善小样本分类。", "comparison_dimensions": [],
            "recommendations": [], "limitations": ["证据来自摘要。"], "unanswered_questions": [],
        }, valid])
        messages = []
        planner = ResearchPlanner(lambda request: messages.append(request) or next(responses))

        result = planner.synthesize_knowledge(self.brief(), [source])

        self.assertEqual(result, valid)
        self.assertEqual(planner.calls, 2)
        self.assertIn("validation_error", messages[1][1]["content"])

    def test_repairs_hypothesis_with_unknown_paper_once(self):
        """候选引用无效文献 ID 时要求模型按反馈修复，并校验重试结果。"""
        calls = iter([
            {"summary": "Studies compare preprocessing.", "research_gaps": [],
             "existing_methods": ["KNN"], "existing_baselines": ["raw KNN"],
             "datasets": ["Iris"], "metrics": ["accuracy"], "conflicts": [],
             "unknowns": [], "evidence_refs": ["EV_001"]},
            {"hypotheses": [hypothesis(f"H{n}") for n in range(1, 4)]},
            {"hypotheses": [
                {**hypothesis(f"H{n}"), "related_evidence_ids": ["EV_001"]}
                for n in range(1, 4)
            ]},
        ])
        planner = ResearchPlanner(lambda _: next(calls))
        synthesis = planner.synthesize_literature(
            self.brief(),
            [{"evidence_id": "EV_001", "claim": "The test evidence improves accuracy."}],
            [],
        )
        result = planner.generate_hypotheses(
            self.brief(), synthesis,
            [{"evidence_id": "EV_001", "claim": "The test evidence improves accuracy."}],
            [{"executor_id": "iris_knn"}],
        )
        self.assertEqual(len(result), 3)
        self.assertEqual(planner.calls, 3)

    def test_hypothesis_count_is_repaired_to_supported_range(self):
        """对过少或过多的候选请求修复，并接受上下界。"""
        evidence = [{"evidence_id": "EV_001"}, {"evidence_id": "EV_002"}]
        for invalid, valid in ((2, 3), (6, 5)):
            with self.subTest(initial=invalid, repaired=valid):
                calls = iter((invalid, valid))
                requests = []

                def chat(messages):
                    """模拟首轮数量错误和接到反馈后的修正。"""
                    requests.append(messages)
                    return {"hypotheses": [hypothesis(f"H{n}") for n in range(1, next(calls) + 1)]}

                result = ResearchPlanner(chat).generate_hypotheses(self.brief(), {}, evidence, [])
                self.assertEqual(len(result), valid)
                self.assertEqual(len(requests), 2)
                self.assertIn("3–5 个候选假设", requests[1][-1]["content"])

    def test_invalid_hypothesis_fails_schema_validation(self):
        """假设必须包含可执行的预测和证伪条件。"""
        item = hypothesis()
        item["falsification_criteria"] = []
        with self.assertRaises(ContractError):
            validate_artifact("hypothesis", item)

    def test_innovation_review_rejects_unbound_references_and_enforces_budget(self):
        """创新审核只能引用检索证据，超出任务额度的 Idea 不会排进数据搜索。"""
        item = hypothesis()
        references = [{"paper_id": "RELATED_1", "title": "Related work"}]
        planner = ResearchPlanner(lambda _: {
            "decision": "ACCEPT", "similarity_score": 0.2,
            "comments": "当前检索材料没有显示明显重复。", "evidence_refs": ["UNKNOWN"],
        })
        with self.assertRaisesRegex(PlannerError, "evidence ID"):
            planner.review_innovation_novelty(
                self.brief(), item, references, [{"evidence_id": "EV_001"}], {}, 1,
            )

        planner = ResearchPlanner(lambda _: {
            "decision": "FEASIBLE", "score": 0.9, "reason": "执行难度与目标相符。",
            "wall_minutes": 30, "api_cost_usd": 0.1,
        })
        assessment = planner.assess_innovation_feasibility(self.brief(), item)
        self.assertEqual(assessment["decision"], "INFEASIBLE")

    def test_research_decision_requires_verified_refs_and_user_approval_to_switch(self):
        """ResearchDecision 引用必须已核验，跨假设路线必须交由用户批准。"""
        assessment = {"run_id": "research-0001-run-01", "verification_status": "VERIFIED",
                      "supporting_evidence_ids": ["evaluation-001"],
                      "contradicting_evidence_ids": [], "scientific_status": "INCONCLUSIVE"}
        payload = {"proposed_action": "SWITCH_HYPOTHESIS", "target_hypothesis_id": "H2",
                   "reason": "H2 remains viable after this branch loses support.",
                   "evidence_refs": ["evaluation-001"], "required_checks": ["BUDGET", "PROTOCOL"],
                   "user_approval_required": True}
        decision = ResearchPlanner(lambda _: payload).propose_research_decision(
            assessment, {"hypothesis_id": "H1"}, [{"hypothesis_id": "H2"}], [],
            {"remaining_wall_seconds": 90},
        )
        self.assertEqual(decision["status"], "PENDING_VALIDATION")
        self.assertEqual(decision["proposed_action"], "SWITCH_HYPOTHESIS")
        validate_artifact("research_decision", decision)

        bad = {**payload, "user_approval_required": False}
        with self.assertRaisesRegex(PlannerError, "用户批准"):
            ResearchPlanner(lambda _: bad).propose_research_decision(
                assessment, {"hypothesis_id": "H1"}, [{"hypothesis_id": "H2"}], [],
                {"remaining_wall_seconds": 90},
            )

    def test_pilot_output_is_clamped_and_schema_checked(self):
        """模型不能改变 Manager 传入的假设 ID、预算类型和实验来源。"""
        calls = iter([{
            "executor_id": "iris_knn", "dataset_ref": "sklearn.iris",
            "split_ref": "stratified-holdout-v1", "baseline_ref": "knn.raw",
            "method_ref": "knn.standardized", "evaluator_ref": "builtin.classification.v1",
            "primary_metric": "accuracy", "secondary_metrics": ["macro_f1"],
            "min_effect": 0.02, "seeds": [42],
            "resource_budget": {"max_wall_seconds": 60, "max_evaluator_calls": 2},
            "controls": {"same_data_split": True, "paired_seed": True},
            "promotion_conditions": ["Pilot clears the minimum effect."],
            "stop_conditions": ["Budget limit is reached."],
        }])
        result = ResearchPlanner(lambda _: next(calls)).design_pilot(
            self.brief(), hypothesis(), "2026-11-30-001", [
                {"executor_id": "iris_knn", "dataset_ref": "sklearn.iris",
                 "split_ref": "stratified-holdout-v1", "baseline_ref": "knn.raw",
                 "method_refs": ["knn.standardized"], "evaluator_ref": "builtin.classification.v1",
                 "metrics": ["accuracy", "macro_f1"]},
            ], "EXP001-H1", "PILOT",
        )
        self.assertEqual(result["hypothesis_id"], "H1")
        self.assertEqual(result["experiment_id"], "EXP001-H1")
        self.assertEqual(result["experiment_kind"], "PILOT")

    def test_rejects_analysis_without_approved_supervisor_result(self):
        """Planner 不分析 Worker 自报或隔离的结果。"""
        with self.assertRaisesRegex(PlannerError, "unverified"):
            ResearchPlanner(lambda _: {}).analyze_experiment(
                {"experiment_id": "EXP001-H1"}, {"verification_status": "QUARANTINED"}, {},
            )

    def test_assessment_normalizes_null_optional_protocol_change(self):
        """OpenAI-compatible null for an omitted optional change request is normalized away."""
        response = {
            "scientific_status": "INCONCLUSIVE", "recommended_action": "TERMINATE_INCONCLUSIVE",
            "supporting_evidence_ids": [], "contradicting_evidence_ids": [],
            "limitations": ["A single pilot is preliminary."],
            "reasoning_summary": "The pilot does not provide enough evidence for confirmation.",
            "protocol_change_request": None,
        }
        result = ResearchPlanner(lambda _: response).analyze_experiment(
            {"experiment_id": "EXP001-H1", "hypothesis_id": "H1", "experiment_kind": "PILOT"},
            {"verification_status": "VERIFIED", "run_id": "2026-12-01-001-EXP001-H1-R01",
             "metrics": {}, "evaluation_ids": []}, {},
        )
        self.assertNotIn("protocol_change_request", result)


if __name__ == "__main__":
    unittest.main()
