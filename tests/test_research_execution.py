"""使用已有 SupervisorSystem 的已登记分类评价器做真实本地闭环。"""
from __future__ import annotations

from pathlib import Path
from importlib.util import find_spec
import sys
import tempfile
import unittest
import json

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scientist_core.research.execution import SupervisorAdapter
from scientist_core.research.resources import scale_experiment_split
from scientist_core.analysis.error_analysis import ErrorAnalysisService
from scientist_core.contracts.loader import read_json, write_json_atomic
from scientist_core.research.intent import MODE_PATH, SOLUTION_OPTIMIZATION
from scientist_core.research.worker_agent import source_for
from scientist_core.supervisor.registry import BUNDLED_SUPERVISOR


class PilotSamplingTests(unittest.TestCase):
    def test_small_stratified_sample_expands_and_records_why(self):
        """极小类别至少在两组划分中出现，抽样比例不足时记入执行记录。"""
        spec = {"experiment_kind": "PILOT", "pilot_sample_fraction": 0.2}
        targets = [0] * 8 + [1] * 3
        train, evaluation, counts = scale_experiment_split(
            spec, 42, [0, 1, 2, 3, 4, 8, 9], [5, 6, 7, 10], strata=targets,
        )
        self.assertEqual(sorted(targets[i] for i in train), [0, 0, 1, 1])
        self.assertEqual(sorted(targets[i] for i in evaluation), [0, 1])
        self.assertEqual(len(counts["adjustments"]), 2)
        self.assertTrue(set(train).isdisjoint(evaluation))


@unittest.skipUnless(
    find_spec("sklearn"), "需要 scikit-learn",
)
class ResearchExecutionIntegrationTests(unittest.TestCase):
    """保证科研训练产物确实经过 Supervisor 运行时核验。"""

    def test_cpu_pilot_produces_two_gate_approved_supervised_runs(self):
        """执行配对 Iris 基线和处理方法，复核评价器记录、ArtifactGate 和 Ledger。"""
        spec = {
            "schema_version": 1, "experiment_id": "EXP001-H1",
            "hypothesis_id": "H1", "experiment_kind": "PILOT",
            "research_question": "Does standardized KNN improve Iris classification accuracy?",
            "executor_id": "iris_knn", "dataset_ref": "sklearn.iris",
            "split_ref": "stratified-holdout-v1", "baseline_ref": "knn.raw",
            "method_ref": "knn.standardized", "evaluator_ref": "builtin.classification.v1",
            "primary_metric": "accuracy", "secondary_metrics": ["macro_f1"], "min_effect": 0.02,
            "seeds": [42],
            "resource_budget": {"max_wall_seconds": 120, "max_evaluator_calls": 2},
            "controls": {"same_data_split": True, "paired_seed": True},
            "promotion_conditions": ["Accuracy change clears 0.02."],
            "stop_conditions": ["Stop on an integrity failure."],
            "source_plan_version": "RP_v1",
        }
        with tempfile.TemporaryDirectory(prefix="scientist-supervisor-integration-") as name:
            directory = Path(name) / "2026-11-30-001-EXP001-H1-R01"
            worker_calls = []

            def fake_worker_chat(messages, *, timeout):
                self.assertGreater(timeout, 0)
                worker_calls.append(messages)
                request = json.loads(messages[-1]["content"])
                return {
                    "baseline": source_for(request["baseline_method"]),
                    "candidate": source_for(request["candidate_method"]),
                }

            write_json_atomic(Path(name) / MODE_PATH, {"mode": SOLUTION_OPTIMIZATION, "reason": "实测候选方案"})
            adapter = SupervisorAdapter(BUNDLED_SUPERVISOR, worker_chat=fake_worker_chat, input_run=Path(name))
            result = adapter.execute("2026-11-30-001", spec, directory)
            self.assertEqual(result["verification_status"], "VERIFIED")
            self.assertRegex(result["pilot_comparison_sha256"], r"^[0-9a-f]{64}$")
            self.assertEqual(len(result["cells"]), 2)
            self.assertTrue(result["evaluation_ids"])
            self.assertEqual(len(worker_calls), 1)
            self.assertTrue(all(cell["metrics"]["accuracy"] >= 0 for cell in result["cells"]))
            self.assertEqual(result["metrics"]["n_seeds"], 1.0)
            restored = adapter.collect(directory, spec)
            self.assertEqual(result, restored)
            analysis_node = {"run_id": result["run_id"], "status": "VERIFIED", "spec": spec, "result": result}
            record = ErrorAnalysisService().analyze(directory, analysis_node)
            receipt = adapter.verify_analysis_artifacts(directory / "analysis" / "error_analysis")
            self.assertEqual(record["verification_status"], "VERIFIED")
            self.assertEqual(receipt["artifact_state"], "APPROVED")

            (directory / "cell-01-candidate/worker/predictions.json").unlink()
            self.assertEqual(adapter.collect(directory, spec), result)
            record = ErrorAnalysisService().analyze(directory, analysis_node)
            stats = read_json(directory / "analysis/error_analysis/stats.json")
            self.assertEqual(record["status"], "LIMITED")
            self.assertFalse(stats["sample_level_available"])
            self.assertEqual(adapter.verify_analysis_artifacts(directory / "analysis/error_analysis")["artifact_state"],
                             "APPROVED")

    def test_regression_uses_registered_evaluator_and_keeps_targets_out_of_worker_inputs(self):
        """训练岭回归和随机森林，核对 MAE 的改善方向与 Supervisor 的评价。"""
        spec = {
            "schema_version": 1, "experiment_id": "EXP001-H1", "hypothesis_id": "H1",
            "experiment_kind": "PILOT", "research_question": "Can a forest improve a regression baseline?",
            "executor_id": "sklearn.diabetes.v1", "dataset_ref": "sklearn.diabetes",
            "task_type": "regression", "split_ref": "paired-holdout-v1",
            "baseline_ref": "regression.ridge", "method_ref": "regression.random_forest",
            "evaluator_ref": "builtin.regression.v1", "primary_metric": "mae",
            "secondary_metrics": ["rmse"], "metric_directions": {"mae": "minimize", "rmse": "minimize"},
            "seeds": [42], "min_effect": 2.5,
            "resource_budget": {"max_wall_seconds": 120, "max_evaluator_calls": 2},
            "controls": {"same_data_split": True, "paired_seed": True},
            "promotion_conditions": ["Assess MAE improvement in its original units."],
            "stop_conditions": ["Stop when the evaluation budget is exhausted."],
            "source_plan_version": "RP_v1",
        }
        with tempfile.TemporaryDirectory(prefix="scientist-regression-") as name:
            directory = Path(name) / "regression-pilot"
            def regression_worker(messages, *, timeout):
                """为回归候选选择登记范围内的具体模型参数。"""
                request = json.loads(messages[-1]["content"])
                self.assertIn(100, request["candidate_parameter_options"]["n_estimators"])
                self.assertEqual(request["task_type"], "regression")
                return {
                    "baseline": request["baseline_template"],
                    "candidate": request["candidate_template"].replace("n_estimators=50", "n_estimators=100"),
                }

            adapter = SupervisorAdapter(BUNDLED_SUPERVISOR, worker_chat=regression_worker)
            result = adapter.execute("regression-research", spec, directory)
            self.assertEqual(result["verification_status"], "VERIFIED")
            implementation = read_json(directory / "worker_implementation.json")
            self.assertEqual(implementation["provider"], "model")
            self.assertEqual(implementation["arms"]["candidate"]["parameters"]["params"]["n_estimators"], 100)
            self.assertAlmostEqual(result["metrics"]["improvement_mae"], -result["metrics"]["delta_mae"])
            for arm in ("baseline", "candidate"):
                cell = directory / f"cell-01-{arm}"
                data = read_json(cell / "worker/training_data.json")
                self.assertNotIn("evaluation_targets", data)
                self.assertNotIn("targets", data)
                self.assertIn("targets", read_json(cell / "evaluator_input.json"))
                self.assertEqual(read_json(cell / "receipt.json")["state"], "APPROVED")


if __name__ == "__main__":
    unittest.main()
