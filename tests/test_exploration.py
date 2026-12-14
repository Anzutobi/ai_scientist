"""Tests for fine-grained exploration actions and plans."""
from __future__ import annotations

from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scientist_core.contracts.loader import validate_artifact
from scientist_core.research.planner import ResearchPlanner
from scientist_core.research.exploration import (
    build_candidates,
    build_diagnosis,
    build_outcome,
    build_plan,
    recent_actions,
    select_action,
    to_protocol_change,
    validate_action,
    validate_plan,
)


def diagnosis(bottleneck: str = "PARAMETER") -> dict:
    """A verified diagnosis with one concrete target."""
    return build_diagnosis(
        {
            "scientific_status": "INCONCLUSIVE",
            "recommended_action": "REVISE_EXPERIMENT",
            "reasoning_summary": "Pilot is below target but a parameter factor is plausible.",
            "limitations": ["One seed only."],
        },
        {"findings": [{"finding_id": "F1", "category": "analysis_factor"}]},
        {"candidate_targets": ["fit"], "evidence_ids": ["evaluation-1"]},
    )


def spec() -> dict:
    """Minimal experiment spec containing one parameterised candidate step."""
    return {
        "baseline_ref": "knn.raw",
        "evaluator_ref": "builtin.classification.v1",
        "primary_metric": "accuracy",
        "min_effect": 0.02,
        "metric_directions": {"accuracy": "maximize"},
        "experimental_procedure": {
            "baseline": {
                "description": "Fit a raw estimator.",
                "steps": [
                    {"operation": "fit_estimator", "input": ["x"], "output": "fit",
                     "method": "knn", "parameters": {"C": 1.0}},
                ],
            },
            "candidate": {
                "description": "Fit a candidate estimator.",
                "steps": [
                    {"operation": "fit_estimator", "input": ["x"], "output": "fit",
                     "method": "knn", "parameters": {"C": 1.0}},
                ],
            },
        },
    }


def context() -> dict:
    """Context that makes a parameter search executable."""
    return {
        "spec": spec(),
        "parent_run_id": "run-1",
        "decision_id": "DEC-run-1",
        "baseline_artifact_id": "knn.raw",
        "evaluation_protocol_id": "builtin.classification.v1",
        "primary_metric": "accuracy",
        "direction": "maximize",
        "min_effect": 0.02,
        "parameter_values": {"fit.C": [0.5, 0.8]},
        "budget": {"remaining_experiment_cells": 4, "remaining_wall_seconds": 600,
                   "remaining_api_usd": 1.0},
    }


class ExplorationSchemaTests(unittest.TestCase):
    def test_unknown_action_type_is_rejected(self):
        errors = validate_action({"action_type": "MAGIC", "target": "fit"})
        self.assertTrue(any("unknown action_type" in item for item in errors))

    def test_parameter_search_requires_values(self):
        action = {
            "action_id": "A1", "action_type": "PARAMETER_SEARCH", "target": "fit",
            "rationale": "Explore the regularisation strength.", "evidence_ids": ["e1"],
            "preconditions": [], "parameters": {"parameter": "fit.C", "values": []},
            "expected_observation": "delta", "estimated_cost": {"experiments": 1},
            "risk_level": "LOW", "predicted_improvement": 3,
            "predicted_information_gain": 3, "predicted_regression_risk": 2,
        }
        self.assertTrue(any("values" in item for item in validate_action(action)))

    def test_build_candidates_profile_when_unclear(self):
        unclear = build_diagnosis(
            {"scientific_status": "INCONCLUSIVE", "recommended_action": "REVISE_EXPERIMENT",
             "reasoning_summary": "No clear root cause is available yet."},
            {"findings": []},
            {"candidate_targets": [], "evidence_ids": []},
        )
        candidates = build_candidates(unclear, {"spec": spec()})
        self.assertEqual(candidates[0]["action_type"], "PROFILE")
        self.assertIn("PROFILE", {item["action_type"] for item in candidates})


class ExplorationSelectionTests(unittest.TestCase):
    def test_parameter_search_maps_to_protocol_change(self):
        candidates = build_candidates(diagnosis(), context())
        selected = select_action(candidates, history=[], budget=context()["budget"])
        self.assertIsNotNone(selected)
        self.assertEqual(selected["action_type"], "PARAMETER_SEARCH")
        change = to_protocol_change(selected, spec())
        self.assertIsNotNone(change)
        self.assertEqual(change["field_path"], "experimental_procedure")
        step = change["proposed_value"]["candidate"]["steps"][0]
        self.assertEqual(step["parameters"]["C"], 0.5)

    def test_over_budget_and_duplicate_are_filtered(self):
        candidates = build_candidates(diagnosis(), context())
        for item in candidates:
            item["estimated_cost"] = {"experiments": 99, "wall_minutes": 1, "api_usd": 0}
        self.assertIsNone(select_action(candidates, history=[], budget=context()["budget"]))

        candidates = build_candidates(diagnosis(), context())
        history = [{"action_type": candidates[0]["action_type"],
                    "target": candidates[0]["target"]}]
        self.assertIsNone(select_action(candidates, history=history, budget=context()["budget"]))

    def test_plan_passes_schema_and_records_outcome(self):
        candidates = build_candidates(diagnosis(), context())
        selected = select_action(candidates, history=[], budget=context()["budget"])
        plan = build_plan(selected, diagnosis=diagnosis(), context=context(), candidates=candidates)
        self.assertEqual(validate_plan(plan), [])
        validate_artifact("exploration_plan", plan)

        outcome = build_outcome(
            plan,
            run_id="run-2",
            result={"verification_status": "VERIFIED"},
            assessment={"verification_status": "VERIFIED", "scientific_status": "PRELIMINARY_SUPPORT",
                        "recommended_action": "PROMOTE_TO_FEASIBILITY",
                        "metrics": {"delta_accuracy": 0.03, "candidate_accuracy": 0.83}},
        )
        self.assertEqual(outcome["metric_deltas"], {"delta_accuracy": 0.03})
        history = recent_actions([{"run_id": "run-2", "exploration_plan": plan,
                                   "exploration_outcome": outcome}])
        self.assertEqual(history[0]["action_type"], "PARAMETER_SEARCH")


class ExplorationPlannerTests(unittest.TestCase):
    def test_planner_attaches_a_valid_plan_to_revise_decision(self):
        """REVISE_EXPERIMENT is refined into one executable exploration action."""
        def chat(messages):
            return {
                "proposed_action": "REVISE_EXPERIMENT",
                "target_hypothesis_id": None,
                "reason": "Pilot is inconclusive; run one concrete parameter probe.",
                "evidence_refs": ["evaluation-1"],
                "required_checks": [],
                "user_approval_required": False,
            }

        planner = ResearchPlanner(chat, exploration_enabled=True)
        assessment = {
            "run_id": "run-0001", "verification_status": "VERIFIED",
            "scientific_status": "INCONCLUSIVE", "recommended_action": "REVISE_EXPERIMENT",
            "supporting_evidence_ids": ["evaluation-1"], "contradicting_evidence_ids": [],
            "pilot_evidence_ids": [], "metrics": {},
            "reasoning_summary": "Pilot is below target but a parameter factor is plausible.",
            "limitations": ["One seed only."],
        }
        decision = planner.propose_research_decision(
            assessment,
            {
                "hypothesis_id": "H1", "experiment_id": "EXP001-H1",
                "experiment_kind": "PILOT", "source_hypothesis": {"hypothesis_id": "H1"},
                "allowed_derived_ids": [], "experiment_spec": spec(),
                "analysis_report": {"findings": [{"finding_id": "F1",
                                                  "category": "analysis_factor"}]},
                "exploration_history": [], "parameter_values": {"fit.C": [0.5]},
                "dossier_outcome": "VERIFIED_RESULT",
            },
            [], [], {"remaining_experiment_cells": 4, "remaining_wall_seconds": 600,
                     "remaining_api_usd": 1.0},
        )
        self.assertIn("exploration", decision)
        self.assertEqual(validate_plan(decision["exploration"]), [])
        self.assertIsNotNone(decision["exploration"]["action"]["protocol_change_request"])
        validate_artifact("research_decision", decision)

    def test_planner_keeps_legacy_path_when_disabled(self):
        """The old decision shape remains available when exploration is off."""
        planner = ResearchPlanner(
            lambda messages: {
                "proposed_action": "TERMINATE_BRANCH", "target_hypothesis_id": None,
                "reason": "The registered budget cannot test the claim.",
                "evidence_refs": ["evaluation-1"], "required_checks": [],
                "user_approval_required": False,
            },
            exploration_enabled=False,
        )
        assessment = {
            "run_id": "run-0001", "verification_status": "VERIFIED",
            "scientific_status": "INCONCLUSIVE", "recommended_action": "TERMINATE_INCONCLUSIVE",
            "supporting_evidence_ids": ["evaluation-1"], "contradicting_evidence_ids": [],
            "pilot_evidence_ids": [], "metrics": {},
            "reasoning_summary": "The registered budget cannot test the claim.",
        }
        decision = planner.propose_research_decision(
            assessment,
            {"hypothesis_id": "H1", "experiment_id": "EXP001-H1", "experiment_kind": "PILOT",
             "source_hypothesis": {"hypothesis_id": "H1"}, "allowed_derived_ids": [],
             "dossier_outcome": "VERIFIED_RESULT"},
            [], [], {"remaining_experiment_cells": 4, "remaining_wall_seconds": 600,
                     "remaining_api_usd": 1.0},
        )
        self.assertNotIn("exploration", decision)


if __name__ == "__main__":
    unittest.main()
