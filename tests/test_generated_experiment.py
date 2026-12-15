"""通用 Worker 的真实训练、代码修复、资产快照及可信评价集成测试。"""
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import os
import time
import unittest
from unittest.mock import patch

from scientist_core.contracts.loader import now_iso, read_json, write_json_atomic
from scientist_core.research.execution import SupervisorAdapter
from scientist_core.research.generated_evaluator import validate_metrics
from scientist_core.research.metric_artifacts import MANIFEST_NAME, read_metric_artifact_manifest
from scientist_core.research.generated_worker import _repair_hint
from scientist_core.research.manager import ExperimentManager
from scientist_core.research.models import ResearchBrief
from scientist_core.research.planner import ResearchPlanner
from scientist_core.research.resources import GENERATED, generated_entry, load_rows, prepare_resources
from scientist_core.supervisor.registry import BUNDLED_SUPERVISOR

from tests.test_research_manager import plan_fixture

BASE = """from statistics import mean
def predict(train_rows, test_rows, seed, resources):
    value = mean(row["target"] for row in train_rows)
    return [value for row in test_rows]
"""
CANDIDATE = """import json
def predict(train_rows, test_rows, seed, resources):
    with open(resources["weight.json"], encoding="utf-8") as handle:
        weight = json.load(handle)["weight"]
    bias = sum(row["target"] - weight * row["features"]["x"] for row in train_rows) / len(train_rows)
    return [row["x"] * weight + bias for row in test_rows]
"""


class BuiltinDatasetTests(unittest.TestCase):
    """通用执行器也可根据内置 ID 准备可追溯的数据。"""

    def test_builtin_dataset_does_not_depend_on_file_location(self):
        """在离线且未配置用户数据目录时生成并解析内置数据快照。"""
        config = {
            "task_type": "classification",
            "dataset": {"ref": "sklearn.iris", "source": "builtin:sklearn.iris", "format": "csv", "target": "target"},
            "metrics": {"macro_f1": {"recipe": "macro_f1", "direction": "maximize"}},
        }
        with TemporaryDirectory() as temporary, patch.dict(os.environ, {"SCIENTIST_RESOURCE_ROOT": ""}):
            directory = Path(temporary)
            manifest = prepare_resources(directory, {"generated_plan": config}, deadline=time.monotonic() + 30,
                                         byte_limit=1024**2, offline=True, pilot=None)
            features, targets, _ = load_rows(directory, config)
            self.assertEqual(len(features), 150)
            self.assertEqual(set(targets), {0, 1, 2})
            self.assertEqual(manifest["files"][0]["source"], "builtin:sklearn.iris")

    def test_declared_feature_names_resolve_separator_variants(self):
        """CSV 列名中的空格和下划线差异按唯一规范化名称解析。"""
        config = {
            "task_type": "classification",
            "dataset": {"ref": "test.csv", "source": "local:data.csv", "format": "csv",
                        "target": "diagnosis", "features": ["concave_points_mean"]},
            "metrics": {"macro_f1": {"recipe": "macro_f1", "direction": "maximize"}},
        }
        with TemporaryDirectory(prefix="science-fields-") as temporary:
            root = Path(temporary)
            (root / "resources").mkdir()
            (root / "resources/dataset").write_text(
                "concave points_mean,diagnosis\n" + "".join(
                    f"{index / 10},{'M' if index % 2 else 'B'}\n" for index in range(1, 13)
                ), encoding="utf-8",
            )
            features, targets, _ = load_rows(root, config)
        self.assertEqual(features[0], {"concave points_mean": 0.1})
        self.assertEqual(len(features), 12)
        self.assertEqual(len(set(targets)), 2)


class GeneratedExperimentTests(unittest.TestCase):
    """通过正常 Manager 与真实 Supervisor 验证目录外实验。"""

    def test_generates_repairs_trains_confirms_and_registers_custom_metric(self):
        """连续 5 次真实失败后仍能修复成功，确认轮复用冻结资产。"""
        with TemporaryDirectory(prefix="science-gen-") as temporary:
            root = Path(temporary).resolve()
            inputs = root / "inputs"
            inputs.mkdir()
            (inputs / "public.csv").write_text("x,y\n" + "".join(f"{x},{3*x+2}\n" for x in range(40)),
                                               encoding="utf-8")
            (inputs / "weight.json").write_text('{"weight": 3}', encoding="utf-8")
            data = {
                "task_type": "regression",
                "dataset": {"ref": "test.external", "source": "local:public.csv", "format": "csv", "target": "y"},
                "assets": [{"name": "weight.json", "source": "local:weight.json"}],
                "metrics": {"custom_error": {
                    "recipe": "mean_formula", "direction": "minimize", "formula": "abs(pred-target)",
                    "checks": [{"targets": [3], "predictions": [3], "expected": 0},
                               {"targets": [3, 4], "predictions": [1, 3], "expected": 1.5}],
                }},
            }
            plan = plan_fixture()
            plan["hypotheses"].append({
                **plan["hypotheses"][0], "hypothesis_id": "H3",
                "claim": "Training with warm-start weights lowers held-out absolute error.",
            })
            for h in plan["hypotheses"]:
                h.update(candidate_experiment_id=GENERATED, dataset_candidates=["test.external"],
                         baseline_candidates=["mean"], method_candidates=["warm-start linear"],
                         metric_candidates=["custom_error"], generated_plan=data)
                h["scientific_claims"] = [{
                    "claim_id": "C1", "statement": "Warm-start training lowers held-out absolute error.",
                    "metric": "custom_error", "direction": "minimize", "required_stage": "CONFIRMATION",
                    "role": "primary", "minimum_effect": 0.01,
                }]
            def hypothesis_chat(messages):
                """检查通用执行能力和资源契约确实对正式 Planner 开放。"""
                prompt = json.loads(messages[-1]["content"])
                self.assertEqual(prompt["generated_experiment_capability"]["executor_id"], GENERATED)
                return {"hypotheses": plan["hypotheses"]}

            brief = ResearchBrief(plan["research_question"], "demo", {}, {}, "使用 local:public.csv 和 local:weight.json")
            evidence = [{"evidence_id": name} for name in ("PAPER_A", "PAPER_B")]
            plan["hypotheses"] = ResearchPlanner(hypothesis_chat).generate_hypotheses(
                brief, plan["literature_synthesis"], evidence, [],
            )
            write_json_atomic(root / "plan/research_plan.v1.json", plan)
            write_json_atomic(root / "plan/recommendation.json", {"recommended_hypothesis_id": "H1", "reason": "Known test hypothesis."})
            task = {"question": plan["research_question"], "domain": "demo",
                    "budget": {"max_wall_minutes": 10, "max_cost_usd": 1, "max_tool_calls": 80,
                               "max_experiment_cells": 12}, "constraints": {}}
            state = {"created_at": now_iso(), "output_layout": "by_hypothesis"}
            requested = []
            candidate_calls = 0

            def worker_chat(messages, *, timeout):
                """逐轮核对上一版运行错误，第六次提交可运行源码。"""
                nonlocal candidate_calls
                payload = json.loads(messages[-1]["content"])
                requested.append(payload)
                self.assertNotIn("training_examples", payload["data"])
                self.assertEqual(payload["experimental_procedure"]["steps"][-1]["operation"], "predict")
                refs = list(root.glob("H1/runs/*/cell-*/evaluator/reference.json"))
                self.assertFalse(refs)
                if payload["arm"] == "baseline":
                    return {"source": BASE}
                candidate_calls += 1
                self.assertEqual(payload["baseline_code"], BASE)
                if candidate_calls > 1:
                    self.assertIn(f"repair failure {candidate_calls - 1}", payload["previous_error"])
                if candidate_calls <= 5:
                    return {"source": f"def predict(*args):\n    raise ValueError('repair failure {candidate_calls}')"}
                return {"source": CANDIDATE}

            def planner_chat(messages):
                """调用生产 Planner 的协议解析，确定性替换模型判断。"""
                args = json.loads(messages[-1]["content"])
                if "run_assessment" in args and "available_actions" in args:
                    assessment = args["run_assessment"]
                    return {"proposed_action": "STOP_RESEARCH", "target_hypothesis_id": None,
                            "reason": "The confirmed, verified comparison answers the bounded question.",
                            "evidence_refs": assessment["supporting_evidence_ids"], "required_checks": [],
                            "user_approval_required": False}
                if "verified_result" in args:
                    result = args["verified_result"]
                    return {"scientific_status": "PRELIMINARY_SUPPORT", "recommended_action": "PROMOTE_TO_FEASIBILITY",
                            "limitations": [], "reasoning_summary": "The generated model improves verified error.",
                            "supporting_evidence_ids": result["evaluation_ids"], "contradicting_evidence_ids": []}
                if "run_assessment" in args and "available_actions" in args:
                    assessment = args["run_assessment"]
                    return {"proposed_action": "STOP_RESEARCH", "target_hypothesis_id": None,
                            "reason": "The confirmation evidence answers the bounded research question.",
                            "evidence_refs": assessment["supporting_evidence_ids"],
                            "required_checks": [], "user_approval_required": False}
                entry = generated_entry(args["hypothesis"])
                kind = args["experiment_kind"]
                procedure = {
                    arm: {"description": method, "steps": [
                        {"operation": "fit_estimator", "method": method,
                         "input": ["training_fold"], "output": "model"},
                        {"operation": "predict", "method": "predict",
                         "input": ["evaluation_fold", "model"], "output": "predictions"},
                    ]}
                    for arm, method in (("baseline", "mean"), ("candidate", "warm-start linear"))
                }
                return {
                    **{key: entry[key] for key in ("executor_id", "dataset_ref", "split_ref", "baseline_ref", "evaluator_ref")},
                    "method_ref": "warm-start linear", "primary_metric": "custom_error", "secondary_metrics": [],
                    "seeds": [9] if kind == "PILOT" else [9, 10, 11],
                    "controls": {"same_data_split": True, "paired_seed": True},
                    "resource_budget": {"max_wall_seconds": 90, "max_evaluator_calls": 1},
                    "experimental_procedure": procedure,
                    "promotion_conditions": ["Lower error on paired holdout."], "stop_conditions": ["Budget exhausted."],
                }

            with patch.dict(os.environ, {"SCIENTIST_RESOURCE_ROOT": str(inputs)}):
                manager = ExperimentManager(root, state, task, ResearchPlanner(planner_chat),
                                            SupervisorAdapter(BUNDLED_SUPERVISOR, worker_chat=worker_chat, offline=True,
                                                              trusted_generated=True))
                tree = manager.run()
                self.assertEqual(manager.run(), tree)
            self.assertEqual(tree["status"], "FEASIBILITY_COMPLETE", tree)
            self.assertEqual([value["arm"] for value in requested], ["baseline"] + ["candidate"] * 6)
            nodes = [node for node in tree["nodes"] if node.get("spec")]
            self.assertEqual([node["status"] for node in nodes], ["VERIFIED", "VERIFIED"])
            for node in nodes:
                self.assertAlmostEqual(node["result"]["metrics"]["candidate_custom_error"], 0)
                self.assertEqual(node["spec"]["pilot_feasibility"], "verified_paired_execution")
                self.assertEqual(node["spec"]["promotion_conditions"], ["Lower error on paired holdout."])
            pilot, confirmation = [root / "H1/runs" / node["run_id"] for node in nodes]
            self.assertEqual(read_json(pilot / "resources/manifest.json"), read_json(confirmation / "resources/manifest.json"))
            for directory, expected_split in ((pilot, "PILOT"), (confirmation, "CONFIRMATION")):
                cell = directory / "cell-01-baseline"
                manifest, artifact = read_metric_artifact_manifest(cell / MANIFEST_NAME)
                self.assertEqual(manifest["provenance"]["dataset_split"], expected_split)
                self.assertEqual(manifest["provenance"]["arm"], "baseline")
                self.assertEqual(manifest["fields"]["targets"]["semantic"], "reference_values")
                self.assertEqual(manifest["row_count"], len(read_json(artifact)["sample_ids"]))
                self.assertIn(MANIFEST_NAME, read_json(cell / "verified.json")["inputs"])
            pilot_split = read_json(pilot / "cell-01-baseline/split.json")
            confirmation_split = read_json(confirmation / "cell-01-baseline/split.json")
            self.assertEqual(pilot_split, read_json(pilot / "cell-01-candidate/split.json"))
            self.assertEqual(pilot_split["sample_counts"]["target_fraction"], 0.2)
            self.assertLess(len(pilot_split["train_ids"]), len(confirmation_split["train_ids"]))
            self.assertLess(len(pilot_split["evaluation_ids"]), len(confirmation_split["evaluation_ids"]))
            self.assertTrue(set(pilot_split["train_ids"] + pilot_split["evaluation_ids"])
                            .isdisjoint(confirmation_split["evaluation_ids"]))
            registration = read_json(pilot / "evaluator_registration.json")
            self.assertEqual(registration["status"], "APPROVED")
            self.assertEqual(registration["metric_definitions"], data["metrics"])
            self.assertTrue((pilot / "code/attempts/candidate-5.txt").is_file())
            implementation = read_json(pilot / "worker_implementation.json")
            self.assertEqual(implementation["arms"]["candidate"]["attempts"], 6)
            self.assertEqual(read_json(confirmation / "worker_implementation.json")["provider"], "pilot_snapshot")
            self.assertIn("模型编写的完整 Python 源码", (root / "总览.md").read_text(encoding="utf-8"))


class GeneratedMetricTests(unittest.TestCase):
    """检查结构化指标和错误公式的评分边界。"""

    def test_output_contract_repair_requires_predictions_and_auxiliary_fields(self):
        """辅助稳定性输出失败后，修复提示不能遗漏最终预测。"""
        hint = _repair_hint(["输出契约错误：predict 必须返回字典"])
        self.assertIn("predictions", hint)
        self.assertIn("data.output_fields", hint)
        self.assertEqual(_repair_hint(["SyntaxError"]), "")

    def test_custom_formula_rejects_python_attributes(self):
        """通用评价公式只能表述算术，不能访问 Python 对象字段。"""
        fields = {"custom": {"recipe": "mean_formula", "formula": "pred.real", "direction": "minimize",
                             "checks": [{"targets": [0], "predictions": [2], "expected": 2}] * 2}}
        with self.assertRaisesRegex(ValueError, "自定义指标"):
            validate_metrics(fields, "regression")

    def test_class_precision_and_recall_are_checked_before_registration(self):
        """Planner 提出的少数类指标必须带正类定义并通过样例校验。"""
        fields = {
            "minority_precision": {"recipe": "class_precision", "positive_label": 1,
                                    "direction": "maximize",
                                    "checks": [{"targets": [1, 0], "predictions": [1, 1], "expected": 0.5},
                                                {"targets": [1, 1], "predictions": [1, 0], "expected": 1.0}]},
            "minority_recall": {"recipe": "class_recall", "positive_label": 1,
                                 "direction": "maximize",
                                 "checks": [{"targets": [1, 0], "predictions": [1, 1], "expected": 1.0},
                                             {"targets": [1, 1], "predictions": [1, 0], "expected": 0.5}]},
        }
        ranges = validate_metrics(fields, "classification")
        self.assertEqual(ranges["minority_precision"], [0, 1])
        self.assertEqual(ranges["minority_recall"], [0, 1])

    def test_formula_metric_can_be_registered_for_classification(self):
        """论文定义的可审计公式指标可在样例通过后进入通用评价器。"""
        fields = {"error_rate": {"recipe": "mean_formula", "formula": "abs(pred - target)",
                                  "direction": "minimize",
                                  "checks": [{"targets": [0, 1], "predictions": [0, 0], "expected": 0.5},
                                              {"targets": [1, 1], "predictions": [1, 0], "expected": 0.5}]}}
        self.assertEqual(validate_metrics(fields, "classification")["error_rate"], [None, None])

    def test_formula_metric_without_targets_can_measure_prediction_coverage(self):
        """仅依赖预测的覆盖率公式不需要真实标签，引用标签时仍必须提供。"""
        fields = {"positive_prediction_rate": {
            "recipe": "mean_formula", "formula": "pred != 0", "direction": "maximize",
            "checks": [{"predictions": [0, 1, -1], "expected": 0.6666666666666666},
                       {"predictions": [1, 1, 0], "expected": 0.6666666666666666}],
        }}
        validate_metrics(fields, "classification")
        fields["positive_prediction_rate"]["formula"] = "abs(pred - target)"
        with self.assertRaisesRegex(ValueError, "必须提供 targets"):
            validate_metrics(fields, "classification")
