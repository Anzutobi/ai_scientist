"""通过生产阶段注册表验证知识综合和实证研究的分流。"""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from contextlib import redirect_stdout
from io import StringIO
from unittest.mock import Mock, patch

import yaml

from scientist_core import orchestrator
from scientist_core.cli import build_parser
from scientist_core.study_cli import _interview
from scientist_core.contracts.loader import read_json, write_json_atomic, write_jsonl_atomic
from scientist_core.research.intent import EXPERIMENTAL, EXPLORATORY, INNOVATION, KNOWLEDGE, select_research_mode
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

    def run_dir(self, question, *, with_evidence=True, background=""):
        config = Path(__file__).resolve().parents[1] / 'configs/feasibility_task.yaml'
        task = yaml.safe_load(config.read_text(encoding='utf-8'))
        task.update(task_id='research-test', question=question, background=background)
        task['budget'].update(max_reading_rounds=0, max_deep_reads=0)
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
