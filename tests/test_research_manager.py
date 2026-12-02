"""Manager 的候选排序、预算边界和树恢复测试。"""
from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scientist_core.contracts.loader import now_iso, validate_artifact
from scientist_core.research.manager import ExperimentManager
from scientist_core.research.execution import ExecutionError
from scientist_core.research.planner import PlannerError
from tests.test_research_planner import hypothesis


def plan_fixture() -> dict:
    """构造两条可由 Manager 做确定性筛选的候选。"""
    hypotheses = []
    for identifier, method, feasibility, cost in (
        ("H1", "knn.standardized", 0.8, 1.0),
        ("H2", "knn.distance_weighted", 0.5, 2.0),
    ):
        item = hypothesis(identifier)
        item["related_evidence_ids"] = ["PAPER_A", "PAPER_B"]
        item["method_candidates"] = [method]
        item["candidate_experiment_id"] = "iris_knn"
        item["feasibility"] = {"score": feasibility, "reason": "Registered CPU dataset and baseline."}
        item["expected_cost"] = {"wall_minutes": cost, "api_cost_usd": 0.01}
        hypotheses.append(item)
    plan = {
        "schema_version": 1, "research_id": "2026-11-30-001",
        "research_question": "Does scaling improve classifier accuracy?",
        "literature_synthesis": {"summary": "Full-text evidence covers the four required planning fields.",
            "research_gaps": ["The scaling contribution is uncertain."],
            "existing_methods": ["KNN"], "existing_baselines": ["Raw KNN"],
            "datasets": ["Iris"], "metrics": ["accuracy"], "conflicts": [], "unknowns": [],
            "evidence_refs": ["PAPER_A", "PAPER_B"]},
        "hypotheses": hypotheses, "created_at": now_iso(),
    }
    validate_artifact("research_plan", plan)
    return plan


def experiment(kind: str, seeds: list[int], hypothesis_id: str = "H1") -> dict:
    """构造固定实验目录中的最小合法 PilotSpec。"""
    return {
        "schema_version": 1, "experiment_id": "EXP001-H1" if kind == "PILOT" else "EXP002-H1",
        "hypothesis_id": hypothesis_id, "experiment_kind": kind,
        "research_question": "Does scaling improve classifier accuracy?",
        "executor_id": "iris_knn", "dataset_ref": "sklearn.iris",
        "split_ref": "stratified-holdout-v1", "baseline_ref": "knn.raw",
        "method_ref": "knn.standardized" if hypothesis_id == "H1" else "knn.distance_weighted",
        "evaluator_ref": "builtin.classification.v1", "primary_metric": "accuracy",
        "secondary_metrics": ["macro_f1"], "min_effect": 0.02, "seeds": seeds,
        "resource_budget": {"max_wall_seconds": 120, "max_evaluator_calls": 2},
        "controls": {"same_data_split": True, "paired_seed": True},
        "promotion_conditions": ["Pilot exceeds the registered minimum effect."],
        "stop_conditions": ["Stop when the run budget is exhausted."],
        "source_plan_version": "RP_v1",
    }


class FakePlanner:
    """独立替身，保留真实 Manager 决策与预算流程。"""

    def __init__(self, fail_first_assessment: bool = False) -> None:
        self.designs = 0
        self.analysis = 0
        self.fail_first = fail_first_assessment

    def design_pilot(self, brief, selected, research_id, catalog, identifier, kind, previous, **context):
        self.designs += 1
        value = experiment(kind, [42] if kind == "PILOT" else [42, 43, 44], selected["hypothesis_id"])
        value["experiment_id"] = identifier
        return value

    def analyze_experiment(self, spec, result, context):
        self.analysis += 1
        if self.fail_first and self.analysis == 1:
            raise RuntimeError("simulated interruption between assessment and next checkpoint")
        return {
            "schema_version": 1,
            "assessment_id": result["run_id"] + "-assessment",
            "run_id": result["run_id"],
            "experiment_id": spec["experiment_id"],
            "verification_status": "VERIFIED",
            "metrics": result["metrics"],
            "supporting_evidence_ids": result["evaluation_ids"],
            "contradicting_evidence_ids": [],
            "recommended_action": "PROMOTE_TO_FEASIBILITY",
            "scientific_status": "PRELIMINARY_SUPPORT",
            "reasoning_summary": "The paired full confirmation clears the preregistered minimum effect.",
            "limitations": ["The conclusion is limited to the registered Iris data and split."],
        }


class ClosingPlanner(FakePlanner):
    """第一条证据不足时发出指定的切换或终止建议。"""

    def __init__(self, first_action: str):
        """记录第一条假设的建议动作。"""
        super().__init__()
        self.first_action = first_action

    def analyze_experiment(self, spec, result, context):
        """为第一条假设返回不确定判断，其余沿用默认评估。"""
        assessment = super().analyze_experiment(spec, result, context)
        if spec["hypothesis_id"] == "H1":
            assessment.update(recommended_action=self.first_action, scientific_status="INCONCLUSIVE",
                              supporting_evidence_ids=[])
        return assessment


class FakeSupervisor:
    """不运行模型的受控门禁替身。"""

    def __init__(self) -> None:
        self.runs = []
        self.results = {}

    def execute(self, research_id, spec, directory, pilot_directory=None):
        self.runs.append(spec["experiment_id"])
        seeds = spec["seeds"]
        metric_base = {"PILOT": 0.8, "CONFIRMATION": 0.81}[spec["experiment_kind"]]
        metrics = {"baseline_accuracy": metric_base, "candidate_accuracy": metric_base + 0.05,
                   "delta_accuracy": 0.05, "delta_accuracy_sd": 0.01,
                   "baseline_macro_f1": metric_base, "candidate_macro_f1": metric_base + 0.05,
                   "delta_macro_f1": 0.05, "delta_macro_f1_sd": 0.01, "n_seeds": float(len(seeds))}
        result = {"run_id": directory.name, "verification_status": "VERIFIED", "metrics": metrics,
                  "evaluation_ids": ["evaluation-1", "evaluation-2"], "cells": []}
        self.results[directory.name] = result
        return result

    def collect(self, directory, spec):
        return self.results[directory.name]


class ManagerTests(unittest.TestCase):
    """测试科学推荐、预算守门、确认实验和进程恢复。"""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.plan = plan_fixture()
        self.plan_dir = self.root / "plan"
        self.plan_dir.mkdir()
        from scientist_core.contracts.loader import write_json_atomic
        write_json_atomic(self.plan_dir / "research_plan.v1.json", self.plan)
        write_json_atomic(self.plan_dir / "recommendation.json", {
            "recommended_hypothesis_id": "H1", "reason": "Evidence-supported and feasible.",
            "risks": [], "evidence_refs": ["PAPER_A", "PAPER_B"],
        })
        write_json_atomic(self.root / "state.json", manager_state())
        self.task = {"budget": {"max_wall_minutes": 10000, "max_cost_usd": 1,
            "max_tool_calls": 1, "max_experiment_cells": 12, "max_retries_per_stage": 1}}

    def tearDown(self) -> None:
        self.temp.cleanup()

    def manager(self, planner, supervisor):
        """创建管理器实例并绑定实际树状态字段。"""
        from scientist_core.contracts.loader import read_json
        from scientist_core.research.models import ResearchBrief
        task = {"budget": self.task["budget"], "constraints": {}}
        manager = ExperimentManager(self.root, read_json(self.root / "state.json"), task, planner, supervisor)
        return manager

    def test_selects_recommended_viable_hypothesis_and_confirms_with_paired_seeds(self):
        """Planner 推荐优先且预算足够时执行 Pilot 和确认后再终止。"""
        tree = self.manager(FakePlanner(), FakeSupervisor()).run()
        self.assertEqual(tree["status"], "FEASIBILITY_COMPLETE")
        self.assertEqual(tree["current_hypothesis_id"], None)
        self.assertEqual([node["spec"]["experiment_kind"] for node in tree["nodes"] if node.get("spec")],
                         ["PILOT", "CONFIRMATION"])
        self.assertEqual(tree["hypotheses"][0]["hypothesis_id"], "H1")

    def test_resource_budget_marks_direction_infeasible_before_reserving_confirmation(self):
        """运行资源不足时标记方向条件不可行，不把它写成科学反证。"""
        self.task["budget"]["max_experiment_cells"] = 2
        task = {"budget": self.task["budget"], "constraints": {}}
        manager = ExperimentManager(self.root, manager_state(), task, FakePlanner(), FakeSupervisor())
        tree = manager.run()
        self.assertEqual(tree["status"], "CONDITIONS_LIMITED")
        self.assertEqual(len([node for node in tree["nodes"] if node.get("spec")]), 1)
        self.assertEqual(tree["hypotheses"][0]["status"], "INFEASIBLE_RESOURCE")
        self.assertIn("至少需要 6 个实验单元", tree["hypotheses"][0]["failure_reason"])

    def test_estimated_cost_over_remaining_budget_is_condition_failure(self):
        """预算预估超限只终止调度方向，并保留超限原因。"""
        self.task["budget"]["max_cost_usd"] = 0.001
        tree = self.manager(FakePlanner(), FakeSupervisor()).run()
        self.assertEqual(tree["status"], "CONDITIONS_LIMITED")
        self.assertEqual([item["status"] for item in tree["hypotheses"]],
                         ["INFEASIBLE_RESOURCE", "INFEASIBLE_RESOURCE"])
        self.assertIn("剩余 API 预算", tree["termination_reason"])
        self.assertFalse(any(node.get("spec") for node in tree["nodes"]))

    def test_repeated_worker_repair_failure_is_recorded_as_conditions_limited(self):
        """Worker 修复耗尽后结束受影响方向并保存最后执行条件。"""
        class RepairExhaustedSupervisor(FakeSupervisor):
            def execute(self, research_id, spec, directory, pilot_directory=None):
                raise ExecutionError("FAILED_CONDITIONS", "五次修复后仍有未定义变量")

        supervisor = RepairExhaustedSupervisor()
        tree = self.manager(FakePlanner(), supervisor).run()
        self.assertEqual(tree["status"], "CONDITIONS_LIMITED")
        self.assertTrue(all(item["status"] == "FAILED_CONDITIONS" for item in tree["hypotheses"]))
        self.assertIn("未定义变量", tree["termination_reason"])

    def test_applies_planner_recommendation_without_reinterpreting_metric(self):
        """经理按 Planner 的可行性判断推进，不用单一主指标阈值复判。"""
        class TradeoffPlanner(FakePlanner):
            def design_pilot(self, *args, **kwargs):
                spec = super().design_pilot(*args, **kwargs)
                spec["min_effect"] = 0.2
                return spec

            def analyze_experiment(self, spec, result, context):
                assessment = super().analyze_experiment(spec, result, context)
                assessment["reasoning_summary"] = "The exploratory benefit warrants confirmation despite the small delta."
                return assessment

        tree = self.manager(TradeoffPlanner(), FakeSupervisor()).run()
        self.assertEqual(tree["status"], "FEASIBILITY_COMPLETE")

    def test_switch_activates_next_candidate(self):
        """Planner 结束当前分支时，Manager 激活下一个候选。"""
        tree = self.manager(ClosingPlanner("SWITCH_HYPOTHESIS"), FakeSupervisor()).run()
        self.assertEqual(tree["status"], "FEASIBILITY_COMPLETE")
        self.assertEqual([node["hypothesis_id"] for node in tree["nodes"] if "spec" in node],
                         ["H1", "H2", "H2"])

    def test_verified_pilot_can_contradict_a_hypothesis(self):
        """Pilot 反向结果达到 Planner 判定标准时可结束该假设分支。"""
        class FalsifyingPlanner(FakePlanner):
            def analyze_experiment(self, spec, result, context):
                assessment = super().analyze_experiment(spec, result, context)
                if spec["hypothesis_id"] == "H1":
                    assessment.update(
                        scientific_status="CONTRADICTED", recommended_action="SWITCH_HYPOTHESIS",
                        supporting_evidence_ids=[],
                        contradicting_evidence_ids=result["evaluation_ids"],
                        reasoning_summary="核验后的预实验结果满足预注册反驳条件。",
                    )
                return assessment

        tree = self.manager(FalsifyingPlanner(), FakeSupervisor()).run()
        h1 = next(item for item in tree["hypotheses"] if item["hypothesis_id"] == "H1")
        self.assertEqual(h1["status"], "CONTRADICTED")
        self.assertEqual(tree["status"], "FEASIBILITY_COMPLETE")
        h1_run = next(node for node in tree["nodes"] if node.get("hypothesis_id") == "H1" and node.get("spec"))
        self.assertEqual(h1_run["spec"]["experiment_kind"], "PILOT")
        self.assertEqual(h1_run["assessment"]["scientific_status"], "CONTRADICTED")

    def test_execution_condition_retries_stop_at_five(self):
        """同一假设的工程调用最多重试五次，之后记录条件限制。"""
        from scientist_core.research.execution import ExecutionError

        class FailingSupervisor(FakeSupervisor):
            def execute(self, research_id, spec, directory, pilot_directory=None):
                self.runs.append(spec["experiment_id"])
                raise ExecutionError("FAILED_ENGINEERING", "可执行环境依赖缺失")

        self.task["budget"]["max_retries_per_stage"] = 100
        tree = self.manager(FakePlanner(), FailingSupervisor()).run()
        failed_runs = [node for node in tree["nodes"] if node.get("status") == "FAILED_ENGINEERING"]
        h1 = next(item for item in tree["hypotheses"] if item["hypothesis_id"] == "H1")
        self.assertEqual(len(failed_runs), 6)
        self.assertEqual(h1["status"], "FAILED_CONDITIONS")
        self.assertIn("最后条件：可执行环境依赖缺失", h1["failure_reason"])

    def test_terminate_ends_the_study(self):
        """Planner 终止研究时，后续候选保留在队列里。"""
        tree = self.manager(ClosingPlanner("TERMINATE_INCONCLUSIVE"), FakeSupervisor()).run()
        self.assertEqual(tree["status"], "INCONCLUSIVE")
        self.assertEqual(tree["hypotheses"][1]["status"], "QUEUED")
        self.assertEqual([node["hypothesis_id"] for node in tree["nodes"] if "spec" in node], ["H1"])

    def test_promotion_requires_verified_evidence_reference(self):
        """无支持证据引用时，不接受 Planner 的晋升建议。"""
        class UnsupportedPlanner(FakePlanner):
            def analyze_experiment(self, spec, result, context):
                assessment = super().analyze_experiment(spec, result, context)
                assessment["supporting_evidence_ids"] = []
                return assessment

        supervisor = FakeSupervisor()
        with self.assertRaises(PlannerError):
            self.manager(UnsupportedPlanner(), supervisor).run()
        self.assertEqual(len(supervisor.runs), 1)

    def test_tree_restores_a_verified_run_without_duplicate_execution(self):
        """Manager 在结果核验后中断时，从研究树恢复 Planner 分析，不重复启动训练。"""
        supervisor = FakeSupervisor()
        planner = FakePlanner(fail_first_assessment=True)
        manager = self.manager(planner, supervisor)
        with self.assertRaisesRegex(RuntimeError, "interruption"):
            manager.run()
        tree = manager.run()
        self.assertEqual(tree["status"], "FEASIBILITY_COMPLETE")
        self.assertEqual(len(supervisor.runs), 2)


def manager_state() -> dict:
    """提供预算开始时间。"""
    return {"created_at": now_iso(), "run_id": "2026-11-30-001"}


if __name__ == "__main__":
    unittest.main()
