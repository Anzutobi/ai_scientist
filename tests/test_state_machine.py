# -*- coding: utf-8 -*-
"""状态机：happy path、失败重试、人工确认、gate 与 history。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scientist_core import orchestrator  # noqa: E402
from scientist_core.contracts.loader import read_json  # noqa: E402
from scientist_core.stages.base import Check, GateResult, derive_verdict  # noqa: E402
from scientist_core.stages.registry import build_registry  # noqa: E402
from scientist_core.stages.stubs import StubStage  # noqa: E402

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


class FailingStage(StubStage):
    def run(self, ctx):
        return GateResult(
            checks=[Check(id="EXP-STUB", ok=False, detail="forced failure")],
            issue_ids=["iss-001"],
        )


class WarningStage(StubStage):
    def run(self, ctx):
        return GateResult(checks=[Check(id="EXP-WARN", ok=False, severity="warn")])


class WaitingStage(StubStage):
    def run(self, ctx):
        return GateResult(
            checks=[Check(id="RESEARCH-DECISION", ok=False, detail="等待人工复核")],
            wait_for_human=True,
        )


class StateMachineTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        task = self.root / "task.yaml"
        task.write_text(TASK_YAML, encoding="utf-8")
        self.run_dir = orchestrator.create_run(task, self.root / "runs")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_happy_path_reaches_done(self) -> None:
        state = orchestrator.run(self.run_dir)
        self.assertEqual(state["status"], "DONE")
        self.assertEqual(state["stage"], "DONE")

        gates = sorted((self.run_dir / "gates").glob("*.json"))
        self.assertEqual(len(gates), len(orchestrator.STAGES))
        self.assertEqual([g.name for g in gates], list(orchestrator.GATE_FILES.values()))

        summary = orchestrator.inspect(self.run_dir)
        self.assertEqual(len(summary["gates"]), 7)
        self.assertTrue(all(g["verdict"] == "PASS" for g in summary["gates"]))

    def test_gate_is_written_for_each_stage(self) -> None:
        orchestrator.run(self.run_dir)
        exp_gate = read_json(self.run_dir / "gates" / "03_exp.json")
        self.assertEqual(exp_gate["stage"], "EXP")
        self.assertIn("frozen", exp_gate)  # EXP 必须带协议哈希字段
        self.assertIsNone(exp_gate["frozen"]["protocol_sha1"])

    def test_two_failures_wait_for_human(self) -> None:
        registry = build_registry()
        registry["EXP"] = FailingStage("EXP")
        events = []

        state = orchestrator.run(self.run_dir, registry=registry, on_event=events.append)
        self.assertEqual(state["status"], "WAITING_HUMAN")
        self.assertEqual(state["stage"], "EXP")
        self.assertEqual(state["attempts"]["EXP"], 2)

        gate = read_json(self.run_dir / "gates" / "03_exp.json")
        self.assertEqual(gate["verdict"], "FAIL")

        failures = [h for h in state["history"] if h["event"] == "FAIL"]
        self.assertEqual(len(failures), 2)
        for entry in failures:
            self.assertEqual(entry["issue_ids"], ["iss-001"])
            self.assertNotIn("root_cause", entry)  # history 不复制分类字段
        fails = [event for event in events if event["verdict"] == "FAIL"]
        self.assertEqual([event["attempt"] for event in fails], [1, 2])
        self.assertEqual(fails[-1]["status"], "WAITING_HUMAN")

    def test_resume_resets_attempt_and_finishes(self) -> None:
        registry = build_registry()
        registry["EXP"] = FailingStage("EXP")
        state = orchestrator.run(self.run_dir, registry=registry)
        history_before = list(state["history"])

        resumed = orchestrator.resume(self.run_dir)
        self.assertEqual(resumed["status"], "RUNNING")
        self.assertEqual(resumed["attempts"]["EXP"], 0)
        self.assertEqual(resumed["history"][: len(history_before)], history_before)
        self.assertEqual(resumed["history"][-1]["event"], "HUMAN")

        final = orchestrator.run(self.run_dir)
        self.assertEqual(final["status"], "DONE")

    def test_wait_for_human_is_not_counted_as_failure(self) -> None:
        """人工复核暂停应记录为 WAITING_HUMAN，不计尝试也不写 FAIL 历史。"""
        import io
        from contextlib import redirect_stdout

        from scientist_core import cli

        registry = build_registry()
        registry["EXP"] = WaitingStage("EXP")
        events = []
        state = orchestrator.run(self.run_dir, registry=registry, on_event=events.append)
        self.assertEqual((state["stage"], state["status"]), ("EXP", "WAITING_HUMAN"))
        self.assertEqual(state["attempts"].get("EXP", 0), 0)
        gate = read_json(self.run_dir / "gates" / "03_exp.json")
        self.assertEqual(gate["verdict"], "WAITING_HUMAN")
        self.assertFalse([entry for entry in state["history"] if entry["event"] == "FAIL"])
        stage_events = [event for event in events if event.get("stage") == "EXP"]
        self.assertEqual(stage_events[-1]["verdict"], "WAITING_HUMAN")
        self.assertEqual(stage_events[-1]["status"], "WAITING_HUMAN")

        buf = io.StringIO()
        with redirect_stdout(buf):
            cli._print_progress({"type": "stage", "stage": "EXP",
                                 "verdict": "WAITING_HUMAN", "status": "WAITING_HUMAN"})
        output = buf.getvalue()
        self.assertIn("WAITING_HUMAN", output)
        self.assertNotIn("FAIL", output)
        self.assertNotIn("attempt", output)

    def test_warn_does_not_block_progress(self) -> None:
        registry = build_registry()
        registry["EXP"] = WarningStage("EXP")
        state = orchestrator.run(self.run_dir, registry=registry)
        self.assertEqual(state["status"], "DONE")
        gate = read_json(self.run_dir / "gates" / "03_exp.json")
        self.assertEqual(gate["verdict"], "WARN")

    def test_verdict_derivation(self) -> None:
        self.assertEqual(derive_verdict([]), "PASS")
        self.assertEqual(derive_verdict([Check("a", ok=False, severity="warn")]), "WARN")
        self.assertEqual(
            derive_verdict([Check("a", ok=False, severity="warn"), Check("b", ok=False)]),
            "FAIL",
        )

    def test_done_run_is_idempotent(self) -> None:
        first = orchestrator.run(self.run_dir)
        gates_before = sorted(p.name for p in (self.run_dir / "gates").glob("*.json"))
        second = orchestrator.run(self.run_dir)
        self.assertEqual(first["stage"], second["stage"])
        self.assertEqual(
            gates_before, sorted(p.name for p in (self.run_dir / "gates").glob("*.json"))
        )

    def test_events_follow_stage_order(self) -> None:
        events = []
        orchestrator.run(self.run_dir, on_event=events.append)
        self.assertEqual([e["stage"] for e in events], list(orchestrator.STAGES))
        self.assertTrue(all(e["type"] == "stage" and e["verdict"] == "PASS" for e in events))

    def test_cli_verbose_prints_progress(self) -> None:
        import io
        from contextlib import redirect_stdout

        from scientist_core import cli

        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli.main(["run", "--offline", "--verbose", "--run", str(self.run_dir)])

        output = buf.getvalue()
        self.assertEqual(code, 0)
        self.assertIn("[1/7] LIT", output)
        self.assertIn("[7/7] MEM", output)
        self.assertIn("stage=DONE status=DONE", output)


if __name__ == "__main__":
    unittest.main()
