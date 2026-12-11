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
