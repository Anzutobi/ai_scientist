"""Manager 的候选排序、预算边界和树恢复测试。"""
from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scientist_core.contracts.loader import (ContractError, now_iso, read_json, sha256_file,
                                             validate_artifact, write_json_atomic)
from scientist_core.research.manager import ExperimentManager, apply_user_research_decision
from scientist_core.research.claims import migrate_legacy_research_plan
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
        "hypotheses": hypotheses, "created_at": now_iso(), "claim_contract": "REQUIRED",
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
                   "delta_accuracy": 0.05, "improvement_accuracy": 0.05,
                   "delta_accuracy_sd": 0.01,
                   "baseline_macro_f1": metric_base, "candidate_macro_f1": metric_base + 0.05,
                   "delta_macro_f1": 0.05, "improvement_macro_f1": 0.05,
                   "delta_macro_f1_sd": 0.01, "n_seeds": float(len(seeds))}
        directory.mkdir(parents=True, exist_ok=True)
        write_json_atomic(directory / "manifest.json", {
            "run_id": directory.name, "status": "VERIFIED",
            "evaluation_ids": ["evaluation-1", "evaluation-2"], "protocol_sha256": "a" * 64,
        })
        write_json_atomic(directory / "evaluator_registration.json", {
            "evaluator_ref": "generated.metrics.v1", "status": "APPROVED",
            "implementation_sha256": "a" * 64,
        })
        write_json_atomic(directory / "resources" / "manifest.json", {"files": []})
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
        self.state = read_json(self.root / "state.json")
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
        runs = [node for node in tree["nodes"] if node.get("spec")]
        for node in runs:
            from scientist_core.research.layout import experiment_directory

            folder = experiment_directory(self.root, self.state, node)
            self.assertTrue((folder / "analysis/dossier.json").is_file())
            self.assertTrue((folder / "analysis/report.md").is_file())

    def test_experiment_cell_budget_pauses_with_a_resumable_checkpoint(self):
        """运行单元预算不足时保存检查点而不终结整个候选树。"""
        self.task["budget"]["max_experiment_cells"] = 2
        task = {"budget": self.task["budget"], "constraints": {}}
        manager = ExperimentManager(self.root, manager_state(), task, FakePlanner(), FakeSupervisor())
        tree = manager.run()
        self.assertEqual(tree["status"], "BUDGET_PAUSED")
        self.assertEqual(len([node for node in tree["nodes"] if node.get("spec")]), 1)
        self.assertEqual(tree["hypotheses"][0]["status"], "INFEASIBLE_RESOURCE")
        self.assertIn("至少需要 6 个实验单元", tree["hypotheses"][0]["failure_reason"])
        self.task["budget"]["max_experiment_cells"] = 8
        manager.budget = self.task["budget"]
        resumed = manager.run()
        self.assertEqual([node["spec"]["experiment_kind"] for node in resumed["nodes"] if node.get("spec")],
                         ["PILOT", "CONFIRMATION"])
        self.assertEqual(resumed["status"], "FEASIBILITY_COMPLETE")

    def test_estimated_cost_over_remaining_budget_pauses_until_budget_increases(self):
        """API 费用预算不足时保存候选检查点以便明确追加预算后恢复。"""
        self.task["budget"]["max_cost_usd"] = 0.001
        tree = self.manager(FakePlanner(), FakeSupervisor()).run()
        self.assertEqual(tree["status"], "BUDGET_PAUSED")
        self.assertEqual([item["status"] for item in tree["hypotheses"]],
                         ["INFEASIBLE_RESOURCE", "INFEASIBLE_RESOURCE"])
        self.assertIn("剩余 API 预算", tree["termination_reason"])
        self.assertFalse(any(node.get("spec") for node in tree["nodes"]))

    def test_evaluation_review_skips_hypothesis_without_execution_capability(self):
        """无可执行资源的候选应记录阻断原因，不得让审核过程崩溃。"""
        from unittest.mock import Mock, patch

        manager = self.manager(FakePlanner(), FakeSupervisor())
        manager.protocol = Mock()
        tree = {"hypotheses": [], "nodes": [], "events": []}
        candidate = hypothesis("H-UNSUPPORTED")
        with patch.object(manager, "_entry", return_value=None), \
                patch.object(manager, "_mark_protocol_blocked") as mark_blocked:
            self.assertFalse(manager._review_evaluation(tree, candidate))
        manager.protocol.evaluation.assert_not_called()
        mark_blocked.assert_called_once()

    def test_added_budget_resumes_same_tree_without_rebuilding_candidates(self):
        """追加预算后重新激活预算受限方向并沿同一 Research Tree 执行。"""
        self.task["budget"]["max_cost_usd"] = 0.001
        first = self.manager(FakePlanner(), FakeSupervisor()).run()
        self.assertEqual(first["status"], "BUDGET_PAUSED")
        self.task["budget"]["max_cost_usd"] = 1.0
        self.task["budget"]["max_experiment_cells"] += 8
        resumed = self.manager(FakePlanner(), FakeSupervisor()).run()
        self.assertEqual(resumed["research_id"], first["research_id"])
        self.assertEqual(resumed["status"], "FEASIBILITY_COMPLETE")
        self.assertTrue(any(event["event"] == "RESEARCH_RESUMED" for event in resumed["events"]))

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
        """旧 Planner 的切换建议仅排队待用户审批，不执行未授权备选。"""
        tree = self.manager(ClosingPlanner("SWITCH_HYPOTHESIS"), FakeSupervisor()).run()
        self.assertEqual(tree["status"], "WAITING_HUMAN")
        self.assertEqual(tree["pending_decision"]["proposed_action"], "SWITCH_HYPOTHESIS")
        self.assertEqual([node["hypothesis_id"] for node in tree["nodes"] if "spec" in node], ["H1"])

    def test_innovation_switch_tries_screened_backup(self):
        """同题的创新候选已获授权，首个分支结束后继续下一候选。"""
        from unittest.mock import patch
        from scientist_core.research.intent import INNOVATION

        manager = self.manager(ClosingPlanner("SWITCH_HYPOTHESIS"), FakeSupervisor())
        # 此处只测已核验 Pilot 后的调度，测试假设使用现有固定执行器。
        with patch("scientist_core.research.manager.load_research_mode", return_value={"mode": INNOVATION}), \
                patch("scientist_core.research.manager.load_innovation_dataset_audit",
                      return_value={"statistics": {}, "audit": {"feasibility": {}}, "resource": {}}):
            tree = manager.run()
        self.assertEqual(tree["status"], "FEASIBILITY_COMPLETE")
        self.assertEqual([node["hypothesis_id"] for node in tree["nodes"] if node.get("spec")],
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
        self.assertEqual(tree["status"], "WAITING_HUMAN")
        self.assertEqual(tree["pending_decision"]["target_hypothesis_id"], "H2")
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
        failed_runs = [node for node in tree["nodes"] if node.get("failure")]
        h1 = next(item for item in tree["hypotheses"] if item["hypothesis_id"] == "H1")
        self.assertEqual(len(failed_runs), 6)
        self.assertEqual([node["failure"]["attempt"] for node in failed_runs], [1, 2, 3, 4, 5, 6])
        self.assertEqual(h1["status"], "FAILED_CONDITIONS")
        self.assertIn("最后条件：可执行环境依赖缺失", h1["failure_reason"])

    def test_terminate_ends_current_branch_and_manager_continues_queue(self):
        """Planner 结束当前假设分支时，备选重排后必须先获用户批准。"""
        supervisor = FakeSupervisor()
        tree = self.manager(ClosingPlanner("TERMINATE_INCONCLUSIVE"), supervisor).run()
        self.assertEqual(tree["status"], "WAITING_HUMAN")
        self.assertEqual(tree["pending_decision"]["target_hypothesis_id"], "H2")
        self.assertEqual(tree["hypotheses"][0]["status"], "INCONCLUSIVE")
        self.assertEqual(tree["hypotheses"][1]["status"], "QUEUED")
        self.assertEqual([node["hypothesis_id"] for node in tree["nodes"] if "spec" in node], ["H1"])
        apply_user_research_decision(self.root, "approve")
        finished = self.manager(FakePlanner(), supervisor).run()
        self.assertEqual(finished["status"], "FEASIBILITY_COMPLETE")
        self.assertTrue(any(node.get("spec", {}).get("hypothesis_id") == "H2" for node in finished["nodes"]))

    def test_user_decision_is_bound_to_pending_switch_and_durable_event(self):
        """只有目标仍排队时才应用待确认切换，并将用户选择记入树事件。"""
        from scientist_core.contracts.loader import write_json_atomic

        tree = {
            "schema_version": 1, "research_id": "research-user-decision",
            "research_question": "A sufficiently specific research question.",
            "status": "WAITING_HUMAN", "current_hypothesis_id": None,
            "hypotheses": [{"hypothesis_id": "H1", "status": "INCONCLUSIVE"},
                           {"hypothesis_id": "H2", "status": "QUEUED"}],
            "nodes": [{"node_type": "EXPERIMENT", "run_id": "run-trigger-0001",
                       "research_decision": {"decision_id": "DEC-run-trigger-0001", "status": "WAITING_HUMAN"}}],
            "budget": {"cells_used": 2, "limits": {}}, "events": [],
            "pending_decision": {
                "schema_version": 1, "decision_id": "DEC-run-trigger-0001",
                "trigger_run_id": "run-trigger-0001", "source_hypothesis_id": "H1",
                "proposed_action": "SWITCH_HYPOTHESIS", "target_hypothesis_id": "H2",
                "reason": "The second candidate remains viable after the first branch ended.",
                "evidence_refs": [], "required_checks": ["BUDGET", "PROTOCOL"],
                "user_approval_required": True, "status": "WAITING_HUMAN",
            },
        }
        write_json_atomic(self.root / "research/tree.json", tree)
        applied = apply_user_research_decision(self.root, "approve")
        self.assertEqual(applied["status"], "RESEARCHING")
        self.assertEqual(applied["current_hypothesis_id"], "H2")
        self.assertNotIn("pending_decision", applied)
        self.assertEqual(applied["nodes"][0]["research_decision"]["user_choice"], "APPROVE_SWITCH")
        self.assertEqual(applied["events"][-1]["event"], "USER_DECISION_RECORDED")

    def test_research_planner_switch_waits_user_and_runs_only_approved_target(self):
        """Planner 提议切换时先暂停，不启动 H2，批准后从 H2 检查点继续。"""
        class SwitchPlanner(FakePlanner):
            def propose_research_decision(self, assessment, context, candidates, history, budget):
                return {
                    "schema_version": 1, "decision_id": f"DEC-{assessment['run_id']}",
                    "trigger_run_id": assessment["run_id"], "source_hypothesis_id": "H1",
                    "proposed_action": "SWITCH_HYPOTHESIS", "target_hypothesis_id": "H2",
                    "reason": "H2 remains a useful independent candidate after H1 ended.",
                    "evidence_refs": assessment["supporting_evidence_ids"],
                    "required_checks": ["BUDGET", "PROTOCOL"],
                    "user_approval_required": True, "status": "PENDING_VALIDATION",
                }

        supervisor = FakeSupervisor()
        manager = self.manager(SwitchPlanner(), supervisor)
        paused = manager.run()
        self.assertEqual(paused["status"], "WAITING_HUMAN", paused)
        self.assertEqual(paused["pending_decision"]["target_hypothesis_id"], "H2")
        self.assertEqual([node["spec"]["hypothesis_id"] for node in paused["nodes"] if node.get("spec")], ["H1"])
        apply_user_research_decision(self.root, "approve")
        resumed = self.manager(FakePlanner(), supervisor).run()
        self.assertEqual(resumed["status"], "FEASIBILITY_COMPLETE")
        self.assertTrue(any(node.get("spec", {}).get("hypothesis_id") == "H2" for node in resumed["nodes"]))

    def test_user_approved_derived_hypothesis_is_appended_without_mutating_parent(self):
        """只有已核验 finding 派生并过前置门禁的子假设在用户批准后加入候选池。"""
        from scientist_core.contracts.loader import write_json_atomic

        parent = {**self.plan["hypotheses"][0], "status": "INCONCLUSIVE"}
        child = {**self.plan["hypotheses"][0], "hypothesis_id": "H1-R1", "parent_hypothesis_id": "H1",
                 "origin": "FAILURE_DERIVED", "novelty_status": "ACCEPTED", "feasibility_status": "FEASIBLE",
                 "revision_count": 1, "derived_from": {"run_id": "run-trigger-0001",
                    "finding_refs": ["finding-001"], "decision_id": "DEC-run-trigger-0001"},
                 "status": "CANDIDATE"}
        tree = {"schema_version": 1, "research_id": "research-user-decision",
                "research_question": "A sufficiently specific research question.",
                "status": "WAITING_HUMAN", "current_hypothesis_id": None,
                "hypotheses": [parent], "nodes": [{"node_type": "EXPERIMENT", "run_id": "run-trigger-0001",
                    "research_decision": {"decision_id": "DEC-run-trigger-0001", "status": "WAITING_HUMAN"}}],
                "budget": {"cells_used": 2, "limits": {}}, "events": [],
                "pending_decision": {"schema_version": 1, "decision_id": "DEC-run-trigger-0001",
                    "trigger_run_id": "run-trigger-0001", "source_hypothesis_id": "H1",
                    "proposed_action": "SPAWN_HYPOTHESIS", "target_hypothesis_id": "H1-R1",
                    "derived_hypothesis": child,
                    "derivation_review": {"novelty_reviews": [], "required_checks": ["NOVELTY_REVIEW"],
                        "dataset_selection": {"selected_dataset_source_id": "source-001"},
                        "selected_dataset_source": {"source_id": "source-001", "status": "AVAILABLE"}},
                    "reason": "A verified finding supports a separate falsifiable mechanism.",
                    "evidence_refs": ["analysis:finding-001"], "required_checks": ["NOVELTY_REVIEW"],
                    "user_approval_required": True, "status": "WAITING_HUMAN"}}
        write_json_atomic(self.root / "research/tree.json", tree)
        applied = apply_user_research_decision(self.root, "approve")
        self.assertEqual([item["hypothesis_id"] for item in applied["hypotheses"]], ["H1", "H1-R1"])
        self.assertEqual(applied["hypotheses"][0]["claim"], parent["claim"])
        self.assertEqual(applied["hypotheses"][1]["status"], "CANDIDATE")

    def test_supervision_block_requires_explicit_reviewer_ack_before_resuming(self):
        """监督完整性阻断不会被普通 resume 清除，只有复核记录可重新打开树。"""
        tree = {"schema_version": 1, "research_id": "research-supervision-001",
                "research_question": "A sufficiently specific research question.",
                "status": "SUPERVISION_BLOCKED", "current_hypothesis_id": "H1",
                "hypotheses": [{"hypothesis_id": "H1", "status": "ACTIVE"}], "nodes": [],
                "budget": {"cells_used": 0, "limits": {}}, "events": [],
                "termination_reason": "Supervisor rejected a protocol binding."}
        write_json_atomic(self.root / "research/tree.json", tree)
        resumed = apply_user_research_decision(self.root, "supervision-reviewed")
        self.assertEqual(resumed["status"], "RESEARCHING")
        self.assertEqual(resumed["current_hypothesis_id"], "H1")
        self.assertEqual(resumed["events"][-1]["event"], "SUPERVISION_REVIEW_ACCEPTED")

    def test_derived_hypothesis_runs_all_prequeue_gates_before_becoming_queued(self):
        """H1-R1 先核验触发 finding，再完成 novelty/feasibility/source/audit 才排队。"""
        from types import SimpleNamespace
        import hashlib
        import json
        from unittest.mock import Mock, patch
        from scientist_core.contracts.loader import write_jsonl_atomic
        from scientist_core.research.layout import experiment_directory, hypothesis_directory
        from tests.test_innovation_workflow import innovative_hypothesis

        manager = self.manager(FakePlanner(), FakeSupervisor())
        manager._save = Mock()
        manager.planner = SimpleNamespace(
            review_innovation_novelty=lambda *args: {
                "decision": "ACCEPT", "similarity_score": 0.1,
                "comments": "No near-duplicate was observed in the bounded search.",
                "evidence_refs": ["PAPER_A"],
            },
            assess_innovation_feasibility=lambda *args: {
                "decision": "FEASIBLE", "score": 0.9, "reason": "The bounded CPU pilot is affordable.",
                "expected_cost": {"wall_minutes": 5.0, "api_cost_usd": 0.1},
            },
            select_innovation_idea=lambda ideas, sources, budget: {
                "recommended_hypothesis_id": "H1-R1", "selected_dataset_source_id": "a" * 16,
                "reason": "The versioned public file is accessible and fits the declared budget.",
                "risks": [], "evidence_refs": [],
            },
        )
        manager.protocol = SimpleNamespace(search_related_works=lambda query: ({"status": "FOUND"}, []))
        manager.supervisor.analysis_protocol_review = lambda *_: True
        manager.supervisor.create_analysis_gateway = lambda **_: object()
        manager.state = {**manager.state, "output_layout": "by_hypothesis"}

        parent = {**self.plan["hypotheses"][0], "status": "INCONCLUSIVE"}
        child = innovative_hypothesis("H1-R1")
        child.update(parent_hypothesis_id="H1", origin="FAILURE_DERIVED", novelty_status="ACCEPTED",
                     feasibility_status="FEASIBLE", revision_count=0,
                     derived_from={"run_id": "trigger-run-001", "finding_refs": ["finding-001"],
                                   "decision_id": "DEC-trigger-run-001"})
        child["derivation_review"] = {"selected_dataset_source": {
            "source_id": "a" * 16, "url": "https://example.org/data.csv", "status": "AVAILABLE",
            "version": "b" * 40, "license": "cc0-1.0", "sha256": "e" * 64, "size_bytes": 120,
        }}
        child["generated_plan"]["dataset"].update(
            source="https://example.org/data.csv", revision="b" * 40,
            license="cc0-1.0", sha256="e" * 64, size_bytes=120,
        )
        manifest = {"research_id": self.state["run_id"], "status": "VERIFIED", "run_id": "trigger-run-001"}
        trigger = {"node_type": "EXPERIMENT", "node_id": "EXP001-H1", "hypothesis_id": "H1",
                   "run_id": "trigger-run-001", "status": "VERIFIED", "spec": {"hypothesis_id": "H1"},
                   "result": {"verification_status": "VERIFIED", "metrics": {}}}
        trigger_directory = experiment_directory(self.root, manager.state, trigger)
        trigger_directory.mkdir(parents=True)
        write_json_atomic(trigger_directory / "manifest.json", manifest)
        (trigger_directory / "runtime_protocol.yaml").write_text("protocol: verified\n", encoding="utf-8")
        finding = {"finding_id": "finding-001", "category": "analysis_issue", "severity": "info",
                   "description": "A verified limitation is stable across the observed cases.",
                   "evidence_refs": ["stats.json#/metrics/accuracy"], "scope": "verified", "exploratory_only": False}
        write_json_atomic(trigger_directory / "analysis/error_analysis/analysis.json", {
            "run_id": "trigger-run-001", "source": {"verification_status": "VERIFIED",
                "manifest_sha256": sha256_file(trigger_directory / "manifest.json")},
            "findings": [finding],
        })
        evidence = [{"evidence_id": key, "claim": "Verified source literature."} for key in ("PAPER_A", "PAPER_B")]
        write_jsonl_atomic(self.root / "literature/evidence.jsonl", evidence)
        write_json_atomic(self.root / "plan/research_plan.v1.json", self.plan)
        audit = {"scope": "research", "directory": "analysis/dataset_audit/dataset-audit-H1-R1",
                 "task_id": "dataset-audit-H1-R1", "record_sha256": "c" * 64,
                 "artifact_receipt_sha256": "d" * 64, "artifact_state": "APPROVED",
                 "hypothesis_id": "H1-R1", "feasibility": {"verdict": "SUITABLE",
                                                                    "reason": "Balanced labels and enough rows."}}
        source = {"url": "https://huggingface.co/datasets/test/data.csv", "source_id": "a" * 16,
                  "file_type": "csv", "size_bytes": 120, "version": "b" * 40,
                  "license": "cc0-1.0", "sha256": "e" * 64, "status": "AVAILABLE"}
        with patch("scientist_core.research.manager.discover_sources", return_value=[source]) as discover, \
             patch("scientist_core.research.dataset_audit.prepare_innovation_dataset") as prepare:
            def approved_audit(audit_root, *_args, **_kwargs):
                write_json_atomic(audit_root / "resources/manifest.json", {
                    "files": [{"path": "dataset", "source": source["url"], "sha256": source["sha256"],
                               "bytes": source["size_bytes"]}], "dataset_audit": audit,
                })
                return {"audit": audit, "resource": {"source": source["url"], "sha256": source["sha256"]}}
            prepare.side_effect = approved_audit
            from scientist_core.research import claims as claim_lib
            manager.claim_registry = claim_lib.build_registry(
                self.state["run_id"], [parent, child])
            tree = {"research_id": self.state["run_id"], "research_question": self.plan["research_question"],
                    "status": "RESEARCHING", "current_hypothesis_id": "H1", "hypotheses": [parent, child],
                    "nodes": [trigger], "budget": {"cells_used": 2, "limits": {}}, "events": []}
            manager._prepare_derived_candidate(tree, child)
        self.assertEqual(child["status"], "QUEUED", child.get("failure_reason"))
        self.assertEqual(parent["status"], "INCONCLUSIVE")
        self.assertEqual(child["generated_plan"]["dataset"]["source"],
                         child["derivation_review"]["selected_dataset_source"]["url"])
        self.assertEqual(prepare.call_args.args[0].resolve(),
                         (hypothesis_directory(self.root, "H1-R1") / "preflight").resolve())
        self.assertTrue((hypothesis_directory(self.root, "H1-R1") / "假设.md").is_file())

    def test_optimization_derivation_reviews_resources_and_sources_without_novelty(self):
        """优化候选根据核验诊断衍生，照常通过 Claim、预算和来源校验。"""
        from types import SimpleNamespace
        from unittest.mock import patch

        from scientist_core.research.intent import MODE_PATH, SOLUTION_OPTIMIZATION
        from tests.test_innovation_workflow import innovative_hypothesis

        write_json_atomic(self.root / MODE_PATH, {"mode": SOLUTION_OPTIMIZATION, "reason": "改进现有算法"})
        planner = SimpleNamespace(assess_innovation_feasibility=lambda *args, **kwargs: {
            "decision": "FEASIBLE", "score": 0.9, "reason": "采用可执行的已有方案",
            "expected_cost": {"wall_minutes": 1.0, "api_cost_usd": 0.05},
        })
        manager = self.manager(planner, FakeSupervisor())
        manager.protocol = object()
        parent = self.plan["hypotheses"][0]
        child = innovative_hypothesis("H1-R1")
        child.update(parent_hypothesis_id="H1", origin="FAILURE_DERIVED", novelty_status="PENDING",
                     feasibility_status="PENDING", related_evidence_ids=[], status="CANDIDATE",
                     derived_from={"run_id": "PILOT-001", "finding_refs": ["finding-001"],
                                   "decision_id": "DEC-PILOT-001"})
        decision = {"derived_hypothesis": child, "required_checks": ["BUDGET", "NOVELTY_REVIEW"]}
        source = {"source_id": "verified-source", "url": "builtin:sklearn.iris", "status": "AVAILABLE"}
        tree = {"hypotheses": [parent], "budget": {"cells_used": 2}}
        with patch("scientist_core.research.manager.discover_sources", return_value=[source]), patch(
            "scientist_core.research.manager.screen_innovation_novelty",
            side_effect=AssertionError("优化候选不应触发新颖性审核"),
        ):
            issue = manager._prepare_derived_hypothesis(tree, parent, {}, decision)
        self.assertIsNone(issue)
        self.assertEqual(decision["derived_hypothesis"]["feasibility_status"], "FEASIBLE")
        self.assertNotIn("novelty_status", decision["derived_hypothesis"])
        self.assertEqual(set(decision["required_checks"]), {"BUDGET", "FEASIBILITY", "DATA_SOURCE", "PROTOCOL"})
        self.assertEqual(decision["derivation_review"]["selected_dataset_source"], source)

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

    def test_planner_component_failure_pauses_verified_run_and_resumes_without_execution(self):
        """RunAssessment 组件故障保留 Supervisor 结果，修复后恢复时不重跑训练。"""
        class UnavailablePlanner(FakePlanner):
            def analyze_experiment(self, spec, result, context):
                raise PlannerError("Planner analysis component is unavailable")

        supervisor = FakeSupervisor()
        paused = self.manager(UnavailablePlanner(), supervisor).run()
        self.assertEqual(paused["status"], "COMPONENT_PAUSED")
        verified = next(node for node in paused["nodes"] if node.get("spec"))
        self.assertEqual(verified["status"], "VERIFIED")
        self.assertEqual(verified["failure"]["category"], "COMPONENT_FAILURE")
        calls_before_resume = len(supervisor.runs)

        resumed = self.manager(FakePlanner(), supervisor).run()
        self.assertEqual(resumed["status"], "FEASIBILITY_COMPLETE")
        self.assertEqual(len(supervisor.runs), calls_before_resume + 1)
        self.assertEqual(supervisor.runs.count(verified["spec"]["experiment_id"]), 1)

    def test_required_plan_freezes_structured_registry_before_execution(self):
        """新实验计划声明 REQUIRED 时，Manager 必须冻结结构化 Registry。"""
        self.plan["claim_contract"] = "REQUIRED"
        write_json_atomic(self.plan_dir / "research_plan.v1.json", self.plan)
        tree = self.manager(FakePlanner(), FakeSupervisor()).run()
        self.assertEqual(tree["status"], "FEASIBILITY_COMPLETE")
        registry = read_json(self.root / "plan" / "claims.v1.json")
        self.assertEqual(registry["source"], "PLANNER")
        self.assertEqual([item["hypothesis_id"] for item in registry["hypotheses"]], ["H1", "H2"])
        summary = read_json(self.root / "plan" / "claim_registry_summary.json")
        self.assertEqual(summary["mode"], "REQUIRED")
        self.assertEqual(summary["legacy_claims"], 0)

    def test_required_plan_with_missing_claim_cannot_enter_execution(self):
        """REQUIRED 计划中任一 Hypothesis 缺结构化主张时，不得开始实验。"""
        self.plan["claim_contract"] = "REQUIRED"
        self.plan["hypotheses"][1].pop("scientific_claims")
        write_json_atomic(self.plan_dir / "research_plan.v1.json", self.plan)
        with self.assertRaisesRegex(ContractError, "结构化科学主张"):
            self.manager(FakePlanner(), FakeSupervisor()).run()
        self.assertFalse((self.root / "plan" / "claims.v1.json").exists())
        tree = read_json(self.root / "research" / "tree.json")
        self.assertFalse([node for node in tree["nodes"] if node.get("spec")])

    def test_not_applicable_plan_skips_registry(self):
        """NOT_APPLICABLE 明确不创建 Registry，也不写 Claim Evidence Snapshot。"""
        self.plan["claim_contract"] = "NOT_APPLICABLE"
        write_json_atomic(self.plan_dir / "research_plan.v1.json", self.plan)
        manager = self.manager(FakePlanner(), FakeSupervisor())
        tree = manager.run()
        self.assertEqual(tree["status"], "FEASIBILITY_COMPLETE")
        self.assertIsNone(manager.claim_registry)
        self.assertFalse((self.root / "plan" / "claims.v1.json").exists())
        self.assertFalse((self.root / "research" / "claim_evidence.json").exists())

    def test_plan_missing_claim_contract_fails_closed_without_migration(self):
        """新计划缺少 claim_contract 时阻断，不因字段缺失自动创建 Legacy Registry。"""
        self.plan.pop("claim_contract", None)
        write_json_atomic(self.plan_dir / "research_plan.v1.json", self.plan)
        original = (self.plan_dir / "research_plan.v1.json").read_bytes()
        manager = self.manager(FakePlanner(), FakeSupervisor())
        with self.assertRaisesRegex(ContractError, "缺少 claim_contract"):
            manager.run()
        self.assertFalse((self.root / "plan" / "claims.v1.json").exists())
        self.assertFalse((self.root / "plan" / "claim_contract_migration.json").exists())
        self.assertEqual((self.plan_dir / "research_plan.v1.json").read_bytes(), original)

    def test_required_claim_boundaries_reject_missing_registry_or_hypothesis_entry(self):
        """REQUIRED 下协议预留与 Claim Evidence 都要求 Registry 与当前条目。"""
        self.plan["claim_contract"] = "REQUIRED"
        write_json_atomic(self.plan_dir / "research_plan.v1.json", self.plan)
        manager = self.manager(FakePlanner(), FakeSupervisor())
        hypothesis = self.plan["hypotheses"][0]
        manager.claim_registry = None
        with self.assertRaisesRegex(ContractError, "协议预留.*缺少冻结 Claim Registry"):
            manager._reserve({}, hypothesis, "PILOT", None)
        with self.assertRaisesRegex(ContractError, "Claim Evidence.*缺少冻结 Claim Registry"):
            manager._write_claim_evidence({"hypotheses": [hypothesis]})
        manager.claim_registry = {"version": 1, "hypotheses": []}
        with self.assertRaisesRegex(ContractError, "协议预留.*缺少 H1 的 Claim 条目"):
            manager._reserve({}, hypothesis, "PILOT", None)
        with self.assertRaisesRegex(ContractError, "Claim Evidence.*缺少 H1 的 Claim 条目"):
            manager._write_claim_evidence({"hypotheses": [hypothesis]})

    def test_legacy_plan_recovers_without_rewriting_original_plan(self):
        """旧计划显式迁移后按 LEGACY 恢复，且不覆盖原文件。"""
        self.plan.pop("claim_contract", None)
        for hypothesis_item in self.plan["hypotheses"]:
            hypothesis_item.pop("scientific_claims", None)
        write_json_atomic(self.plan_dir / "research_plan.v1.json", self.plan)
        original = (self.plan_dir / "research_plan.v1.json").read_bytes()
        migration = migrate_legacy_research_plan(self.root, reason="恢复旧版本研究记录")
        self.assertEqual(migration["plan_sha256"], sha256_file(self.plan_dir / "research_plan.v1.json"))
        tree = self.manager(FakePlanner(), FakeSupervisor()).run()
        self.assertEqual(tree["status"], "FEASIBILITY_COMPLETE")
        self.assertEqual((self.plan_dir / "research_plan.v1.json").read_bytes(), original)
        registry = read_json(self.root / "plan" / "claims.v1.json")
        self.assertEqual(registry["source"], "LEGACY_DERIVED")
        self.assertTrue(registry["hypotheses"][0]["claims"][0]["legacy_unstructured"])
        summary = read_json(self.root / "plan" / "claim_registry_summary.json")
        self.assertEqual(summary["mode"], "LEGACY")
        self.assertEqual(read_json(self.root / "plan" / "claim_contract_migration.json")["result"], "LEGACY")

    def test_approved_derived_hypothesis_extends_registry_and_recovers_missing_sync(self):
        """批准 H1-R1 时追加 Registry v2；仅 Research Tree 落盘时恢复可补齐。"""
        self.plan["claim_contract"] = "REQUIRED"
        write_json_atomic(self.plan_dir / "research_plan.v1.json", self.plan)
        parent = {**self.plan["hypotheses"][0], "status": "INCONCLUSIVE"}
        child = {**self.plan["hypotheses"][0], "hypothesis_id": "H1-R1",
                 "parent_hypothesis_id": "H1", "origin": "FAILURE_DERIVED",
                 "novelty_status": "ACCEPTED", "feasibility_status": "FEASIBLE",
                 "revision_count": 1,
                 "derived_from": {"run_id": "run-trigger-0001", "finding_refs": ["finding-001"],
                                  "decision_id": "DEC-run-trigger-0001"},
                 "status": "CANDIDATE"}
        tree = {"schema_version": 1, "research_id": "research-user-decision",
                "research_question": "A sufficiently specific research question.",
                "status": "WAITING_HUMAN", "current_hypothesis_id": None,
                "hypotheses": [parent],
                "nodes": [{"node_type": "EXPERIMENT", "run_id": "run-trigger-0001",
                           "research_decision": {"decision_id": "DEC-run-trigger-0001",
                                                 "status": "WAITING_HUMAN"}}],
                "budget": {"cells_used": 2, "limits": {}}, "events": [],
                "pending_decision": {"schema_version": 1, "decision_id": "DEC-run-trigger-0001",
                    "trigger_run_id": "run-trigger-0001", "source_hypothesis_id": "H1",
                    "proposed_action": "SPAWN_HYPOTHESIS", "target_hypothesis_id": "H1-R1",
                    "derived_hypothesis": child,
                    "derivation_review": {"novelty_reviews": [], "required_checks": ["NOVELTY_REVIEW"],
                        "dataset_selection": {"selected_dataset_source_id": "source-001"},
                        "selected_dataset_source": {"source_id": "source-001", "status": "AVAILABLE"}},
                    "reason": "A verified finding supports a separate falsifiable mechanism.",
                    "evidence_refs": ["analysis:finding-001"], "required_checks": ["NOVELTY_REVIEW"],
                    "user_approval_required": True, "status": "WAITING_HUMAN"}}
        write_json_atomic(self.root / "research/tree.json", tree)
        self.assertFalse((self.root / "plan" / "claims.v1.json").exists())
        applied = apply_user_research_decision(self.root, "approve")
        self.assertEqual([item["hypothesis_id"] for item in applied["hypotheses"]], ["H1", "H1-R1"])
        registry = read_json(self.root / "plan" / "claims.v2.json")
        self.assertIn("H1-R1", [item["hypothesis_id"] for item in registry["hypotheses"]])
        self.assertEqual(registry["hypotheses"][0]["claims"][0]["claim_id"], "H1-C1")
        self.assertEqual(
            read_json(self.root / "plan" / "claim_registry_summary.json")["version"], 2)
        # 模拟崩溃：树已包含 H1-R1，但 Registry 仍停在 v1；恢复时自动补齐。
        write_json_atomic(self.root / "plan" / "claims.v1.json",
                          {**read_json(self.root / "plan" / "claims.v1.json")})
        (self.root / "plan" / "claims.v2.json").unlink()
        recovered = read_json(self.root / "plan" / "claims.v1.json")
        self.assertNotIn("H1-R1", [item["hypothesis_id"] for item in recovered["hypotheses"]])
        applied.update(status="INCONCLUSIVE")
        write_json_atomic(self.root / "research/tree.json", applied)
        manager = self.manager(FakePlanner(), FakeSupervisor())
        manager.run()
        self.assertEqual(manager.claim_registry["version"], 2)
        self.assertIn("H1-R1", [item["hypothesis_id"] for item in manager.claim_registry["hypotheses"]])

    def test_manager_passes_research_domain_to_analysis_and_decision_contexts(self):
        """结果分析与 ResearchDecision 的上下文必须携带任务 domain 供 Skill 匹配。"""
        class DomainPlanner(FakePlanner):
            def __init__(self):
                super().__init__()
                self.analysis_context = None
                self.decision_context = None

            def analyze_experiment(self, spec, result, context):
                self.analysis_context = dict(context)
                assessment = super().analyze_experiment(spec, result, context)
                if spec["hypothesis_id"] == "H1":
                    assessment.update(recommended_action="SWITCH_HYPOTHESIS",
                                      scientific_status="INCONCLUSIVE",
                                      supporting_evidence_ids=[])
                return assessment

            def propose_research_decision(self, assessment, context, candidates, history, budget):
                self.decision_context = dict(context)
                return {
                    "schema_version": 1, "decision_id": f"DEC-{assessment['run_id']}",
                    "trigger_run_id": assessment["run_id"], "source_hypothesis_id": "H1",
                    "proposed_action": "SWITCH_HYPOTHESIS", "target_hypothesis_id": "H2",
                    "reason": "H2 remains a useful independent candidate after H1 ended.",
                    "evidence_refs": assessment["supporting_evidence_ids"],
                    "required_checks": ["BUDGET", "PROTOCOL"],
                    "user_approval_required": True, "status": "PENDING_VALIDATION",
                }

        planner = DomainPlanner()
        task = {"question": self.plan["research_question"], "domain": "machine-learning",
                "budget": self.task["budget"], "constraints": {}}
        manager = ExperimentManager(self.root, read_json(self.root / "state.json"), task,
                                    planner, FakeSupervisor())
        manager.run()
        self.assertEqual(planner.analysis_context["domain"], "machine-learning")
        self.assertEqual(planner.decision_context["domain"], "machine-learning")


def manager_state() -> dict:
    """提供预算开始时间。"""
    return {"created_at": now_iso(), "run_id": "2026-11-30-001"}


if __name__ == "__main__":
    unittest.main()
