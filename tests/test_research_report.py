"""Verify report generation remains usable for partially screened candidates."""
from __future__ import annotations

import sys
from pathlib import Path
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scientist_core.contracts.loader import write_json_atomic
from scientist_core.research.report import write_report


class ResearchReportTests(unittest.TestCase):
    def test_plan_failure_with_unscreened_hypothesis_still_writes_overview(self):
        """候选尚未进入 Manager 排程时仍生成可读的失败总览。"""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "plan").mkdir()
            write_json_atomic(root / "task.yaml", {})
            write_json_atomic(root / "plan/research_mode.json", {
                "mode": "INNOVATION_DISCOVERY", "reason": "测试初筛失败路径",
            })
            (root / "plan/hypothesis_pool.jsonl").write_text(
                '{"hypothesis_id":"H1","claim":"A generated candidate without a screening status."}\n',
                encoding="utf-8",
            )
            state = {"run_id": "report-fixture", "status": "WAITING_HUMAN", "stage": "PLAN"}

            report = write_report(root, state, {"status": "WAITING_HUMAN", "hypotheses": [], "nodes": [], "events": []})

            content = report.read_text(encoding="utf-8")
            self.assertIn("H1", content)
            self.assertIn("候选", content)


if __name__ == "__main__":
    unittest.main()
