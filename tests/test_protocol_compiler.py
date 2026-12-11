"""Protocol compiler validates design invariants and preregistered statistics."""
from __future__ import annotations

import unittest

from scientist_core.research.protocol_compiler import compile_protocol, default_statistical_plan, protocol_issues
from tests.test_research_manager import experiment, plan_fixture


class ProtocolCompilerTests(unittest.TestCase):
    def test_compiles_generic_paired_steps_and_reports_reusable_diagnostics(self):
        spec = experiment("CONFIRMATION", [42, 43, 44])
        spec["experimental_procedure"] = {
            "baseline": {"description": "Fit comparator", "steps": [
                {"operation": "fit_estimator", "method": "tree", "input": ["training_fold", "training_labels"],
                 "output": "model"},
                {"operation": "predict", "method": "tree", "input": ["model", "evaluation_fold"],
                 "output": "predictions"},
            ]},
            "candidate": {"description": "Apply intervention", "steps": [
                {"operation": "fit_estimator", "method": "tree", "input": ["training_fold", "training_labels"],
                 "output": "candidate_model"},
                {"operation": "predict", "method": "tree", "input": ["candidate_model", "evaluation_fold"],
                 "output": "candidate_predictions"},
            ]},
        }
        spec["statistical_plan"] = default_statistical_plan(spec)
        compiled = compile_protocol(spec, plan_fixture()["hypotheses"][0],
                                    {"accuracy": "maximize", "macro_f1": "maximize"})
        self.assertEqual(compiled["status"], "PASSED")
        self.assertEqual(compiled["checks"][-1]["check"], "statistical_plan")
        self.assertEqual(compiled["step_outputs"]["candidate"], ["candidate_model", "candidate_predictions"])

    def test_reports_missing_statistical_plan_and_mismatched_execution_arms(self):
        spec = experiment("CONFIRMATION", [42, 43, 44])
        plan = plan_fixture()["hypotheses"][0]
        compilation = compile_protocol(spec, plan, {})
        fields = {row["field"] for row in protocol_issues(compilation)}
        self.assertIn("statistical_plan", fields)
        spec["statistical_plan"] = default_statistical_plan(spec)
        spec["experimental_procedure"] = {
            arm: {"steps": [{"operation": "fit_estimator", "method": "same",
                            "input": ["training_fold", "training_labels"], "output": "model"}]}
            for arm in ("baseline", "candidate")
        }
        compilation = compile_protocol(spec, plan, {})
        self.assertTrue(any(row["field"] == "experimental_procedure.candidate.steps"
                            for row in protocol_issues(compilation)))

    def test_generated_audit_pool_is_a_registered_training_input_with_protected_labels(self):
        """声明训练折隐藏标签审计池时提供受限别名，禁止伪标签训练读取审计真值。"""
        spec = experiment("CONFIRMATION", [42, 43, 44])
        spec["executor_id"] = "python.generated.v1"
        spec["generated_plan"] = {"audit_labeled_fraction": 0.5}
        spec["statistical_plan"] = default_statistical_plan(spec)
        spec["experimental_procedure"] = {
            "baseline": {"steps": [
                {"operation": "fit_estimator", "method": "tree",
                 "input": ["training_fold", "training_labels"], "output": "model"},
                {"operation": "predict", "method": "tree", "input": ["model", "evaluation_fold"],
                 "output": "predictions"},
            ]},
            "candidate": {"steps": [
                {"operation": "custom", "phase": "training", "method": "pseudo_label",
                 "definition": "Train from labeled and unlabeled rows inside the training fold.",
                 "input": ["training_fold", "training_labels", "unlabeled_pool"],
                 "output": "candidate_model", "parameters": {"produces_model": True},
                 "diagnostics": ["Record pseudo-label coverage."]},
                {"operation": "score", "method": "audit", "input": ["audit_subset", "audit_labels"],
                 "output": "audit_scores"},
                {"operation": "predict", "method": "tree", "input": ["candidate_model", "evaluation_fold"],
                 "output": "candidate_predictions"},
            ]},
        }

        compiled = compile_protocol(spec, plan_fixture()["hypotheses"][0],
                                    {"accuracy": "maximize", "macro_f1": "maximize"})

        lineage = next(item for item in compiled["checks"] if item["check"] == "data_lineage")
        self.assertEqual(lineage["status"], "PASS")
        self.assertEqual(compiled["registered_inputs"], {
            "unlabeled_pool": ["training"], "audit_subset": ["training"], "audit_labels": ["reference"],
            "labeled_subset": ["training"], "labeled_subset_labels": ["training"],
        })
        bad = spec["experimental_procedure"]["candidate"]["steps"][0]
        bad["input"].append("audit_labels")
        compiled = compile_protocol(spec, plan_fixture()["hypotheses"][0],
                                    {"accuracy": "maximize", "macro_f1": "maximize"})
        issues = protocol_issues(compiled)
        self.assertTrue(any("留出集标签只供独立评分" in row["reason"] for row in issues))

    def test_split_outputs_replace_generated_pool_aliases(self):
        """协议内部拆分生成未标注池时不与 Worker 的隐式池别名重复。"""
        spec = experiment("CONFIRMATION", [42, 43, 44])
        spec["executor_id"] = "python.generated.v1"
        spec["generated_plan"] = {"audit_labeled_fraction": 0.5}
        spec["statistical_plan"] = default_statistical_plan(spec)
        spec["experimental_procedure"] = {
            "baseline": {"steps": [
                {"operation": "fit_estimator", "method": "tree",
                 "input": ["training_fold", "training_labels"], "output": "model"},
                {"operation": "predict", "method": "tree", "input": ["model", "evaluation_fold"],
                 "output": "predictions"},
            ]},
            "candidate": {"steps": [
                {"operation": "split", "method": "partition_labeled_and_unlabeled",
                 "input": ["training_fold", "training_labels"], "output": "labeled_subset",
                 "additional_outputs": ["labeled_subset_labels", "unlabeled_pool"]},
                {"operation": "custom", "phase": "training", "method": "pseudo_label",
                 "definition": "Train from labeled and unlabeled rows inside the training fold.",
                 "input": ["labeled_subset", "labeled_subset_labels", "unlabeled_pool"],
                 "output": "candidate_model", "parameters": {"produces_model": True},
                 "diagnostics": ["Record pseudo-label coverage."]},
                {"operation": "predict", "method": "tree", "input": ["candidate_model", "evaluation_fold"],
                 "output": "candidate_predictions"},
            ]},
        }

        compiled = compile_protocol(spec, plan_fixture()["hypotheses"][0],
                                    {"accuracy": "maximize", "macro_f1": "maximize"})

        self.assertNotIn("unlabeled_pool", compiled["registered_inputs"])
        lineage = next(item for item in compiled["checks"] if item["check"] == "data_lineage")
        self.assertEqual(lineage["status"], "PASS")
