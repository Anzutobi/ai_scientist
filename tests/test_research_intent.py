"""通过生产阶段注册表验证知识综合和实证研究的分流。"""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from types import SimpleNamespace
from contextlib import redirect_stdout
from io import StringIO
from unittest.mock import Mock, patch

import yaml

from scientist_core import orchestrator
from scientist_core.cli import build_parser
from scientist_core.study_cli import _interview
from scientist_core.contracts.loader import read_json, write_json_atomic, write_jsonl_atomic
from scientist_core.research.intent import (DIRECT_EXPERIMENT, EXPERIMENTAL, EXPLORATORY, INNOVATION, KNOWLEDGE,
                                             REPRODUCTION, SOLUTION_OPTIMIZATION, select_research_mode)
from scientist_core.research.models import ResearchBrief
from scientist_core.stages.base import GateResult
from scientist_core.stages.registry import build_registry


class ResearchIntentTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.registry = build_registry(live=True, research=True)
        self.registry["LIT"] = Mock()
        self.registry["LIT"].run.return_value = GateResult()
        self.registry["EXP"] = Mock()
        self.registry["EXP"].run.return_value = GateResult()
        self.registry["DIAG"] = Mock()
        self.mode_response = {"mode": KNOWLEDGE, "reason": "用户希望了解已有研究和方法。"}
        self.reference = "ev-001"
        self.chat = Mock(side_effect=self.model_response)
        patcher = patch("scientist_core.stages.research_plan.ResearchChat", return_value=self.chat)
        patcher.start()
        self.addCleanup(patcher.stop)

    def model_response(self, messages):
        if "研究意图判断模式" in messages[0]["content"]:
            return self.mode_response
        return self.knowledge_response(reference=self.reference)

    def intent_calls(self):
        return [
            json.loads(call.args[0][-1]["content"]) for call in self.chat.call_args_list
            if "研究意图判断模式" in call.args[0][0]["content"]
        ]

    @staticmethod
    def knowledge_response(reference="ev-001"):
        return {
            "summary": {"text": "两种方法使用不同的监督信号。", "support": "SYNTHESIS",
                        "scope": "标准表格分类与聚类", "evidence_refs": [reference]},
            "comparison_dimensions": [], "recommendations": [],
            "limitations": ["当前来源仅有摘要。"], "unanswered_questions": [],
        }

    def run_dir(self, question, *, with_evidence=True, background="", experiment_cells=None):
        config = Path(__file__).resolve().parents[1] / 'configs/feasibility_task.yaml'
        task = yaml.safe_load(config.read_text(encoding='utf-8'))
        task.update(task_id='research-test', question=question, background=background)
        task['budget'].update(max_reading_rounds=0, max_deep_reads=0)
        if experiment_cells is not None:
            task['budget']['max_experiment_cells'] = experiment_cells
        source = self.root / "task.yaml"
        source.write_text(yaml.safe_dump(task, allow_unicode=True), encoding="utf-8")
        root = orchestrator.create_run(source, self.root / "runs")
        if with_evidence:
            write_jsonl_atomic(root / "literature/evidence.jsonl", [{
                "evidence_id": "ev-001", "source": {"type": "paper", "doi": "10.1000/knn"},
                "title": "Nearest neighbors and clustering", "year": 2024,
                "claim": "KNN classification uses known labels.",
                "quote": "The nearest-neighbor classifier uses labeled examples.",
                "locator": "abstract", "stance": "supports", "quality": "high",
                "retrieved_at": "2024-12-01T00:00:00Z",
            }])
        return root

    def test_open_questions_finish_without_experiment_or_protocol(self):
        for question in ("比较 KNN 和 K-means 的区别", "有什么方法能使小样本学习效果变好？",
                         "有什么好的方法可以提升小样本学习的效果？", "如何提升小样本学习的分类准确率？",
                         "不用做实验，简述 KNN 和 K-means 的区别。"):
            with self.subTest(question=question):
                root = self.run_dir(question)
                state = orchestrator.run(root, self.registry, research=True)
                self.assertEqual(state["status"], "DONE")
                for gate in ("03_exp", "04_diag"):
                    self.assertEqual(read_json(root / "gates" / f"{gate}.json")["verdict"], "SKIPPED_NOT_REQUIRED")
                self.assertFalse((root / "plan/hypothesis_pool.jsonl").exists())
                self.assertFalse((root / "research/protocols").exists())
                self.assertFalse((root / "research/tree.json").exists())
                mode = read_json(root / "plan/research_mode.json")
                self.assertEqual(mode, {**self.mode_response, "source": "PLANNER"})
                self.assertEqual(self.intent_calls()[-1]["question"], question)
                report = read_json(root / "plan/knowledge_report.json")
                self.assertEqual(report["verification_status"], "LITERATURE_ONLY")
                self.assertEqual(report["sources"]["ev-001"]["year"], 2024)
                self.assertIn("https://doi.org/10.1000/knn",
                              (root / "paper/knowledge_report.md").read_text(encoding="utf-8"))
                self.assertFalse((root / "paper/paper.tex").exists())
                self.assertFalse((root / "paper/claims.jsonl").exists())
                self.assertEqual(orchestrator.validate_artifacts(root)["knowledge_report"], 1)
        self.registry["EXP"].run.assert_not_called()
        self.registry["DIAG"].run.assert_not_called()

    def test_innovation_fallback_runs_only_knowledge_writer(self):
        """创新缺少可核验文献时通过生产阶段路由交付知识报告。"""
        self.mode_response = {"mode": INNOVATION, "reason": "需要探索新的改进思路。"}
        root = self.run_dir("研究一种改进小样本分类的新方法", with_evidence=False)
        with patch("scientist_core.stages.research_write.write_academic_paper_artifacts") as academic_writer:
            state = orchestrator.run(root, self.registry, research=True)

        self.assertEqual(state["status"], "DONE")
        self.assertEqual(read_json(root / "plan/research_mode.json")["mode"], KNOWLEDGE)
        self.assertEqual(read_json(root / "plan/knowledge_report.json")["verification_status"], "LITERATURE_ONLY")
        self.assertEqual({item.name for item in (root / "paper").iterdir()}, {"knowledge_report.md"})
        self.registry["EXP"].run.assert_not_called()
        self.registry["DIAG"].run.assert_not_called()
        academic_writer.assert_not_called()

    def test_resume_recovers_legacy_effect_misclassification(self):
        root = self.run_dir("有什么好的方法可以提升小样本学习的效果？")
        previous = {"mode": "EXPERIMENTAL_VALIDATION", "reason": "问题要求验证指定指标或基线上的效果"}
        write_json_atomic(root / "plan/research_mode.json", previous)
        charter = root / "research/protocols/charter-v001.json"
        write_json_atomic(charter, {"verdict": "NEEDS_REVISION"})
        state = orchestrator.load_state(root)
        state.update(workflow="research", stage="PLAN", status="WAITING_HUMAN")
        orchestrator.save_state(root, state)
        self.registry["LIT"].run.side_effect = AssertionError("saved literature must be reused")
        with patch("scientist_core.stages.research_plan.ProtocolManagement") as protocol:
            orchestrator.resume(root)
            result = orchestrator.run(root, self.registry, research=True)
            protocol.assert_not_called()
        self.assertEqual(result["status"], "DONE")
        self.assertEqual(read_json(root / "plan/research_mode.previous.json"), previous)
        self.assertEqual(read_json(root / "plan/research_mode.json"), {**self.mode_response, "source": "PLANNER"})
        self.assertEqual(len(self.intent_calls()), 1)
        self.assertEqual(read_json(charter), {"verdict": "NEEDS_REVISION"})
        self.assertTrue((root / "paper/knowledge_report.md").is_file())
        self.assertEqual(read_json(root / "gates/03_exp.json")["verdict"], "SKIPPED_NOT_REQUIRED")
        self.registry["EXP"].run.assert_not_called()

    def test_active_experiment_keeps_its_mode(self):
        question = "有什么好的方法可以提升小样本学习的效果？"
        root = self.run_dir(question)
        previous = {"mode": "EXPERIMENTAL_VALIDATION", "reason": "问题要求验证指定指标或基线上的效果"}
        write_json_atomic(root / "plan/research_mode.json", previous)
        write_json_atomic(root / "plan/research_plan.v1.json", {})
        classify = Mock()
        self.assertEqual(select_research_mode(root, ResearchBrief(question, "", {}, {}), classify), previous)
        classify.assert_not_called()

    def test_planner_can_route_the_same_question_by_background(self):
        question = "Iris 上标准化能改善 KNN 的分类准确率吗？"
        for background, expected in (
            ("只需梳理已发表的比较结果。", KNOWLEDGE),
            ("请实测，并用相同的留出划分比较。", EXPERIMENTAL),
        ):
            with self.subTest(background=background):
                self.mode_response = {"mode": expected, "reason": background}
                root = self.run_dir(question, background=background)
                orchestrator.run(root, self.registry, research=True)
                self.assertEqual(read_json(root / "plan/research_mode.json")["mode"], expected)
                self.assertEqual(self.intent_calls()[-1]["background"], background)

    def test_intent_distinguishes_expected_deliverables_and_negation(self):
        """核对分类指引和现有模式 Schema 可以承载成对的任务意图。"""
        from scientist_core.research.planner import ResearchPlanner

        for question, expected in (
            ("有什么方法可以提升小样本学习效果？", KNOWLEDGE),
            ("帮我在这个小样本数据集上尝试不同方法，找到泛化效果最好的方案", SOLUTION_OPTIMIZATION),
            ("提出一种新的小样本学习方法，并验证是否优于已有方法", INNOVATION),
            ("比较 KNN 和随机森林在这个数据集上的准确率", DIRECT_EXPERIMENT),
            ("复现这篇论文中的算法", REPRODUCTION),
            ("帮我训练一个效果尽可能好的分类模型，不要求创新", SOLUTION_OPTIMIZATION),
            ("只想综述已有论文，不做实验", KNOWLEDGE),
            ("在给定数据集上尝试特征选择、采样、不同模型，寻找性能最好的组合", SOLUTION_OPTIMIZATION),
        ):
            with self.subTest(question=question):
                root = self.run_dir(question, with_evidence=False)
                self.mode_response = {"mode": expected, "reason": "按任务要求的交付物判断。"}
                planner = ResearchPlanner(self.chat)
                decision = select_research_mode(root, ResearchBrief(question, "", {}, {}), planner.classify_intent)
                self.assertEqual(decision["mode"], expected)
                system = self.chat.call_args.args[0][0]["content"]
                self.assertIn(question, system)
                self.assertIn(expected, system)
                self.assertIn("理解否定、条件", system)
                self.assertEqual(self.intent_calls()[-1]["question"], question)

    def test_optimization_runs_comparable_pilots_then_confirms_one_candidate(self):
        """通过生产 PLAN 和 EXP 阶段验证模式、可比 Pilot、确认预算及可读报告。"""
        from scientist_core.research.catalog import experiment_entry
        from scientist_core.research.claims import CLAIM_MODE_REQUIRED
        from scientist_core.research.dataset_constraints import parse_dataset_constraints
        from scientist_core.research.layout import overview_path
        from tests.test_research_manager import FakePlanner, FakeSupervisor
        from tests.test_research_planner import hypothesis

        question = "我有一个类别不平衡的分类数据集，请尝试不同算法、采样和训练策略，选出更稳定的方案，不要求新算法。"
        entry = experiment_entry("sklearn.wine.v1")
        proposals = []
        methods = ("classification.decision_tree", "classification.random_forest", "classification.scaled_logistic")
        for index, method in enumerate(methods, 1):
            candidate = hypothesis(f"H{index}")
            candidate.update(
                claim=f"{method} improves Macro-F1 over plain logistic regression.",
                mechanism=f"Fit and compare the registered {method} configuration.",
                candidate_experiment_id=entry["executor_id"], dataset_candidates=[entry["dataset_ref"]],
                baseline_candidates=[entry["baseline_ref"]], method_candidates=[method],
                metric_candidates=["macro_f1"], related_evidence_ids=["ev-001"] if index == 2 else [],
            )
            candidate["scientific_claims"][0].update(statement=candidate["claim"], metric="macro_f1")
            proposals.append(candidate)

        def respond(messages):
            system, payload = messages[0]["content"], json.loads(messages[-1]["content"])
            if "研究意图判断模式" in system:
                return {"mode": SOLUTION_OPTIMIZATION, "reason": "用户要求实测并比较已有方法。"}
            if "protocol_review_kind" in payload:
                return {"verdict": "APPROVED", "reason": "协议使用配对留出与登记评价器。", "issues": [], "evidence_refs": []}
            if "文献综合模式" in system:
                return {"summary": "已有方法可供比较，效果仍需实测。", "evidence_refs": ["ev-001"]}
            if "设计 2–5 个" in system:
                self.assertIn("朴素基线可以没有论文出处", system)
                return {"hypotheses": proposals}
            if "推荐优先验证" in system:
                return {"recommended_hypothesis_id": "H1", "reason": "先测成本较低的树模型。"}
            raise AssertionError(system[:200])

        class OptimizationPlanner(FakePlanner):
            def assess_dataset(self, *_):
                """测试使用已登记数据，按同一入口提供可行性回调。"""
                return {"verdict": "SUITABLE", "reason": "登记数据支持该分类实验。"}

            def design_pilot(self, brief, selected, research_id, catalog, identifier, kind, previous, **context):
                """用同一登记数据、主指标和基线设计匹配的 Pilot 与确认实验。"""
                spec = super().design_pilot(brief, selected, research_id, catalog, identifier, kind, previous, **context)
                spec.update({key: entry[key] for key in ("executor_id", "dataset_ref", "split_ref",
                                                         "baseline_ref", "evaluator_ref")})
                spec.update(method_ref=selected["method_candidates"][0], primary_metric="macro_f1",
                            secondary_metrics=[], metric_directions={"macro_f1": "maximize"})
                spec["resource_budget"]["max_evaluator_calls"] = 1
                return spec

        class OptimizationSupervisor(FakeSupervisor):
            def execute(self, research_id, spec, directory, pilot_directory=None):
                """模拟 Supervisor 交付带可比划分摘要的核验结果。"""
                result = super().execute(research_id, spec, directory, pilot_directory)
                gain = 0.12 if spec["hypothesis_id"] == "H2" else 0.04
                result["metrics"].update(baseline_macro_f1=0.70, candidate_macro_f1=0.70 + gain,
                                         delta_macro_f1=gain, improvement_macro_f1=gain)
                result["pilot_comparison_sha256"] = "c" * 64
                return result

        planner, supervisor = OptimizationPlanner(), OptimizationSupervisor()
        supervisor.evaluators = {entry["evaluator_ref"]: {"status": "APPROVED", "supported_metrics": entry["metrics"]}}
        self.chat.config = SimpleNamespace(model="optimization-test")
        self.chat.side_effect = respond
        self.registry["EXP"] = build_registry(live=True, research=True)["EXP"]
        self.registry["DIAG"].run.return_value = GateResult()
        self.registry["WRITE"] = Mock()
        self.registry["WRITE"].run.return_value = GateResult()
        run = self.run_dir(question, experiment_cells=10)
        with (patch("scientist_core.stages.research_plan._dataset_constraints_snapshot",
                    side_effect=lambda ctx, *args: parse_dataset_constraints(ctx.task)),
              patch("scientist_core.stages.research_experiment.ResearchChat", return_value=self.chat),
              patch("scientist_core.stages.research_experiment.ResearchPlanner", return_value=planner),
              patch("scientist_core.stages.research_experiment.SupervisorAdapter", return_value=supervisor),
              patch("scientist_core.stages.research_plan._innovation_plan") as innovation,
              patch("scientist_core.research.manager.screen_innovation_novelty") as novelty,
              patch("scientist_core.research.planner.ResearchPlanner.resolve_direct_experiment") as direct):
            state = orchestrator.run(run, self.registry, research=True)
        self.assertEqual(state["status"], "DONE", read_json(run / "gates/02_plan.json"))
        innovation.assert_not_called()
        novelty.assert_not_called()
        direct.assert_not_called()
        self.registry["LIT"].run.assert_called_once()
        self.assertEqual(read_json(run / "plan/research_mode.json")["mode"], SOLUTION_OPTIMIZATION)
        plan = read_json(run / "plan/research_plan.v1.json")
        self.assertEqual(plan["claim_contract"], CLAIM_MODE_REQUIRED)
        self.assertEqual(len(plan["hypotheses"]), 3)
        self.assertFalse((run / "plan/innovation_discovery.json").exists())
        self.assertFalse((run / "plan/user_experiment_spec.json").exists())
        tree = read_json(run / "research/tree.json")
        self.assertEqual(tree["status"], "FEASIBILITY_COMPLETE", [h.get("failure_reason") for h in tree["hypotheses"]])
        self.assertEqual(tree["budget"]["cells_used"], 10)
        self.assertEqual([(node["hypothesis_id"], node["spec"]["experiment_kind"]) for node in tree["nodes"]
                          if node.get("spec")], [("H1", "PILOT"), ("H2", "PILOT"), ("H2", "CONFIRMATION")])
        self.assertTrue(all("protocol_binding" in node["spec"] for node in tree["nodes"] if node.get("spec")))
        report = overview_path(run, state).read_text(encoding="utf-8")
        self.assertIn("同一比较范围内领先候选 · H2", report)
        self.assertIn("独立确认 · 当前范围内获得支持", report)
        self.assertNotIn("新颖性审查淘汰", report)

    def test_optimizer_ranks_only_same_verified_scope_and_honors_minimization(self):
        """绝对分数更低但来自不同留出划分的候选不进入同组排名。"""
        from scientist_core.research.policy import optimization_candidates

        runs = []
        for identifier, score, partition in (("H1", 0.3, "same"), ("H2", 0.2, "same"), ("H3", 0.1, "different")):
            runs.append({"hypothesis_id": identifier, "run_id": f"run-{identifier}", "status": "VERIFIED",
                         "spec": {"experiment_kind": "PILOT", "primary_metric": "mae",
                                  "metric_directions": {"mae": "minimize"}},
                         "assessment": {"verification_status": "VERIFIED"},
                         "result": {"metrics": {"candidate_mae": score}, "pilot_comparison_sha256": partition}})
        tree = {"hypotheses": [{"hypothesis_id": node["hypothesis_id"], "status": "PROMISING"} for node in runs],
                "nodes": runs}
        self.assertEqual([node["hypothesis_id"] for node in optimization_candidates(tree)], ["H2", "H1"])

    def test_invalid_planner_mode_leaves_the_run_at_plan(self):
        self.mode_response = {"mode": "UNKNOWN", "reason": "测试无效模式。"}
        root = self.run_dir("研究一下这是什么。")
        state = orchestrator.run(root, self.registry, research=True)
        self.assertEqual((state["stage"], state["status"]), ("PLAN", "WAITING_HUMAN"))
        self.assertEqual(read_json(root / "gates/02_plan.json")["checks"][0]["id"], "RESEARCH-MODE")
        self.assertFalse((root / "plan/research_mode.json").exists())
        self.registry["EXP"].run.assert_not_called()

    def test_experimental_intent_preserved_when_evidence_is_incomplete(self):
        self.mode_response = {"mode": EXPERIMENTAL, "reason": "需要实际比较留出集准确率。"}
        root = self.run_dir("标准化在 Iris 数据集上是否提升 KNN 的分类准确率？")
        state = orchestrator.run(root, self.registry, research=True)
        self.assertEqual(state["status"], "WAITING_HUMAN")
        self.assertEqual(state["attempts"]["PLAN"], 1)
        mode = read_json(root / "plan/research_mode.json")
        self.assertEqual(mode["mode"], "EXPERIMENTAL_VALIDATION")
        self.assertTrue((root / "plan/knowledge_report.json").is_file())
        self.registry["EXP"].run.assert_not_called()
        self.chat.side_effect = AssertionError("resume must reuse stored mode and report")
        orchestrator.resume(root)
        self.assertEqual(orchestrator.run(root, self.registry, research=True)["stage"], "PLAN")
        self.assertEqual(read_json(root / "plan/research_mode.json"), mode)

    def test_unavailable_exploration_does_not_schedule_an_experiment(self):
        self.mode_response = {"mode": EXPLORATORY, "reason": "用户希望检查数据质量。"}
        root = self.run_dir("请先检查这份数据能否用于实验")
        state = orchestrator.run(root, self.registry, research=True)
        self.assertEqual(state["status"], "WAITING_HUMAN")
        self.assertEqual(read_json(root / "plan/research_mode.json")["mode"], "EXPLORATORY_ANALYSIS")
        self.registry["EXP"].run.assert_not_called()
        self.assertEqual(self.chat.call_count, 1)
        self.assertEqual(len(self.intent_calls()), 1)

    def test_unknown_reference_stops_report_delivery(self):
        root = self.run_dir("What is the difference between K-means and KNN?")
        self.reference = "invented"
        state = orchestrator.run(root, self.registry, research=True)
        self.assertEqual(state["stage"], "PLAN")
        self.assertEqual(state["status"], "WAITING_HUMAN")
        self.assertFalse((root / "plan/knowledge_report.json").exists())

    def test_followup_reuses_literature_with_a_new_experiment_protocol(self):
        previous = self.run_dir("KNN 与 K-means 有什么区别？")
        orchestrator.run(previous, self.registry, research=True)
        data = self.root / "examples.csv"
        data.write_text("x,y\n1,2\n", encoding="utf-8")
        args = build_parser().parse_args(["study", "--from-knowledge", str(previous), "--data", str(data)])
        with redirect_stdout(StringIO()), patch("scientist_core.study_cli.study_title", return_value="聚类验证"), patch(
            "builtins.input", side_effect=[
                "在指定数据上比较两种聚类方法的轮廓系数", "", "", "", "", str(self.root / "runs"), "",
            ],
        ):
            next_run = _interview(args.data, from_knowledge=args.from_knowledge)
        state = orchestrator.load_state(next_run)
        self.assertEqual(state["stage"], "PLAN")
        self.assertEqual(state["knowledge_origin"]["run_id"], orchestrator.load_state(previous)["run_id"])
        mode = read_json(next_run / "plan/research_mode.json")
        self.assertEqual(mode["mode"], EXPERIMENTAL)
        self.assertEqual(mode["source"], "EXPLICIT_REQUEST")
        for path in ("literature/evidence.jsonl", "literature/prior_knowledge_report.json", "inputs/dataset"):
            self.assertTrue((next_run / path).is_file())
        self.assertFalse((next_run / "research/tree.json").exists())

    def test_no_evidence_records_limitations_without_model_claims(self):
        root = self.run_dir("KNN 与 K-means 有什么区别？", with_evidence=False)
        state = orchestrator.run(root, self.registry, research=True)
        self.assertEqual(state["status"], "DONE")
        report = read_json(root / "plan/knowledge_report.json")
        self.assertIsNone(report["summary"])
        self.assertEqual(report["unanswered_questions"], ["KNN 与 K-means 有什么区别？"])
        self.assertEqual(self.chat.call_count, 1)
        self.assertEqual(len(self.intent_calls()), 1)
