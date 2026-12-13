"""结构修订能力缺口：识别无法由修订通道表达的修改并升级人工。"""
from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from scientist_core.contracts.loader import now_iso
from scientist_core.research.manager import ExperimentManager
from scientist_core.research.protocol_management import ProtocolManagement
from scientist_core.research.structural_revision import escalation_reason, unsupported_operations
from tests.test_research_manager import FakePlanner, FakeSupervisor, plan_fixture

APPROVE = {"verdict": "APPROVED", "reason": "本轮设计与已核对证据支持该试验。",
           "issues": [], "evidence_refs": []}
DRAFT = {"experimental_procedure": {"baseline": {"steps": [{"operation": "fit_estimator"}]},
                                    "candidate": {"steps": [{"operation": "fit_estimator"}]}}}


def issue(action: str, *, field: str = "experimental_procedure", severity: str = "blocking",
          identifier: str = "issue-1") -> dict:
    """构造一条与真实审稿输出同构的问题。"""
    return {"issue_id": identifier, "category": "controls", "field": field, "severity": severity,
            "blocking_scope": ["PILOT"], "reason": "缺少必要对照。", "action": action}


class StructuralRevisionUnitTests(unittest.TestCase):
    """不需要运行 Manager 的动作识别测试。"""

    def test_add_control_arm_without_alternative_is_unsupported(self):
        """要求新增对照臂且没有替代路径时，修订通道无法完成。"""
        problems = unsupported_operations(
            DRAFT, [issue("Add an unweighted ensemble arm as a control.")], {"baseline_candidates": ["lr"]})
        self.assertEqual([item["operation"] for item in problems], ["add_arm"])
        self.assertIn("不能新增", problems[0]["reason"])

    def test_add_arm_with_explicit_alternative_is_left_to_revision(self):
        """意见给出"或由基线承担对照"时交给 Planner 走可执行路径。"""
        action = ("Add an unweighted ensemble arm as a control, or explicitly state that the "
                  "baseline will serve as this control if changed accordingly.")
        self.assertEqual(unsupported_operations(DRAFT, [issue(action)], {}), [])

    def test_add_step_to_existing_arm_is_supported(self):
        """为已有实验臂补步骤属于当前修订通道能表达的修改。"""
        problems = unsupported_operations(
            DRAFT, [issue("Add explicit steps for missingness injection at the beginning of each arm's procedure.",
                          field="experimental_procedure")], {})
        self.assertEqual(problems, [])

    def test_step_on_missing_arm_is_unsupported(self):
        """为不存在的对照臂补步骤同样无法由修订通道完成。"""
        problems = unsupported_operations(
            DRAFT, [issue("Add a scoring step to the control arm.",
                          field="experimental_procedure.control.steps")], {})
        self.assertEqual([item["operation"] for item in problems], ["add_step"])
        self.assertEqual(problems[0]["target"], "control")

    def test_remove_or_replace_arm_is_unsupported(self):
        """删除或替换实验臂会改变实验组集合，必须交人工。"""
        removed = unsupported_operations(DRAFT, [issue("Remove the control arm from the design.",
                                                       identifier="remove")], {})
        replaced = unsupported_operations(DRAFT, [issue("Replace the control arm with a second baseline.",
                                                        identifier="replace")], {})
        self.assertEqual([item["operation"] for item in removed], ["remove_arm"])
        self.assertEqual([item["operation"] for item in replaced], ["replace_arm"])

    def test_metric_issue_and_warning_are_not_structural(self):
        """普通字段意见与非阻断建议不触发结构升级。"""
        metric = issue("Remove selection_stability_jaccard from the pilot secondary metrics.",
                       field="secondary_metrics")
        warning = issue("Add a control arm as a future extension.", severity="warning")
        self.assertEqual(unsupported_operations(DRAFT, [metric, warning], {}), [])

    def test_escalation_reason_names_issue_and_operation(self):
        """升级理由要能让研究者直接定位问题与所需操作。"""
        problems = unsupported_operations(DRAFT, [issue("Add a control arm.")], {})
        reason = escalation_reason(problems)
        self.assertIn("结构修订超出当前机制", reason)
        self.assertIn("issue-1", reason)
        self.assertIn("add_arm", reason)


class StructuralRevisionManagerTests(unittest.TestCase):
    """在真实 Manager 流程中验证不会进入退修循环。"""

    def setUp(self):
        """建立与协议测试一致的隔离研究目录。"""
        temporary = TemporaryDirectory(prefix="structural-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.plan = plan_fixture()
        self.state = {"created_at": now_iso(), "output_layout": "by_hypothesis"}
        self.task = {"question": self.plan["research_question"], "domain": "ML", "constraints": {},
                     "budget": {"max_wall_minutes": 10, "max_cost_usd": 1, "max_experiment_cells": 12}}
        from scientist_core.contracts.loader import write_json_atomic
        write_json_atomic(self.root / "plan/research_plan.v1.json", self.plan)
        write_json_atomic(self.root / "plan/recommendation.json",
                          {"recommended_hypothesis_id": "H1", "reason": "先验证 H1"})
        self.supervisor = FakeSupervisor()
        self.supervisor.evaluators = {"builtin.classification.v1": {
            "status": "APPROVED", "supported_metrics": ["accuracy", "macro_f1", "balanced_accuracy"]}}

    def manager(self, reviewer):
        """用真实 ProtocolManagement 和替身 Planner 构造 Manager。"""
        protocol = ProtocolManagement(self.root, self.state, self.task, reviewer, "review-fixture")
        return ExperimentManager(self.root, self.state, self.task, FakePlanner(), self.supervisor,
                                 protocol=protocol)

    def test_control_arm_request_escalates_without_burning_revisions(self):
        """审稿要求新增对照臂时只审一次即升级人工，不进入四轮退修。"""
        calls = []

        def reviewer(messages):
            args = json.loads(messages[-1]["content"])
            kind = args.get("protocol_review_kind")
            calls.append(kind)
            if kind == "experiment":
                return {"verdict": "NEEDS_REVISION",
                        "reason": "候选是不确定性加权集成，缺少无权重集成对照臂。",
                        "issues": [{
                            "issue_id": "missing-unweighted-control", "category": "controls",
                            "field": "experimental_procedure", "severity": "blocking",
                            "blocking_scope": ["PILOT"],
                            "reason": ("The candidate ensembles three classifiers with uncertainty weights, "
                                       "but the draft has no unweighted ensemble arm to isolate the contribution."),
                            "action": ("Add an unweighted ensemble arm as a control, equal average of the "
                                       "same three base classifiers."),
                        }]}
            return APPROVE

        manager = self.manager(reviewer)
        tree = manager.run()
        h1 = tree["hypotheses"][0]
        self.assertEqual(h1["status"], "BLOCKED_PROTOCOL")
        self.assertTrue(h1["protocol_review"]["needs_manual_resolution"])
        self.assertIn("结构修订超出当前机制", h1["protocol_review"]["reason"])
        self.assertIn("missing-unweighted-control", h1["protocol_review"]["reason"])
        self.assertEqual(calls.count("experiment"), 2, "每个候选只审一次，不进入退修循环")
        self.assertTrue(any(event["event"] == "PROTOCOL_STRUCTURAL_ESCALATED" for event in tree["events"]))
        self.assertEqual(tree["status"], "WAITING_HUMAN")
        self.assertEqual(manager.protocol_revision_state.get("H1", {}), {})


if __name__ == "__main__":
    unittest.main()
