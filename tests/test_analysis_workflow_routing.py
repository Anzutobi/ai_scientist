"""Verify the order and boundaries of post-experiment analysis and Planner decisions."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from scientist_core.contracts.loader import now_iso, read_json
from scientist_core.research.execution import ExecutionError
from scientist_core.research.manager import ExperimentManager
from scientist_core.research.planner import PlannerError, ResearchPlanner
from scientist_core.supervisor import AnalysisArtifactGate, Ledger
from tests.test_error_analysis import verified_run


class AnalysisRoutingTests(unittest.TestCase):
    def test_planner_may_approve_or_skip_a_diagnostic_question(self):
        for decision in ("RUN", "SKIP"):
            with self.subTest(decision=decision), tempfile.TemporaryDirectory() as name:
                root = Path(name)
                directory, node = verified_run(root)
                order = []

                def gate(folder):
                    order.append("diagnostic gate")
                    task = read_json(folder / "analysis_task.json")
                    record = read_json(folder / "analysis_record.json")
                    supervisor = folder / "supervisor"
                    supervisor.mkdir()
                    return AnalysisArtifactGate(supervisor, folder, task, {
                        "source_sha256": record["source_sha256"], "max_artifact_bytes": 20_000_000,
                    }, Ledger(supervisor)).validate(record)

                def review(_, diagnostics):
                    order.append("Planner review")
                    question = diagnostics["exploration_questions"][0]
                    return {"decision": decision, "reason": "Reviewed diagnostic evidence", **question}

                def explore(*args):
                    order.append("Worker")
                    raise ExecutionError("FAILED_CONDITIONS", "test container not configured")

                planner = Mock(plan_exploratory_analysis=review)
                supervisor = Mock(verify_analysis_artifacts=gate, explore_diagnostic=explore)
                manager = ExperimentManager(root, {"created_at": now_iso()}, {"budget": {"max_wall_minutes": 10}},
                                            planner, supervisor)
                manager._save = Mock()
                diagnostics, outcome = manager._analyze_verified_run({"research_id": "2026-12-04-001"},
                                                                     directory, node)
                self.assertIn("metrics", diagnostics)
                self.assertEqual(order, ["diagnostic gate", "Planner review"] + (["Worker"] if decision == "RUN" else []))
                self.assertEqual(outcome["status"], "UNAVAILABLE" if decision == "RUN" else "SKIPPED")
                manager._analyze_verified_run({"research_id": "2026-12-04-001"}, directory, node)
                self.assertEqual(order.count("diagnostic gate"), 1)
                self.assertLessEqual(order.count("Worker"), 1)

    def test_aggregate_only_diagnostics_skip_exploration_review(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            directory, node = verified_run(root)
            for cell in directory.glob("cell-*-candidate"):
                (cell / "evaluator/reference.json").unlink()
            supervisor = Mock()
            def gate(folder):
                task, record = (read_json(folder / name) for name in ("analysis_task.json", "analysis_record.json"))
                approval = folder / "supervisor"
                approval.mkdir()
                return AnalysisArtifactGate(approval, folder, task, {
                    "source_sha256": record["source_sha256"], "max_artifact_bytes": 20_000_000,
                }, Ledger(approval)).validate(record)
            supervisor.verify_analysis_artifacts = gate
            planner = Mock()
            manager = ExperimentManager(root, {"created_at": now_iso()}, {"budget": {"max_wall_minutes": 10}},
                                        planner, supervisor)
            manager._save = Mock()
            diagnostics, outcome = manager._analyze_verified_run({"research_id": "2026-12-04-001"},
                                                                 directory, node)
            self.assertFalse(diagnostics["sample_level_available"])
            self.assertIsNone(outcome)
            planner.plan_exploratory_analysis.assert_not_called()
            supervisor.explore_diagnostic.assert_not_called()

    def test_planner_cannot_substitute_a_question(self):
        planner = ResearchPlanner(lambda _: {"decision": "RUN", "reason": "specific", "question_id": "unlisted"})
        with self.assertRaisesRegex(PlannerError, "candidate"):
            planner.plan_exploratory_analysis({}, {"exploration_questions": [{"question_id": "listed"}]})
