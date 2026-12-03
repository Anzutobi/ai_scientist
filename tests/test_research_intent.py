"""通过生产阶段注册表验证知识综合和实证研究的分流。"""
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
from scientist_core.contracts.loader import read_json, write_jsonl_atomic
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
        self.chat = Mock(return_value=self.knowledge_response())
        patcher = patch("scientist_core.stages.research_plan.ResearchChat", return_value=self.chat)
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def knowledge_response(reference="ev-001"):
        return {
            "summary": {"text": "两种方法使用不同的监督信号。", "support": "SYNTHESIS",
                        "scope": "标准表格分类与聚类", "evidence_refs": [reference]},
            "comparison_dimensions": [], "recommendations": [],
            "limitations": ["当前来源仅有摘要。"], "unanswered_questions": [],
        }

    def run_dir(self, question, *, with_evidence=True):
        config = Path(__file__).resolve().parents[1] / 'configs/feasibility_task.yaml'
        task = yaml.safe_load(config.read_text(encoding='utf-8'))
        task.update(task_id='research-test', question=question)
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
                report = read_json(root / "plan/knowledge_report.json")
                self.assertEqual(report["verification_status"], "LITERATURE_ONLY")
                self.assertEqual(report["sources"]["ev-001"]["year"], 2024)
                self.assertIn("https://doi.org/10.1000/knn",
                              (root / "paper/knowledge_report.md").read_text(encoding="utf-8"))
                self.assertEqual(orchestrator.validate_artifacts(root)["knowledge_report"], 1)
        self.registry["EXP"].run.assert_not_called()
        self.registry["DIAG"].run.assert_not_called()

    def test_experimental_intent_preserved_when_evidence_is_incomplete(self):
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
        root = self.run_dir("请先检查这份数据能否用于实验")
        state = orchestrator.run(root, self.registry, research=True)
        self.assertEqual(state["status"], "WAITING_HUMAN")
        self.assertEqual(read_json(root / "plan/research_mode.json")["mode"], "EXPLORATORY_ANALYSIS")
        self.registry["EXP"].run.assert_not_called()
        self.chat.assert_not_called()

    def test_unknown_reference_stops_report_delivery(self):
        root = self.run_dir("What is the difference between K-means and KNN?")
        self.chat.return_value = self.knowledge_response(reference="invented")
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
        self.assertEqual(read_json(next_run / "plan/research_mode.json")["mode"], "EXPERIMENTAL_VALIDATION")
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
        self.chat.assert_not_called()
