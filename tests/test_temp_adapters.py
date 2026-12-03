# -*- coding: utf-8 -*-
"""临时 PLAN / EXP 适配器：开关、LLM 协议回退、opencode 产物校验。

不联网、不启动真实 opencode：LLM 与 runner 都是假的。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scientist_core.contracts.loader import (  # noqa: E402
    sha1_file,
    write_json_atomic,
    write_jsonl_atomic,
)
from scientist_core.stages.base import StageContext, derive_verdict  # noqa: E402
from scientist_core.stages.plan import PlanStage  # noqa: E402
from scientist_core.stages.registry import build_registry  # noqa: E402
from scientist_core.stages.stubs import StubStage  # noqa: E402
from scientist_core.stages.temp_llm_plan import LLMPlanStage  # noqa: E402
from scientist_core.stages.temp_opencode_exp import (  # noqa: E402
    MESSAGE,
    OpencodeExpStage,
    _run_command,
)

TASK = {
    "task_id": "temp-adapters",
    "question": "graph neural networks for node classification",
    "domain": "machine-learning",
    "deliverables": ["plan"],
    "budget": {
        "max_llm_calls": 10,
        "max_wall_minutes": 10,
        "max_cost_usd": 0.1,
        "max_papers": 8,
        "max_reading_rounds": 1,
        "max_deep_reads": 0,
        "max_deep_read_rounds": 0,
    },
}


def evidence_row(index: int) -> dict:
    return {
        "evidence_id": f"ev-{index:03d}",
        "title": "Graph neural networks for node classification",
        "claim": (
            "The proposed graph neural network method outperforms the baseline "
            "on the benchmark dataset in node classification accuracy."
        ),
        "quality": "high",
        "stance": "supports",
    }


def protocol(refs=("ev-001",)) -> dict:
    return {
        "protocol_version": "rev-1",
        "question": "Do graph neural networks improve node classification?",
        "hypotheses": [
            {
                "id": "H1",
                "statement": "GNN improves node classification accuracy",
                "prediction": "accuracy is higher than the baseline",
                "falsification": "accuracy is not higher than the baseline on the benchmark",
                "evidence_refs": list(refs),
            }
        ],
        "variables": {
            "independent": ["model"],
            "dependent": ["accuracy"],
            "controlled": ["data split"],
        },
        "baseline": {
            "name": "MLP",
            "why": "standard baseline for node features",
            "evidence_refs": list(refs),
        },
        "data": {"source": "benchmark", "split_policy": "fixed train/val/test"},
        "environment": {"python": "3.12", "packages": ["torch"]},
        "execution": {"cells": 1, "seeds": [0, 1, 2], "stop_rule": "stop after 3 seeds"},
        "statistics": {"test": "paired t-test", "correction": "none", "alpha": 0.05},
        "budget": {"llm_calls": 1, "wall_minutes": 10, "cost_usd": 0},
    }


class LLMPlanStageTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.run_dir = Path(self._tmp.name)
        self.stage = LLMPlanStage(skill_context_text="")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _ctx(self) -> StageContext:
        return StageContext(run_dir=self.run_dir, task=TASK, state={})

    def _write_evidence(self, count: int) -> None:
        write_jsonl_atomic(
            self.run_dir / "literature" / "evidence.jsonl",
            [evidence_row(index) for index in range(1, count + 1)],
        )

    def _check(self, result, check_id: str):
        return next(check for check in result.checks if check.id == check_id)

    def test_writes_valid_protocol_and_sha(self) -> None:
        self._write_evidence(5)
        captured = {}

        def chat(messages):
            captured["system"] = messages[0]["content"]
            return {"protocol": protocol(), "plan_md": "# LLM plan"}

        result = self.stage.__class__(chat=chat, skill_context_text="").run(self._ctx())

        self.assertEqual(derive_verdict(result.checks), "PASS")
        self.assertIn("PLAN stage", captured["system"])

        protocol_path = self.run_dir / "plan" / "protocol.json"
        digest = sha1_file(protocol_path)
        self.assertEqual(
            (self.run_dir / "plan" / "plan.sha1").read_text(encoding="utf-8").strip(),
            digest,
        )
        self.assertEqual(
            (self.run_dir / "plan" / "plan.md").read_text(encoding="utf-8"),
            "# LLM plan\n",
        )
        decision = json.loads(
            (self.run_dir / "plan" / "decision.json").read_text(encoding="utf-8")
        )
        self.assertEqual(decision["mode"], "llm_protocol")
        self.assertEqual(decision["protocol_sha1"], digest)

    def test_invalid_protocol_keeps_placeholder(self) -> None:
        self._write_evidence(5)

        def chat(messages):
            return {"protocol": {"protocol_version": "rev-1"}}

        result = self.stage.__class__(chat=chat, skill_context_text="").run(self._ctx())

        self.assertEqual(derive_verdict(result.checks), "WARN")
        self.assertFalse(self._check(result, "PLAN-LLM").ok)
        self.assertFalse((self.run_dir / "plan" / "protocol.json").exists())
        self.assertTrue((self.run_dir / "plan" / "plan.md").is_file())

    def test_unknown_evidence_ref_is_rejected(self) -> None:
        self._write_evidence(5)

        def chat(messages):
            return {"protocol": protocol(refs=("ev-999",))}

        result = self.stage.__class__(chat=chat, skill_context_text="").run(self._ctx())

        self.assertEqual(derive_verdict(result.checks), "WARN")
        self.assertIn("unknown evidence_refs", self._check(result, "PLAN-LLM").detail)
        self.assertFalse((self.run_dir / "plan" / "protocol.json").exists())

    def test_does_not_call_llm_before_decision_ready(self) -> None:
        def chat(messages):
            raise AssertionError("LLM must not be called before decision_ready")

        result = self.stage.__class__(chat=chat, skill_context_text="").run(self._ctx())

        self.assertTrue((self.run_dir / "plan" / "reading_request.json").is_file())
        self.assertFalse(any(check.id == "PLAN-LLM" for check in result.checks))

    def test_missing_llm_is_only_a_warning(self) -> None:
        self._write_evidence(5)

        with mock.patch(
            "scientist_core.stages.temp_llm_plan.llm.is_configured",
            return_value=False,
        ):
            result = self.stage.__class__(
                chat=None, skill_context_text=""
            ).run(self._ctx())

        self.assertEqual(derive_verdict(result.checks), "WARN")
        self.assertFalse(self._check(result, "PLAN-LLM").ok)
        self.assertFalse((self.run_dir / "plan" / "protocol.json").exists())


class OpencodeExpStageTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.run_dir = Path(self._tmp.name)
        (self.run_dir / "task.yaml").write_text("task_id: temp\n", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _ctx(self) -> StageContext:
        return StageContext(run_dir=self.run_dir, task=TASK, state={})

    def _write_protocol(self) -> str:
        path = self.run_dir / "plan" / "protocol.json"
        write_json_atomic(path, protocol())
        digest = sha1_file(path)
        (self.run_dir / "plan" / "plan.sha1").write_text(digest + "\n", encoding="utf-8")
        return digest

    def _manifest(self, digest: str) -> dict:
        return {
            "run_id": "2026-01-01-001",
            "protocol_sha1": digest,
            "protocol_match": True,
            "harness": "opencode-subagent",
            "model": {"id": "test"},
            "environment": {"python": "3.12"},
            "data": [{"name": "benchmark", "sha256": "a" * 64}],
            "cells": [
                {"cell_id": "c01", "params": {}, "seed": 0, "status": "ok", "n_runs": 1}
            ],
            "started_at": "2026-01-01T00:00:00Z",
        }

    def _write_outputs(self, cwd: Path, digest: str, raw: bool = True) -> None:
        write_json_atomic(cwd / "experiment" / "manifest.json", self._manifest(digest))
        (cwd / "experiment" / "env.lock").write_text("python=3.12\n", encoding="utf-8")
        if raw:
            (cwd / "experiment" / "raw").mkdir(parents=True, exist_ok=True)
            (cwd / "experiment" / "raw" / "c01.jsonl").write_text(
                json.dumps({"cell_id": "c01", "seed": 0, "output": "ok"}) + "\n",
                encoding="utf-8",
            )

    def _stage(self, runner, auto: bool = False) -> OpencodeExpStage:
        return OpencodeExpStage(
            runner=runner, binary="opencode", agent="general", timeout=5, auto=auto
        )

    def _check(self, result, check_id: str):
        return next(check for check in result.checks if check.id == check_id)

    def test_runner_outputs_pass_and_auto_is_off(self) -> None:
        digest = self._write_protocol()
        calls = []

        def runner(cmd, cwd, timeout):
            calls.append(cmd)
            self._write_outputs(cwd, digest)
            return 0, "{}", ""

        result = self._stage(runner).run(self._ctx())

        self.assertEqual(derive_verdict(result.checks), "PASS")
        self.assertNotIn("--auto", calls[0])
        self.assertEqual(calls[0][:2], ["opencode", "run"])
        trace = json.loads(
            (self.run_dir / "experiment" / "agent_trace.json").read_text(encoding="utf-8")
        )
        self.assertEqual(trace["command"], calls[0])
        self.assertTrue(self._check(result, "EXP-FROZEN").ok)

    def test_model_and_prompt_can_be_injected(self) -> None:
        digest = self._write_protocol()
        calls = []

        captured_prompt = {}

        def runner(cmd, cwd, timeout):
            calls.append(cmd)
            prompt_path = cmd[cmd.index("--file") + 1]
            captured_prompt["text"] = Path(prompt_path).read_text(encoding="utf-8")
            self._write_outputs(cwd, digest)
            return 0, "", ""

        stage = OpencodeExpStage(
            runner=runner,
            binary="opencode",
            agent="scientist-exp",
            model="ling/ling-3.0-tiny",
            timeout=5,
            auto=True,
            prompt="CUSTOM EXP PROMPT",
        )
        result = stage.run(self._ctx())

        self.assertEqual(derive_verdict(result.checks), "PASS")
        self.assertIn("--model", calls[0])
        self.assertIn("--standalone", calls[0])
        self.assertEqual(calls[0][calls[0].index("--model") + 1], "ling/ling-3.0-tiny")
        self.assertIn("--file", calls[0])
        self.assertEqual(captured_prompt["text"], "CUSTOM EXP PROMPT")
        self.assertEqual(calls[0][-1], MESSAGE)
        self.assertFalse(Path(calls[0][calls[0].index("--file") + 1]).exists())
        self.assertIn("--auto", calls[0])

    def test_missing_or_mismatched_protocol_does_not_run(self) -> None:
        calls = []

        def runner(cmd, cwd, timeout):
            calls.append(cmd)
            return 0, "", ""

        result = self._stage(runner).run(self._ctx())
        self.assertEqual(derive_verdict(result.checks), "FAIL")
        self.assertFalse(self._check(result, "EXP-PROTOCOL").ok)

        self._write_protocol()
        (self.run_dir / "plan" / "plan.sha1").write_text("0" * 40 + "\n", encoding="utf-8")
        result = self._stage(runner).run(self._ctx())
        self.assertEqual(derive_verdict(result.checks), "FAIL")
        self.assertIn("mismatch", self._check(result, "EXP-PROTOCOL").detail)
        self.assertEqual(calls, [])

    def test_missing_raw_or_manifest_mismatch_fails(self) -> None:
        digest = self._write_protocol()

        def no_raw(cmd, cwd, timeout):
            self._write_outputs(cwd, digest, raw=False)
            return 0, "", ""

        result = self._stage(no_raw).run(self._ctx())
        self.assertEqual(derive_verdict(result.checks), "FAIL")
        self.assertFalse(self._check(result, "EXP-RAW").ok)

        def wrong_sha(cmd, cwd, timeout):
            self._write_outputs(cwd, "b" * 40)
            return 0, "", ""

        result = self._stage(wrong_sha).run(self._ctx())
        self.assertEqual(derive_verdict(result.checks), "FAIL")
        self.assertFalse(self._check(result, "EXP-PROTOCOL-MATCH").ok)

    def test_runner_failure_and_frozen_change_fail(self) -> None:
        digest = self._write_protocol()

        def failing(cmd, cwd, timeout):
            self._write_outputs(cwd, digest)
            return 1, "", "boom"

        result = self._stage(failing).run(self._ctx())
        self.assertEqual(derive_verdict(result.checks), "FAIL")
        self.assertFalse(self._check(result, "EXP-AGENT-EXIT").ok)

        def tampering(cmd, cwd, timeout):
            self._write_outputs(cwd, digest)
            (cwd / "task.yaml").write_text("task_id: changed\n", encoding="utf-8")
            return 0, "", ""

        result = self._stage(tampering).run(self._ctx())
        self.assertEqual(derive_verdict(result.checks), "FAIL")
        self.assertFalse(self._check(result, "EXP-FROZEN").ok)
        self.assertIn("task.yaml", self._check(result, "EXP-FROZEN").detail)


class ProcessTimeoutTest(unittest.TestCase):
    def test_timeout_kills_process_tree(self) -> None:
        started = time.perf_counter()
        code, _stdout, stderr = _run_command(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            ROOT,
            1.0,
        )
        elapsed = time.perf_counter() - started
        self.assertEqual(code, 124)
        self.assertIn("timeout", stderr)
        self.assertLess(elapsed, 8.0)


class RegistrySwitchTest(unittest.TestCase):
    def test_live_backends_switch(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "SCIENTIST_PLAN_BACKEND": "llm",
                "SCIENTIST_EXP_BACKEND": "opencode",
            },
            clear=False,
        ):
            registry = build_registry(live=True)
        self.assertIsInstance(registry["PLAN"], LLMPlanStage)
        self.assertIsInstance(registry["EXP"], OpencodeExpStage)

    def test_defaults_and_offline_ignore_env(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "SCIENTIST_PLAN_BACKEND": "rules",
                "SCIENTIST_EXP_BACKEND": "stub",
            },
            clear=False,
        ):
            registry = build_registry(live=True)
            self.assertIsInstance(registry["PLAN"], PlanStage)
            self.assertIsInstance(registry["EXP"], StubStage)

            offline = build_registry(live=False)
            self.assertIsInstance(offline["PLAN"], StubStage)
            self.assertIsInstance(offline["EXP"], StubStage)


if __name__ == "__main__":
    unittest.main()
