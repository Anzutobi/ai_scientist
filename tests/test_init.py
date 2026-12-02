# -*- coding: utf-8 -*-
"""init：task.yaml -> run 目录 -> state.json。"""

from __future__ import annotations

import tempfile
import unittest
from datetime import date
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scientist_core import orchestrator  # noqa: E402
from scientist_core.contracts.ids import is_run_id, next_run_id  # noqa: E402
from scientist_core.contracts.loader import ContractError, sha256_file  # noqa: E402

TASK_YAML = """\
task_id: toy-state-machine
question: Does the state machine reach DONE without any model call?
domain: machine-learning
deliverables:
  - plan
budget:
  max_llm_calls: 10
  max_wall_minutes: 5
  max_cost_usd: 0.1
"""


class InitTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.runs_root = self.root / "runs"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _task_file(self, text: str = TASK_YAML) -> Path:
        path = self.root / "task.yaml"
        path.write_text(text, encoding="utf-8")
        return path

    def test_create_run_layout_and_state(self) -> None:
        task_path = self._task_file()
        run_dir = orchestrator.create_run(task_path, self.runs_root)

        self.assertTrue(is_run_id(run_dir.name))
        self.assertTrue((run_dir / "gates").is_dir())
        self.assertTrue((run_dir / "state.json").is_file())

        snapshot = run_dir / "task.yaml"
        self.assertEqual(snapshot.read_bytes(), task_path.read_bytes())

        state = orchestrator.load_state(run_dir)
        self.assertEqual(state["run_id"], run_dir.name)
        self.assertEqual(state["stage"], "LIT")
        self.assertEqual(state["status"], "RUNNING")
        self.assertEqual(state["attempts"], {})
        self.assertEqual(state["history"][0]["event"], "START")
        self.assertEqual(state["task_sha1"], sha256_file(snapshot))

    def test_run_id_increments_within_day(self) -> None:
        task_path = self._task_file()
        first = orchestrator.create_run(task_path, self.runs_root)
        second = orchestrator.create_run(task_path, self.runs_root)
        self.assertTrue(first.name.endswith("-001"))
        self.assertTrue(second.name.endswith("-002"))

    def test_next_run_id_uses_existing_sequence(self) -> None:
        day = date(2026, 11, 24)
        (self.runs_root / "2026-11-24-004").mkdir(parents=True)
        (self.runs_root / "2026-11-24-002").mkdir()
        (self.runs_root / "2026-11-24-006_表格分类").mkdir()
        self.assertEqual(next_run_id(self.runs_root, today=day), "2026-11-24-007")

    def test_invalid_task_is_rejected_before_creating_dirs(self) -> None:
        broken = TASK_YAML.replace("budget:\n", "budget_broken:\n")
        task_path = self._task_file(broken)
        with self.assertRaises(ContractError):
            orchestrator.create_run(task_path, self.runs_root)
        self.assertFalse(self.runs_root.exists())

    def test_invalid_task_id_is_rejected(self) -> None:
        task_path = self._task_file(TASK_YAML.replace("toy-state-machine", "Bad_ID"))
        with self.assertRaises(ContractError):
            orchestrator.create_run(task_path, self.runs_root)

    def test_is_run_id(self) -> None:
        self.assertTrue(is_run_id("2026-11-24-001"))
        self.assertFalse(is_run_id("2026-11-24-1"))
        self.assertFalse(is_run_id("run-001"))
