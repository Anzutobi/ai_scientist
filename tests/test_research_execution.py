"""使用已有 SupervisorSystem 的已登记分类评价器做真实本地闭环。"""
from __future__ import annotations

from pathlib import Path
from importlib.util import find_spec
import os
import sys
import tempfile
import unittest
import json

ROOT = Path(__file__).resolve().parents[1]
SUPERVISOR_ROOT = Path(os.environ.get("SCIENTIST_SUPERVISOR_ROOT", ROOT.parents[1] / "SupervisorSystem"))
sys.path.insert(0, str(ROOT / "src"))

from scientist_core.research.execution import SupervisorAdapter
from scientist_core.research.worker_agent import source_for


@unittest.skipUnless(
    find_spec("sklearn") and (SUPERVISOR_ROOT / "src/supervisor/gateway/tool_gateway.py").is_file(),
    "需要同级的 SupervisorSystem 项目",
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

            adapter = SupervisorAdapter(SUPERVISOR_ROOT, worker_chat=fake_worker_chat)
            result = adapter.execute("2026-11-30-001", spec, directory)
            self.assertEqual(result["verification_status"], "VERIFIED")
            self.assertEqual(len(result["cells"]), 2)
            self.assertTrue(result["evaluation_ids"])
            self.assertEqual(len(worker_calls), 1)
            self.assertTrue(all(cell["metrics"]["accuracy"] >= 0 for cell in result["cells"]))
            self.assertEqual(result["metrics"]["n_seeds"], 1.0)
            restored = adapter.collect(directory, spec)
            self.assertEqual(result, restored)


if __name__ == "__main__":
    unittest.main()
