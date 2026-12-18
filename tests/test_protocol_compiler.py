"""Protocol compiler validates design invariants and preregistered statistics."""
from __future__ import annotations

import copy
import json
import unittest
from unittest.mock import Mock

import pytest

from scientist_core.contracts.loader import ContractError, read_json, validate_artifact
from scientist_core.research.catalog import experiment_entry
from scientist_core.research.models import ResearchBrief
from scientist_core.research.planner import ResearchPlanner
from scientist_core.research.protocol_management import ProtocolManagement

from scientist_core.research.protocol_compiler import (compile_protocol, default_statistical_plan,
                                                       protocol_issues, validate_statistical_plan)
from tests.test_research_manager import experiment, plan_fixture


@pytest.mark.parametrize("case", ["unknown_input", "unknown_operation", "mixed_leak", "scientific", "scientific_revision"])
def test_planner_compiler_and_experiment_review(tmp_path, case):
    """从 Planner 草案走到真实的版本审核，核对审稿调用与最终执行门禁。"""
    spec = experiment("PILOT", [42])
    spec["statistical_plan"] = default_statistical_plan(spec)
    steps = [{"operation": "fit_estimator", "method": "knn", "input": ["training_fold"], "output": "model"},
             {"operation": "predict", "method": "knn", "input": ["model", "evaluation_fold"], "output": "prediction"}]
    spec["experimental_procedure"] = {arm: {"description": "Paired classifier", "steps": copy.deepcopy(steps)}
                                      for arm in ("baseline", "candidate")}
    candidate = spec["experimental_procedure"]["candidate"]["steps"]
    if case == "unknown_input":
        candidate[0]["input"] += ["unknown"]
    elif case == "unknown_operation":
        candidate.append({"operation": "unregistered_transform", "method": "transform",
                          "input": ["prediction"], "output": "transformed"})
    elif case == "mixed_leak":
        candidate[0]["input"] += ["unknown", "reference_labels"]

    hypothesis = plan_fixture()["hypotheses"][0]
    brief = ResearchBrief(spec["research_question"], "ML", {}, {})
    planner = ResearchPlanner(lambda _: copy.deepcopy(spec))
    draft = planner.design_pilot(brief, hypothesis, "research-001", [experiment_entry("iris_knn")], "EXP001-H1", "PILOT")
    if case == "unknown_operation":
        with pytest.raises(ContractError):
            validate_artifact("experiment", draft)
    chat = Mock(return_value={"verdict": "APPROVED", "reason": "设计能回答问题。", "issues": []})
    protocol = ProtocolManagement(tmp_path, {}, {"question": brief.research_question}, chat, "fixture")
    protocol.charter()
    chat.reset_mock()
    if case == "scientific_revision":
        chat.return_value = {"verdict": "NEEDS_REVISION", "reason": "当前对照无法回答机制问题。",
                             "issues": [{"field": "experimental_procedure", "reason": "相同步骤无法检验处理效应。",
                                         "action": "请登记试验处理差异。"}]}
    record = protocol.experiment(draft, hypothesis, {}, [], [], None, [])
    assert read_json(tmp_path / record["path"]) == record
    if case == "mixed_leak":
        chat.assert_not_called()
        assert (record["integrity_status"], record["execution_status"]) == ("BLOCKED", "BLOCKED")
        same_step = [item for item in record["rule_issues"] if item["field"].endswith("candidate.steps.0")]
        assert {item["category"] for item in same_step} == {"integrity", "execution_finding"}
    else:
        chat.assert_called_once()
        payload = json.loads(chat.call_args.args[0][-1]["content"])
        if case.startswith("scientific"):
            compilation = payload["context"]["protocol_compilation"]
            assert compilation["status"] == "REVIEW"
            expected = "APPROVED" if case == "scientific" else "NEEDS_REVISION"
            assert (record["scientific_verdict"], record["execution_status"], record["verdict"]) == (expected, "SUPPORTED", expected)
        else:
            assert record["scientific_verdict"] == "APPROVED"
            assert all(item["category"] == "execution_finding" for item in payload["machine_findings"])
            assert (record["execution_status"], record["verdict"]) == ("BLOCKED", "NEEDS_REVISION")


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


def test_dynamic_groups_and_per_comparison_statistical_plan():
    """四组实验可登记三项比较，统计计划逐项绑定且默认计划不退回两臂结构。"""
    spec = experiment("PILOT", [42])
    spec.pop("baseline_ref", None)
    spec.pop("method_ref", None)
    spec["groups"] = [
        {"group_id": "G0", "description": "基线", "method": "baseline"},
        {"group_id": "G1", "description": "增强 A", "method": "augmentation_A"},
        {"group_id": "G2", "description": "增强 B", "method": "augmentation_B"},
        {"group_id": "G3", "description": "组合增强", "method": "combined"},
    ]
    spec["comparisons"] = [
        {"comparison_id": "C1", "reference_group": "G0", "target_group": "G1", "role": "primary"},
        {"comparison_id": "C2", "reference_group": "G0", "target_group": "G2", "role": "secondary"},
        {"comparison_id": "C3", "reference_group": "G0", "target_group": "G3", "role": "secondary"},
    ]
    validate_artifact("experiment", spec)
    spec["statistical_plan"] = {
        "comparisons": [
            {"comparison_id": row["comparison_id"], "reference_group": row["reference_group"],
             "target_group": row["target_group"], "test": "paired_t_test"}
            for row in spec["comparisons"]
        ],
        "alternative": "two-sided", "alpha": 0.05, "confidence_level": 0.95,
        "effect_size": "cohen_dz", "multiplicity_correction": "holm",
    }
    validate_artifact("experiment", spec)
    assert validate_statistical_plan(spec["statistical_plan"], spec) == []
    incomplete = {**spec["statistical_plan"], "comparisons": spec["statistical_plan"]["comparisons"][:2]}
    assert validate_statistical_plan(incomplete, spec)
    default = default_statistical_plan(spec)
    assert [row["comparison_id"] for row in default["comparisons"]] == ["C1", "C2", "C3"]
