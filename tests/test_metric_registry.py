"""验证项目共享公式、来源与概率/训练池核验的独立输入。"""
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from scientist_core.contracts.loader import validate_artifact
from scientist_core.research.generated_evaluator import score, supported_recipes, validate_metrics
from scientist_core.research.metric_registry import (
    endpoint_problem, expand_registered_metrics, measurement_contract, publish_metric,
    registered_metrics, verified_metric_source,
)


class MetricRegistrationTests(unittest.TestCase):
    def test_builtin_metric_ignores_wrong_model_expectation(self):
        """Macro-F1 使用代码维护的期望，错误的模型样例不进入协议。"""
        definition = {"recipe": "macro_f1", "direction": "maximize",
                      "checks": [{"targets": [1, 0], "predictions": [1, 0], "expected": 0}]}
        raw = {"task_type": "classification", "metrics": {"macro_f1": definition}}
        self.assertEqual(validate_metrics(raw["metrics"], "classification"), {"macro_f1": [0, 1]})
        frozen = expand_registered_metrics(raw)
        self.assertNotIn("checks", frozen["metrics"]["macro_f1"])

    def test_measurement_contracts_cover_all_currently_supported_recipes(self):
        """当前支持的配方都有明确原始输入契约，不再默认使用 metric_value。"""
        for task_type, has_targets in (("classification", True), ("regression", True),
                                       ("structured", True), ("clustering", True),
                                       ("clustering", False)):
            for recipe in supported_recipes(task_type, has_targets=has_targets):
                with self.subTest(task_type=task_type, recipe=recipe, has_targets=has_targets):
                    contract = measurement_contract(
                        recipe, {"recipe": recipe, "direction": "maximize"})
                    self.assertIsNotNone(contract)
                    self.assertNotEqual(contract["input_source"], "metric_value")

    def test_formula_receives_fixed_independent_inputs(self):
        """只通过手填样例的公式还须在独立输入上产生有限值。"""
        definition = {"recipe": "mean_formula", "direction": "minimize",
                      "formula": "1/pred",
                      "checks": [{"targets": [1], "predictions": [1], "expected": 1},
                                 {"targets": [2], "predictions": [2], "expected": .5}]}
        with self.assertRaises(ArithmeticError):
            validate_metrics({"custom_loss": definition}, "regression")

    def test_stability_endpoint_requires_its_own_metric(self):
        """分类正确率无法替代训练折内的特征选择稳定性。"""
        candidate = {
            "metric_candidates": ["balanced_accuracy", "selection_stability_jaccard"],
            "primary_endpoint": {
                "construct": "feature_selection_stability", "metric": "balanced_accuracy",
                "direction": "maximize", "measurement": "Mean pairwise feature-set Jaccard similarity.",
            },
        }
        directions = dict.fromkeys(candidate["metric_candidates"], "maximize")
        self.assertIn("不能测量", endpoint_problem(candidate, directions))
        candidate["primary_endpoint"]["metric"] = "selection_stability_jaccard"
        self.assertIsNone(endpoint_problem(candidate, directions))
        self.assertAlmostEqual(score("selection_stability_jaccard", None, None,
                                     selection_sets=[["a"], ["a", "b"], ["b"]]), 1 / 3)

    def test_mean_probability_error_cannot_masquerade_as_coverage_or_ranking(self):
        """逐样本概率损失无法计算集合覆盖率或错误排序。"""
        candidate = {"metric_candidates": ["mean_error"],
                     "generated_plan": {"metrics": {"mean_error": {"recipe": "probability_formula"}}},
                     "primary_endpoint": {"metric": "mean_error", "direction": "minimize"}}
        for construct in ("prediction_set_coverage", "error_ranking"):
            with self.subTest(construct=construct):
                candidate["primary_endpoint"]["construct"] = construct
                self.assertIn("不能测量", endpoint_problem(candidate, {"mean_error": "minimize"}))

    def test_publish_reuse_and_reject_conflicts(self):
        """并发提交同一经核验定义只发布一次，另一任务可按摘要读取。"""
        quote = "Sensitivity is the proportion of correctly detected positives."
        evidence = [{"paper_id": "paper-1", "source_url": "https://example.org/paper",
                     "fields": {"metrics": [{"quote": quote, "locator": "Methods"}]}}]
        definition = {"recipe": "confusion_formula", "direction": "maximize", "positive_label": 1,
                      "paper_id": "paper-1", "source_quote": quote, "formula": "tp/max(1,tp+fn)",
                      "checks": [{"targets": [1, 0], "predictions": [1, 1], "expected": 1},
                                 {"targets": [1, 1], "predictions": [0, 1], "expected": .5}]}
        with tempfile.TemporaryDirectory() as folder, patch.dict("os.environ", SCIENTIST_METRIC_REGISTRY=folder):
            with self.assertRaisesRegex(ValueError, "原文"):
                verified_metric_source("sensitivity", definition, "classification", [])
            source = verified_metric_source("sensitivity", definition, "classification", evidence)
            with ThreadPoolExecutor(max_workers=4) as pool:
                receipts = list(pool.map(lambda _: publish_metric("sensitivity", definition, "classification",
                                                                   source, "a" * 64), range(10)))
            self.assertEqual(len(set(receipts)), 1)
            refs = registered_metrics()
            plan = expand_registered_metrics({"task_type": "classification", "metrics": refs})
            self.assertEqual(plan["metrics"]["sensitivity"], definition)
            self.assertEqual(verified_metric_source("sensitivity", definition, "classification", []), source)
            with self.assertRaisesRegex(ValueError, "另一份定义"):
                verified_metric_source("sensitivity", {**definition, "positive_label": 0}, "classification", evidence)
            with self.assertRaisesRegex(ValueError, "版本"):
                expand_registered_metrics({"task_type": "regression", "metrics": refs})
            long_id = "sensitivity_" + "classification_recall_" * 13 + "score"
            publish_metric(long_id, definition, "classification", source, "b" * 64)
            refs = registered_metrics()
            self.assertIn(long_id, refs)
            self.assertEqual(verified_metric_source(long_id, definition, "classification", []), source)
            self.assertEqual(expand_registered_metrics({"task_type": "classification", "metrics": refs})
                             ["metrics"][long_id], definition)

    def test_registered_metric_snapshot_includes_immutable_measurement_contract(self):
        """已注册自定义指标的输入契约进入不可变快照并参与注册摘要。"""
        quote = "Sensitivity is the proportion of correctly detected positives."
        evidence = [{"paper_id": "paper-1", "source_url": "https://example.org/paper",
                     "fields": {"metrics": [{"quote": quote, "locator": "Methods"}]}}]
        definition = {"recipe": "confusion_formula", "direction": "maximize", "positive_label": 1,
                      "paper_id": "paper-1", "source_quote": quote, "formula": "tp/max(1,tp+fn)",
                      "checks": [{"targets": [1, 0], "predictions": [1, 1], "expected": 1},
                                 {"targets": [1, 1], "predictions": [0, 1], "expected": .5}]}
        with tempfile.TemporaryDirectory() as folder, patch.dict("os.environ", SCIENTIST_METRIC_REGISTRY=folder):
            source = verified_metric_source("sensitivity", definition, "classification", evidence)
            publish_metric("sensitivity", definition, "classification", source, "a" * 64)
            import json
            from pathlib import Path
            record = json.loads((Path(folder) / "metric-sensitivity.json").read_text(encoding="utf-8"))
            contract = record["snapshot"]["measurement_contract"]
            self.assertEqual(contract, measurement_contract("sensitivity", definition))
            self.assertEqual(contract["input_source"], "predictions")
            self.assertIn("registration_sha256", record)

    def test_probability_and_pseudo_label_scores_use_distinct_inputs(self):
        """用手算参考核对多类 Brier、ECE、训练池覆盖率和准确率。"""
        probabilities = [[.2, .8], [.4, .6]]
        args = ([1, 0], [1, 1])
        self.assertAlmostEqual(score("brier_score", *args, probabilities=probabilities), .4)
        self.assertAlmostEqual(score("ece", *args, probabilities=probabilities, bins=2), .2)
        audit = {"pool_size": 4, "targets": [0, 1], "predictions": [1, 1]}
        self.assertEqual(score("pseudo_label_coverage", *args, pseudo_label_audit=audit), .5)
        self.assertEqual(score("pseudo_label_accuracy", *args, pseudo_label_audit=audit), .5)
        self.assertEqual(score("audit_formula", *args, "correct/pool_size", pseudo_label_audit=audit), .25)
        self.assertAlmostEqual(score("probability_formula", *args, "1-p_true", probabilities=probabilities), .4)
        with self.assertRaisesRegex(ValueError, "无定义"):
            score("pseudo_label_accuracy", *args, pseudo_label_audit={"pool_size": 3, "targets": [], "predictions": []})
        with self.assertRaisesRegex(ValueError, "概率"):
            score("ece", *args, probabilities=[[.2, .9], [.4, .6]])
        self.assertEqual(validate_metrics({"brier_score": {"recipe": "brier_score", "direction": "minimize"}},
                                         "classification"), {"brier_score": [0, 2]})

    def test_schema_requires_masked_training_pool_for_audit_metrics(self):
        """选用伪标签指标必须同时登记训练集的标注比例。"""
        from scientist_core.contracts.loader import ContractError
        config = {"task_type": "classification", "dataset": {"ref": "digits", "source": "builtin:sklearn.digits",
                  "format": "csv", "target": "target"}, "metrics": {"coverage": {"recipe": "pseudo_label_coverage",
                                                                                "direction": "maximize"}}}
        with self.assertRaises(ContractError):
            validate_artifact("generated_plan", config)
        validate_artifact("generated_plan", {**config, "audit_labeled_fraction": .1})
