# -*- coding: utf-8 -*-
"""PLAN 阶段：充分性评估、定向阅读请求、风险/默认值。"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scientist_core import orchestrator  # noqa: E402
from scientist_core.contracts.loader import load_task  # noqa: E402
from scientist_core.stages.base import StageContext  # noqa: E402
from scientist_core.stages.plan import PlanStage  # noqa: E402

TASK_YAML = """\
task_id: plan-demo
question: graph neural networks for node classification
domain: machine-learning
deliverables:
  - plan
budget:
  max_llm_calls: 10
  max_wall_minutes: 30
  max_cost_usd: 0.1
  max_papers: 10
  max_reading_rounds: 1
  max_deep_reads: 0
  max_deep_read_rounds: 0
"""


class PlanStageTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        task = self.root / "task.yaml"
        task.write_text(TASK_YAML, encoding="utf-8")
        self.run_dir = orchestrator.create_run(task, self.root / "runs")
        self.task = load_task(self.run_dir / "task.yaml")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write_literature(self, rows, keywords, candidates=None):
        lit = self.run_dir / "literature"
        lit.mkdir(exist_ok=True)
        (lit / "evidence.jsonl").write_text(
            "\n".join(json.dumps(row) for row in rows) + ("\n" if rows else ""),
            encoding="utf-8",
        )
        candidates = candidates if candidates is not None else len(rows)
        (lit / "candidates.jsonl").write_text(
            "\n".join(
                json.dumps(
                    {
                        "title": f"candidate {i}",
                        "doi": f"10.1000/{i}",
                        "url": f"https://arxiv.org/abs/2401.0000{i}",
                    }
                )
                for i in range(candidates)
            )
            + ("\n" if candidates else ""),
            encoding="utf-8",
        )
        (lit / "query_plan.json").write_text(
            json.dumps({"query_en": "graph neural networks", "keywords": keywords}),
            encoding="utf-8",
        )

    def _ctx(self, round_no: int = 0, deep_round: int = 0, budget=None) -> StageContext:
        state = orchestrator.load_state(self.run_dir)
        state["supplement_round"] = round_no
        state["deep_read_round"] = deep_round
        task = self.task
        if budget:
            task = dict(self.task)
            task["budget"] = {**self.task["budget"], **budget}
        return StageContext(run_dir=self.run_dir, task=task, state=state)

    def _evidence(self, count: int, quality: str = "high", full: bool = True):
        if full:
            claim = (
                "Our method uses GNN, outperforms the baseline MLP on the benchmark dataset, "
                "and improves accuracy."
            )
        else:
            claim = "Our method improves accuracy on graph neural networks."
        return [
            {
                "evidence_id": f"ev-{i + 1:03d}",
                "title": "Graph neural networks for node classification",
                "claim": claim,
                "quality": quality,
            }
            for i in range(count)
        ]

    def test_sufficient_writes_placeholder_without_request(self) -> None:
        self._write_literature(
            self._evidence(6), ["graph neural networks", "node classification"]
        )
        result = PlanStage().run(self._ctx())
        checks = {check.id: check for check in result.checks}

        self.assertTrue(checks["PLAN-SUFFICIENCY"].ok)
        self.assertFalse((self.run_dir / "plan" / "reading_request.json").exists())
        self.assertTrue((self.run_dir / "plan" / "plan.md").is_file())
        action = json.loads((self.run_dir / "plan" / "action.json").read_text(encoding="utf-8"))
        self.assertEqual(action["action"], "noop")

    def test_insufficient_requests_targeted_reading(self) -> None:
        self._write_literature(
            self._evidence(2), ["graph neural networks", "training divergence", "NaN loss"]
        )
        result = PlanStage().run(self._ctx(round_no=0))
        checks = {check.id: check for check in result.checks}
        request_path = self.run_dir / "plan" / "reading_request.json"

        self.assertTrue(checks["PLAN-REQUEST"].ok)
        self.assertTrue(request_path.is_file())
        request = json.loads(request_path.read_text(encoding="utf-8"))
        self.assertEqual(request["round"], 1)
        self.assertGreaterEqual(request["max_new_papers"], 1)
        self.assertTrue(request["openalex_queries"])

    def test_exhausted_rounds_writes_risks_and_defaults(self) -> None:
        self._write_literature(
            self._evidence(2), ["graph neural networks", "training divergence"]
        )
        result = PlanStage().run(self._ctx(round_no=1))
        checks = {check.id: check for check in result.checks}

        self.assertFalse((self.run_dir / "plan" / "reading_request.json").exists())
        self.assertTrue((self.run_dir / "plan" / "risks.md").is_file())
        decision = json.loads(
            (self.run_dir / "plan" / "decision.json").read_text(encoding="utf-8")
        )
        self.assertEqual(decision["mode"], "engineering_defaults")
        self.assertFalse(checks["PLAN-SUFFICIENCY"].ok)

    def test_no_evidence_after_rounds_is_fail(self) -> None:
        self._write_literature([], ["graph neural networks"])
        result = PlanStage().run(self._ctx(round_no=1))
        checks = {check.id: check for check in result.checks}
        self.assertIn("PLAN-NO-EVIDENCE", checks)
        self.assertFalse(checks["PLAN-NO-EVIDENCE"].ok)

    def test_no_remaining_slots_skips_request(self) -> None:
        self._write_literature(
            self._evidence(2),
            ["graph neural networks", "training divergence"],
            candidates=10,
        )
        result = PlanStage().run(self._ctx(round_no=0))
        checks = {check.id: check for check in result.checks}
        self.assertNotIn("PLAN-REQUEST", checks)
        self.assertTrue((self.run_dir / "plan" / "risks.md").is_file())

    def test_orchestrator_diverts_to_lit_once(self) -> None:
        request = self.run_dir / "plan" / "reading_request.json"
        request.parent.mkdir(exist_ok=True)
        request.write_text("{}", encoding="utf-8")

        state = orchestrator.load_state(self.run_dir)
        self.assertTrue(orchestrator._try_supplement(self.run_dir, state, self.task, None))
        self.assertEqual(state["stage"], "LIT")
        self.assertEqual(state["supplement_round"], 1)
        self.assertEqual(state["history"][-1]["event"], "SUPPLEMENT")

        self.assertFalse(orchestrator._try_supplement(self.run_dir, state, self.task, None))

    def test_sufficient_requests_deep_read_for_methods(self) -> None:
        self._write_literature(
            self._evidence(6, full=False),
            ["graph neural networks", "node classification"],
        )
        ctx = self._ctx(budget={"max_deep_reads": 2, "max_deep_read_rounds": 1})
        result = PlanStage().run(ctx)
        checks = {check.id: check for check in result.checks}
        request_path = self.run_dir / "plan" / "reading_request.json"

        self.assertTrue(checks["PLAN-SUFFICIENCY"].ok)
        self.assertFalse(checks["PLAN-DECISION-READY"].ok)
        request = json.loads(request_path.read_text(encoding="utf-8"))
        self.assertEqual(request["mode"], "deep_read")
        self.assertEqual(len(request["targets"]), 2)
        self.assertEqual(request["max_papers"], 2)

    def test_final_plan_includes_deep_reads(self) -> None:
        self._write_literature(
            self._evidence(6, full=False),
            ["graph neural networks", "node classification"],
        )
        lit = self.run_dir / "literature"
        (lit / "deep_read_index.json").write_text(
            json.dumps(
                {
                    "items": [
                        {
                            "paper_key": "doi:10.1000/0",
                            "title": "Graph neural networks",
                            "status": "ok",
                            "methods": ["message passing"],
                            "baselines": ["MLP"],
                            "datasets": ["toy dataset"],
                            "metrics": ["accuracy"],
                            "experimental_design": ["ablation on depth"],
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        ctx = self._ctx(
            deep_round=1,
            budget={"max_deep_reads": 2, "max_deep_read_rounds": 1},
        )
        result = PlanStage().run(ctx)
        checks = {check.id: check for check in result.checks}

        self.assertTrue(checks["PLAN-DECISION-READY"].ok)
        self.assertTrue(checks["PLAN-DEEP-READ"].ok)
        self.assertFalse((self.run_dir / "plan" / "reading_request.json").exists())
        plan_text = (self.run_dir / "plan" / "plan.md").read_text(encoding="utf-8")
        self.assertIn("Deep reads", plan_text)
        self.assertIn("message passing", plan_text)

    def test_orchestrator_uses_deep_read_counter(self) -> None:
        request = self.run_dir / "plan" / "reading_request.json"
        request.parent.mkdir(exist_ok=True)
        request.write_text(json.dumps({"mode": "deep_read"}), encoding="utf-8")

        state = orchestrator.load_state(self.run_dir)
        task = dict(self.task)
        task["budget"] = {**self.task["budget"], "max_deep_read_rounds": 1}
        self.assertTrue(orchestrator._try_supplement(self.run_dir, state, task, None))
        self.assertEqual(state["deep_read_round"], 1)
        self.assertEqual(state["history"][-1]["event"], "DEEP_READ")
        self.assertFalse(orchestrator._try_supplement(self.run_dir, state, task, None))

    def test_partial_deep_read_is_not_counted_as_success(self) -> None:
        self._write_literature(
            self._evidence(6, full=False),
            ["graph neural networks", "node classification"],
        )
        (self.run_dir / "literature" / "deep_read_index.json").write_text(
            json.dumps(
                {
                    "items": [
                        {
                            "paper_key": "doi:10.1000/0",
                            "title": "Graph neural networks",
                            "status": "partial",
                            "methods": ["message passing"],
                            "experimental_design": [],
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        ctx = self._ctx(
            deep_round=1,
            budget={"max_deep_reads": 2, "max_deep_read_rounds": 1},
        )
        result = PlanStage().run(ctx)
        checks = {check.id: check for check in result.checks}

        self.assertFalse(checks["PLAN-DEEP-READ"].ok)
        self.assertFalse(checks["PLAN-DECISION-READY"].ok)
        self.assertTrue((self.run_dir / "plan" / "risks.md").is_file())


if __name__ == "__main__":
    unittest.main()
