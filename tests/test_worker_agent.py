"""受限 Worker Agent 的实现映射、可见数据与安全边界测试。"""
from __future__ import annotations

import sys
from importlib.util import find_spec
from pathlib import Path
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scientist_core.contracts.loader import read_json
from scientist_core.research.protocol_management import ProtocolChangeRequested
from scientist_core.research.worker_agent import WorkerError, compile_source, prepare_implementation, source_for
from scientist_core.research.worker import train_cell


class WorkerAgentTests(unittest.TestCase):
    """确认 Worker 输出局限在实验目录及登记的 sklearn 模板。"""

    @unittest.skipUnless(find_spec("sklearn"), "需要 research 依赖")
    def test_worker_prompt_shares_no_evaluation_labels_and_template_is_fixed(self):
        """模型只收到方法 ID，受控训练器接收特征和训练标签。"""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            spec = {
                "baseline_ref": "knn.raw",
                "method_ref": "knn.standardized",
                "experiment_kind": "PILOT",
            }
            captured = {}

            def fake_chat(messages):
                captured["payload"] = messages[-1]["content"]
                return {
                    "baseline": source_for("knn.raw"),
                    "candidate": source_for("knn.standardized"),
                }

            prepare_implementation(root, spec, fake_chat)
            self.assertNotIn("evaluation_labels", captured["payload"])
            self.assertNotIn('"labels"', captured["payload"])
            self.assertEqual(read_json(root / "worker_implementation.json")["provider"], "model")

            cell = root / "worker"
            cell.mkdir()
            (cell / "generated_experiment.py").write_text(source_for("knn.standardized"), encoding="utf-8")
            from scientist_core.contracts.loader import write_json_atomic

            write_json_atomic(cell / "experiment_spec.json", {
                "method_ref": "knn.standardized", "seed": 42, "experiment_kind": "PILOT",
                "implementation": {"method": "knn.standardized", "standardize": True,
                                   "weights": "uniform", "neighbors": 5},
            })
            write_json_atomic(cell / "training_data.json", {
                "training_features": [[1, 0], [0, 1], [5, 0], [0, 5], [3, 4]],
                "training_labels": [0, 0, 1, 1, 1],
                "evaluation_features": [[0.9, 0.1], [0.1, 0.9]],
                "evaluation_ids": ["a", "b"],
                "dataset_sha256": "fixture", "split_sha256": "fixture-split",
            })
            train_cell(cell)
            output = read_json(cell / "predictions.json")
            self.assertEqual(output["sample_ids"], ["a", "b"])
            training = read_json(cell / "training.json")
            self.assertEqual(training["method"], "knn.standardized")
            self.assertEqual(len(training["worker_sha256"]), 64)

    def test_rejects_changes_and_code(self):
        """拒绝训练参数变更和不属于配置契约的源码字段。"""
        spec = {"baseline_ref": "knn.raw", "method_ref": "knn.standardized"}
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = source_for("knn.standardized")
            for change in (source.replace("neighbors=5", "neighbors=7"), source + "\nprint(1)"):
                result = {"baseline": source_for("knn.raw"), "candidate": change}
                with self.assertRaises(WorkerError):
                    prepare_implementation(root, spec, lambda _: result)
                self.assertFalse((root / "worker_implementation.json").exists())

    def test_worker_can_choose_bounded_candidate_parameters(self):
        """Worker 可在登记模型族内提出参数，不能将分类器用于回归。"""
        source = "model = Ridge(alpha=10)"
        self.assertEqual(compile_source(source, "regression.ridge", "regression")["params"]["alpha"], 10)
        with self.assertRaises(WorkerError):
            compile_source(source, "regression.ridge", "classification")
        with self.assertRaises(WorkerError):
            compile_source("model = Ridge(alpha=[])", "regression.ridge", "regression")

    def test_registered_worker_can_request_a_reviewed_protocol_change(self):
        """Worker 只能提交字段和原因，Manager 收到请求后暂停当前运行。"""
        spec = {"baseline_ref": "knn.raw", "method_ref": "knn.standardized",
                "protocol_binding": {"version": 1}}
        request = {"protocol_change": {
            "reason": "执行时间不足以完成配对训练。",
            "field_path": "resource_budget.max_wall_seconds", "proposed_value": 240,
        }}
        with tempfile.TemporaryDirectory() as temporary:
            with self.assertRaises(ProtocolChangeRequested) as caught:
                prepare_implementation(Path(temporary), spec, lambda _: request)
            self.assertEqual(caught.exception.request["field_path"], "resource_budget.max_wall_seconds")
            self.assertEqual(caught.exception.request["proposed_value"], 240)


if __name__ == "__main__":
    unittest.main()
