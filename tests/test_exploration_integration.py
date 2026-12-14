"""Manager-side validation of fine-grained exploration plans."""
from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scientist_core.research.exploration import (
    build_candidates,
    build_diagnosis,
    build_plan,
    select_action,
)
from scientist_core.research.manager import ExperimentManager


def spec() -> dict:
    """Minimal PilotSpec with one parameterised procedure step."""
    return {
        "experiment_kind": "PILOT",
        "baseline_ref": "knn.raw",
        "evaluator_ref": "builtin.classification.v1",
        "primary_metric": "accuracy",
        "min_effect": 0.02,
        "metric_directions": {"accuracy": "maximize"},
        "experimental_procedure": {
            "baseline": {
                "description": "Fit a raw estimator.",
                "steps": [{"operation": "fit_estimator", "input": ["x"], "output": "fit",
                           "method": "knn", "parameters": {"C": 1.0}}],
            },
            "candidate": {
                "description": "Fit a candidate estimator.",
                "steps": [{"operation": "fit_estimator", "input": ["x"], "output": "fit",
                           "method": "knn", "parameters": {"C": 1.0}}],
            },
        },
    }


def plan() -> dict:
    """Build a valid PARAMETER_SEARCH exploration plan."""
    diagnosis = build_diagnosis(
        {
            "scientific_status": "INCONCLUSIVE",
            "recommended_action": "REVISE_EXPERIMENT",
            "reasoning_summary": "A parameter factor is plausible but unverified.",
        },
        {"findings": [{"finding_id": "F1", "category": "analysis_factor"}]},
        {"candidate_targets": ["fit"], "evidence_ids": ["evaluation-1"]},
    )
    context = {
        "spec": spec(),
        "parent_run_id": "run-1",
        "decision_id": "DEC-run-1",
        "parameter_values": {"fit.C": [0.5]},
        "budget": {"remaining_experiment_cells": 4, "remaining_wall_seconds": 600,
                   "remaining_api_usd": 1.0},
    }
    candidates = build_candidates(diagnosis, context)
    selected = select_action(candidates, history=[], budget=context["budget"])
    assert selected is not None
    return build_plan(selected, diagnosis=diagnosis, context=context, candidates=candidates)


class ExplorationManagerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        task = {
            "task_id": "test-task",
            "question": "Does scaling improve classifier accuracy?",
            "domain": "machine-learning",
            "background": "A controlled tabular comparison.",
            "deliverables": ["plan"],
            "budget": {"max_wall_minutes": 20, "max_cost_usd": 1.0, "max_experiment_cells": 24},
            "constraints": {"exploration_enabled": True},
        }
        self.manager = ExperimentManager(
            Path(self.temporary.name), {}, task, planner=object(), supervisor=object(),
        )

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_valid_plan_is_accepted(self):
        tree = {"budget": {"cells_used": 0}, "nodes": []}
        hypothesis = {"hypothesis_id": "H1", "baseline_ref": "knn.raw"}
        decision = {"trigger_run_id": "run-1", "decision_id": "DEC-run-1", "exploration": plan()}
        self.assertIsNone(
            self.manager._validate_exploration_plan(tree, hypothesis, spec(), decision)
        )

    def test_over_budget_plan_is_rejected(self):
        tree = {"budget": {"cells_used": 0}, "nodes": []}
        hypothesis = {"hypothesis_id": "H1", "baseline_ref": "knn.raw"}
        invalid = plan()
        invalid["budget"]["max_experiments"] = 99
        decision = {"trigger_run_id": "run-1", "decision_id": "DEC-run-1", "exploration": invalid}
        reason = self.manager._validate_exploration_plan(tree, hypothesis, spec(), decision)
        self.assertIn("budget", reason)

    def test_immutable_field_is_rejected(self):
        tree = {"budget": {"cells_used": 0}, "nodes": []}
        hypothesis = {"hypothesis_id": "H1", "baseline_ref": "knn.raw"}
        invalid = plan()
        invalid["action"]["protocol_change_request"]["field_path"] = "run_id"
        decision = {"trigger_run_id": "run-1", "decision_id": "DEC-run-1", "exploration": invalid}
        reason = self.manager._validate_exploration_plan(tree, hypothesis, spec(), decision)
        self.assertIn("immutable", reason)

    def test_duplicate_action_is_rejected(self):
        valid = plan()
        tree = {"budget": {"cells_used": 0},
                "nodes": [{"run_id": "run-0", "exploration_plan": valid}]}
        hypothesis = {"hypothesis_id": "H1", "baseline_ref": "knn.raw"}
        decision = {"trigger_run_id": "run-1", "decision_id": "DEC-run-1", "exploration": valid}
        reason = self.manager._validate_exploration_plan(tree, hypothesis, spec(), decision)
        self.assertIn("repeats", reason)

    def test_decision_execute_verify_feedback_loop(self):
        """DIAG -> select -> Manager validation -> protocol change -> outcome -> history."""
        from scientist_core.contracts.loader import validate_artifact
        from scientist_core.research.exploration import (
            build_outcome, recent_actions, select_action,
        )

        valid = plan()
        validate_artifact("exploration_plan", valid)
        tree = {"budget": {"cells_used": 0}, "nodes": []}
        hypothesis = {"hypothesis_id": "H1", "baseline_ref": "knn.raw"}
        decision = {"trigger_run_id": "run-1", "decision_id": "DEC-run-1", "exploration": valid}
        self.assertIsNone(
            self.manager._validate_exploration_plan(tree, hypothesis, spec(), decision)
        )

        change = valid["action"]["protocol_change_request"]
        revised = dict(spec())
        revised["experimental_procedure"] = change["proposed_value"]
        self.assertEqual(
            revised["experimental_procedure"]["candidate"]["steps"][0]["parameters"]["C"], 0.5
        )

        outcome = build_outcome(
            valid, run_id="run-2", result={"verification_status": "VERIFIED"},
            assessment={"verification_status": "VERIFIED", "scientific_status": "PRELIMINARY_SUPPORT",
                        "recommended_action": "PROMOTE_TO_FEASIBILITY",
                        "metrics": {"delta_accuracy": 0.03}},
        )
        history = recent_actions([{"run_id": "run-2", "exploration_plan": valid,
                                   "exploration_outcome": outcome}])
        self.assertEqual(history[0]["metric_deltas"], {"delta_accuracy": 0.03})

        diagnosis = build_diagnosis(
            {"scientific_status": "INCONCLUSIVE", "recommended_action": "REVISE_EXPERIMENT",
             "reasoning_summary": "A parameter factor is plausible but unverified."},
            {"findings": [{"finding_id": "F1", "category": "analysis_factor"}]},
            {"candidate_targets": ["fit"], "evidence_ids": ["evaluation-1"]},
        )
        context = {
            "spec": spec(), "parent_run_id": "run-2", "decision_id": "DEC-run-2",
            "parameter_values": {"fit.C": [0.5]},
            "budget": {"remaining_experiment_cells": 4, "remaining_wall_seconds": 600,
                       "remaining_api_usd": 1.0},
        }
        candidates = build_candidates(diagnosis, context)
        self.assertIsNone(select_action(candidates, history=history, budget=context["budget"]))


if __name__ == "__main__":
    unittest.main()
