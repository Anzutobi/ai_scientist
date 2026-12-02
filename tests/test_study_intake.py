"""交互建档、预算校验和暂停后续跑的命令行测试。"""
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scientist_core.cli import main
from scientist_core.contracts.loader import load_task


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
