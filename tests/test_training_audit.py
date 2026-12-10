"""在隔离测试目录复算分类概率和训练池伪标签记录。"""
import json
import os
import time
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scientist_core.contracts.loader import read_json, write_json_atomic
from scientist_core.research.execution import ExecutionError, SupervisorAdapter
from scientist_core.research.generated_worker import (
    GeneratedWorkerError, _prediction_valid, _repair_hint, _review_custom_source, audit_evaluator_inputs, preflight_interventions,
)
from scientist_core.research.resources import GENERATED
from scientist_core.supervisor.registry import BUNDLED_SUPERVISOR
from tests.test_research_manager import experiment


WORKER_SOURCE = '''def predict(train_rows, test_rows, seed, resources):
    hidden = [row for row in train_rows if "target" not in row]
    return {"predictions": [0 for _ in test_rows],
            "probabilities": [[0.75, 0.25] for _ in test_rows],
            "pseudo_labels": [{"sample_id": row["sample_id"], "label": 0} for row in hidden]}
'''


def spec(kind):
    """构造 Pilot 与确认共用的测试协议，两臂均报告固定概率和伪标签。"""
    metrics = {"ece": {"recipe": "ece", "direction": "minimize"},
               "coverage": {"recipe": "pseudo_label_coverage", "direction": "maximize"},
               "correctness": {"recipe": "pseudo_label_accuracy", "direction": "maximize"}}
    plan = {"dataset": {"ref": "binary", "source": "local:binary.csv", "format": "csv", "target": "y"},
            "task_type": "classification", "audit_labeled_fraction": 0.25, "metrics": metrics}
    return {**experiment(kind, [42]), "executor_id": GENERATED, "dataset_ref": "binary",
            "task_type": "classification", "split_ref": "generated-holdout-v1", "primary_metric": "ece",
            "secondary_metrics": ["coverage", "correctness"], "baseline_ref": "base", "method_ref": "new",
            "metric_directions": {key: value["direction"] for key, value in metrics.items()},
            "resource_budget": {"max_wall_seconds": 120, "max_evaluator_calls": 3},
            "evaluator_ref": "generated.metrics.v1", "generated_plan": plan}


class AuditTests(unittest.TestCase):
    """用可手算的二分类输出检查独立评分、训练池分割和恢复核验。"""

    def test_custom_source_review_requires_evidence_for_each_step(self):
        """复现源码改用 PCA 的退修，并校验缺失或重复的步骤依据。"""
        steps = [{"method": "train_tabddpm"}, {"method": "generate_tabddpm"}]
        source = "def predict(rows):\n    return PCA().fit_transform(rows)"
        checks = [{"step": index, "implemented": True, "line": 2, "reason": "检查该步骤的执行路径"}
                  for index in (1, 2)]
        def review(rows):
            def respond(messages, *, timeout):
                self.assertGreater(timeout, 0)
                payload = json.loads(messages[-1]["content"])
                self.assertEqual(payload["steps"], steps)
                self.assertIn("2:     return PCA()", payload["source"])
                return {"checks": rows}
            return _review_custom_source(steps, source, respond, time.monotonic() + 30)
        with self.assertRaisesRegex(GeneratedWorkerError, "train_tabddpm.*第 2 行"):
            review([{**checks[0], "implemented": False, "reason": "用 PCA 替代了去噪训练"}, checks[1]])
        for invalid in (checks[:1], [checks[0], checks[0]], [checks[0], {**checks[1], "line": 3}]):
            with self.assertRaisesRegex(GeneratedWorkerError, "不完整"):
                review(invalid)
        self.assertEqual(review(checks)["checks"], checks)

    def test_missingness_conditions_are_verified_and_reported_separately(self):
        """执行真实 Worker 子进程并核验各条件的配对输入、成绩和重复次数。"""
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "binary.csv").write_text(
                "x,z,y\n" + "".join(f"{i},{i*i},{i % 2}\n" for i in range(120)), encoding="utf-8",
            )
            planned = spec("PILOT")
            config = planned["generated_plan"]
            del config["audit_labeled_fraction"]
            config.update(data_intervention_mode="separate", data_interventions=[
                {"type": "missingness", "mechanism": mechanism, "rate": .3, "scope": "both_folds",
                 "columns": ["z"], **({"driver_column": "x"} if mechanism == "MAR" else {})}
                for mechanism in ("MCAR", "MAR", "MNAR")
            ], metrics={"accuracy": {"recipe": "accuracy", "direction": "maximize"}})
            procedure = {"description": "Fixed prediction fixture", "steps": [
                {"operation": "fit_estimator", "method": "constant", "input": ["training_fold"], "output": "model"},
                {"operation": "predict", "method": "constant", "input": ["model", "evaluation_fold"],
                 "output": "predictions"},
            ]}
            planned.update(primary_metric="accuracy", secondary_metrics=[], metric_directions={"accuracy": "maximize"},
                           control_ref="simple imputation with indicators",
                           experimental_procedure=dict.fromkeys(("baseline", "candidate", "control"), procedure),
                           resource_budget={"max_wall_seconds": 120, "max_evaluator_calls": 1})
            confirmed = {**planned, "experiment_kind": "CONFIRMATION", "seeds": [42, 43, 44]}
            source = "def predict(train_rows, test_rows, seed, resources):\n    return [0] * len(test_rows)\n"
            control_source = ("def predict(train_rows, test_rows, seed, resources):\n"
                              "    return [int(row['x']) % 2 for row in test_rows]\n")

            def respond(messages, **kwargs):
                arm = json.loads(messages[-1]["content"])["arm"]
                return {"source": control_source if arm == "control" else source}

            adapter = SupervisorAdapter(BUNDLED_SUPERVISOR, trusted_generated=True, offline=True,
                                        generated_chat=respond)
            with patch.dict(os.environ, {"SCIENTIST_RESOURCE_ROOT": temporary}):
                pilot = adapter.execute("conditions", planned, root / "pilot")
                result = adapter.execute("conditions", confirmed, root / "confirmed", pilot_directory=root / "pilot")

            self.assertEqual(len(pilot["cells"]), 9)
            preflight = preflight_interventions(root / "pilot", planned)
            self.assertEqual(len(preflight), 3)
            for index, check in enumerate(preflight, 1):
                split = read_json(root / "pilot" / f"cell-{index:02d}-baseline" / "split.json")
                preview = check["diagnostics"][0]
                self.assertNotIn("evaluation_mask", preview)
                self.assertEqual(preview["training_diagnostics"], split["interventions"][0]["training_diagnostics"])
                self.assertEqual(preview["evaluation_diagnostics"], split["interventions"][0]["evaluation_diagnostics"])
            self.assertEqual(len(result["cells"]), 27)
            self.assertEqual(result["verification_status"], "VERIFIED")
            self.assertEqual(result["metrics"]["n_seeds"], 3)
            self.assertEqual(result["metrics"]["control_accuracy"], 1.0)
            from scientist_core.analysis.error_analysis import ErrorAnalysisService

            diagnostics = ErrorAnalysisService().analyze(root / "confirmed", {
                "run_id": result["run_id"], "status": "VERIFIED", "spec": confirmed, "result": result,
            })
            stats = read_json(root / "confirmed/analysis/error_analysis/stats.json")
            self.assertEqual(diagnostics["verification_status"], "VERIFIED")
            self.assertEqual(stats["seed_count"], 3)
            self.assertEqual(stats["analysis_plan"]["test"], "descriptive_only")
            self.assertEqual(len(stats["metrics"]["accuracy"]["paired_by_seed"]), 9)
            self.assertEqual([row["condition"][0]["mechanism"] for row in result["condition_metrics"]],
                             ["MCAR", "MAR", "MNAR"])
            for condition in result["condition_metrics"]:
                self.assertEqual(condition["metrics"]["accuracy"]["paired_delta_sd"], 0.0)
                scores = condition["metrics"]["accuracy"]
                self.assertEqual(scores["control_mean"], 1.0)
                self.assertAlmostEqual(scores["delta_control_mean"], scores["candidate_mean"] - 1.0)
            for index in range(1, 10):
                baseline = root / "confirmed" / f"cell-{index:02d}-baseline"
                for arm in ("candidate", "control"):
                    comparison = root / "confirmed" / f"cell-{index:02d}-{arm}"
                    self.assertEqual(read_json(baseline / "split.json"), read_json(comparison / "split.json"))
                    self.assertEqual(read_json(baseline / "worker/training_data.json"),
                                     read_json(comparison / "worker/training_data.json"))

    def test_worker_cannot_reload_the_full_benchmark(self):
        """实际生成过重载 Wine 全集的代码；应在训练前退回而非计算错误划分的分数。"""
        from scientist_core.research.generated_worker import GeneratedWorkerError, _validate_source

        for source in ("from sklearn.datasets import load_wine", "from sklearn import datasets"):
            with self.assertRaisesRegex(GeneratedWorkerError, "train_rows"):
                _validate_source(source, ["sklearn"])

    def test_prediction_contract_uses_raw_evaluation_features_and_exact_outputs(self):
        """留出行直接是特征字典，且输出只包含声明的辅助字段。"""
        data = {"evaluation_ids": [7, 8], "classes": [0, 1],
                "training_rows": [{"features": {"x": 1}, "target": 0}],
                "output_fields": ["selection_sets"]}
        valid = {"sample_ids": [7, 8], "predictions": [0, 1], "selection_sets": [["x"], ["x"]]}
        self.assertTrue(_prediction_valid(valid, data, "classification"))
        self.assertFalse(_prediction_valid({**valid, "probabilities": [[.8, .2], [.2, .8]]}, data, "classification"))
        hint = _repair_hint(["输出契约错误：辅助字段不符合要求"])
        self.assertIn("不可访问 row['features']", hint)

    def test_collect_and_confirmation_verify_hidden_labels_and_probabilities(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "binary.csv").write_text("x,y\n" + "".join(f"{i},{i % 2}\n" for i in range(120)),
                                             encoding="utf-8")
            adapter = SupervisorAdapter(BUNDLED_SUPERVISOR, trusted_generated=True, offline=True,
                                        generated_chat=lambda *args, **kwargs: {"source": WORKER_SOURCE})
            with patch.dict(os.environ, {"SCIENTIST_RESOURCE_ROOT": temporary}):
                pilot = adapter.execute("audit", spec("PILOT"), root / "pilot")
                confirmed = adapter.execute("audit", spec("CONFIRMATION"), root / "confirmation",
                                            pilot_directory=root / "pilot")
            for result in (pilot, confirmed):
                self.assertEqual(result["verification_status"], "VERIFIED")
                self.assertEqual(result["metrics"]["candidate_coverage"], 1)
                self.assertAlmostEqual(result["metrics"]["candidate_correctness"], .5)
                self.assertAlmostEqual(result["metrics"]["candidate_ece"], .25)
            cell = root / "pilot/cell-01-candidate"
            training = read_json(cell / "worker/training_data.json")
            reference = read_json(cell / "evaluator/reference.json")
            split = read_json(cell / "split.json")
            output = read_json(cell / "worker/predictions.json")
            self.assertTrue(set(reference["audit_ids"]).isdisjoint(split["evaluation_ids"]))
            invalid = (
                {**output, "pseudo_labels": output["pseudo_labels"] * 2},
                {**output, "pseudo_labels": [{"sample_id": split["evaluation_ids"][0], "label": 0}]},
                {**output, "probabilities": [[.2, .2]] * len(output["predictions"])},
                {**output, "probabilities": [[.2, .8]] * len(output["predictions"])},
            )
            for bad in invalid:
                with self.assertRaises(ValueError):
                    audit_evaluator_inputs(bad, training, reference, split)
            with self.assertRaises(ValueError):
                audit_evaluator_inputs(output, training, {**reference, "audit_ids": []}, split)
            write_json_atomic(cell / "worker/predictions.json", invalid[0])
            with self.assertRaises(ExecutionError):
                adapter.collect(root / "pilot", spec("PILOT"))

    def test_hidden_pool_requires_container_in_operator_local_mode(self):
        """实际研究的隐藏标签不能交给具备完整宿主文件访问权的 Worker。"""
        with TemporaryDirectory() as temporary, patch.dict(os.environ, {"SCIENTIST_WORKER_EXECUTION": "local"}):
            adapter = SupervisorAdapter(BUNDLED_SUPERVISOR, offline=True)
            with self.assertRaisesRegex(ExecutionError, "Docker") as failure:
                adapter.execute("audit", spec("PILOT"), Path(temporary) / "pilot")
            self.assertEqual(failure.exception.status, "FAILED_CONDITIONS")

    def test_auxiliary_audit_accepts_supervised_baseline_without_pseudo_labels(self):
        """纯监督基线覆盖率为零，准确率无定义；模型比较仍只要求预定主指标。"""
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "binary.csv").write_text("x,y\n" + "".join(f"{i},{i % 2}\n" for i in range(100)),
                                             encoding="utf8")
            planned = spec("PILOT")
            planned.update(primary_metric="accuracy", secondary_metrics=[], metric_directions={"accuracy": "maximize"})
            planned["generated_plan"]["metrics"] = {"accuracy": {"recipe": "accuracy", "direction": "maximize"}}
            def source(messages, **kwargs):
                arm = json.loads(messages[-1]["content"])["arm"]
                labels = "[]" if arm == "baseline" else "pseudo"
                return {"source": "def predict(train_rows, test_rows, seed, resources):\n"
                        "    rows = [r for r in train_rows if 'target' not in r]\n"
                        "    pseudo = [{'sample_id':r['sample_id'], 'label':0} for r in rows]\n"
                        + "    return {'predictions': [0]*len(test_rows), 'pseudo_labels': " + labels + "}\n"}
            adapter = SupervisorAdapter(BUNDLED_SUPERVISOR, generated_chat=source, trusted_generated=True, offline=True)
            with patch.dict(os.environ, {"SCIENTIST_RESOURCE_ROOT": temporary}):
                result = adapter.execute("aux", planned, root / "pilot")
            base, candidate = [cell["pseudo_label_summary"] for cell in result["cells"]]
            self.assertEqual(base["accepted_count"], 0)
            self.assertEqual(base["correct_count"], 0)
            self.assertEqual(base["coverage"], 0)
            self.assertIsNone(base["accuracy"])
            self.assertEqual(candidate["pool_size"], base["pool_size"])
            self.assertEqual(candidate["accepted_count"], base["pool_size"])
            self.assertEqual(candidate["coverage"], 1)
            self.assertEqual(candidate["accuracy"], .5)
            self.assertEqual(result, adapter.collect(root / "pilot", planned))
            frozen = root / "pilot/cell-01-baseline/evaluator_input.json"
            value = read_json(frozen)
            value["pseudo_label_summary"]["accuracy"] = 0
            write_json_atomic(frozen, value)
            with self.assertRaises(ExecutionError):
                adapter.collect(root / "pilot", planned)
