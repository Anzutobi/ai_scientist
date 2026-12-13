"""交互建档、预算校验和暂停后续跑的命令行测试。"""
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from scientist_core.cli import main
from scientist_core.contracts.loader import load_task, sha256_file
from scientist_core.research.resources import prepare_resources


class StudyIntakeTests(unittest.TestCase):
    """在无需模型服务的情况下检查终端入口。"""

    def test_cancel_does_not_create_output(self):
        """取消时不创建任务和输出目录。"""
        with TemporaryDirectory() as temporary, redirect_stdout(StringIO()):
            destination = Path(temporary) / "研究"
            with patch("builtins.input", side_effect=[
                "怎样改善表格分类的泛化表现？", "", "", "", "", str(destination), "q",
            ]):
                self.assertEqual(main(["study"]), 0)
            self.assertFalse(destination.exists())

    def test_saves_background_and_resumes_without_asking_again(self):
        """预算输入可纠正，暂停任务可用同一命令恢复。"""
        with TemporaryDirectory() as temporary, redirect_stdout(StringIO()) as output:
            destination = (Path(temporary) / "研究 记录").resolve()
            from scientist_core.research.budget import BudgetError

            with patch("scientist_core.stages.research_literature.ResearchChat",
                       side_effect=BudgetError("测试模型配置缺失")) as chat, \
                 patch("scientist_core.research.naming.ResearchChat", side_effect=BudgetError("未配置模型")):
                with patch("builtins.input", side_effect=[
                    "太短", "怎样改善表格分类的泛化表现？", "", "只用公开数据",
                    "nan", "20", "0", f'"{destination}"', "",
                ]):
                    self.assertEqual(main(["study"]), 2)
                run = next(destination.iterdir())
                task = load_task(run / "task.yaml")
                self.assertEqual(task["background"], "只用公开数据")
                self.assertEqual(task["budget"]["max_wall_minutes"], 20)
                self.assertEqual(task["budget"]["max_cost_usd"], 0)
                self.assertTrue(task["constraints"]["no_paid_apis"])
                self.assertIn(f'study --resume "{run}"', output.getvalue())
                self.assertTrue(run.name.endswith("_怎样改善表格分类的泛化表现"))
                report = (run / "总览.md").read_text(encoding="utf-8")
                self.assertIn("文献检索待处理 · 测试模型配置缺失", report)
                self.assertIn("尚未启动实验", report)
                calls_before = chat.call_count
                with patch("builtins.input", side_effect=AssertionError("恢复不应重复访谈")):
                    self.assertEqual(main(["study", "--resume", str(run)]), 2)
                self.assertGreater(chat.call_count, calls_before)
                self.assertEqual(list(destination.iterdir()), [run])

    def test_protocol_answers_file_requires_resume(self):
        """复核答复文件只用于恢复待复核研究，不能用在新建任务上。"""
        with redirect_stdout(StringIO()), patch("builtins.input", side_effect=AssertionError("不应进入访谈")):
            self.assertEqual(main(["study", "--protocol-answers", "answers.json"]), 2)

    def test_local_dataset_is_available_from_run_snapshot(self):
        """本地数据只需在建档时提供，实验读取带校验和的任务快照。"""
        with TemporaryDirectory() as temporary, redirect_stdout(StringIO()):
            root = Path(temporary)
            original = root / "自己 的数据.csv"
            original.write_text("x,label\n1,0\n2,1\n", encoding="utf-8")
            runs = root / "runs"
            with patch("scientist_core.study_cli.study_title", return_value="数据测试"), \
                 patch("scientist_core.study_cli.orchestrator.run", return_value={"status": "DONE"}), \
                 patch("builtins.input", side_effect=["怎样改善分类结果？", "", "label 为目标列", "", "", str(runs), ""]):
                main(["study", "--data", str(original)])
            run, = runs.iterdir()
            task = load_task(run / "task.yaml")
            self.assertEqual(task["dataset_input"]["sha256"], sha256_file(original))
            self.assertEqual(task["dataset_input"]["format"], "csv")
            self.assertNotIn(str(original), (run / "task.yaml").read_text(encoding="utf-8"))
            original.unlink()
            spec = {"generated_plan": {
                "task_type": "classification",
                "dataset": {"ref": "study.dataset", "source": "input:dataset", "format": "csv", "target": "label"},
                "metrics": {"accuracy": {"recipe": "accuracy", "direction": "maximize"}},
            }}
            manifest = prepare_resources(root / "experiment", spec, deadline=time.monotonic() + 10,
                                         byte_limit=1024, offline=True, pilot=None, input_run=run)
            self.assertEqual(manifest["files"][0]["sha256"], task["dataset_input"]["sha256"])
