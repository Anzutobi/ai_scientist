# -*- coding: utf-8 -*-
"""DIAG：统计、坏例/好例、因子、反馈与门禁。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scientist_core.capabilities import statistics as st  # noqa: E402
from scientist_core.contracts.loader import (  # noqa: E402
    load_task,
    sha1_file,
    validate_jsonl,
)
from scientist_core.stages.base import StageContext, derive_verdict  # noqa: E402
from scientist_core.stages.diag import DiagStage  # noqa: E402
from scientist_core.stages.registry import build_registry  # noqa: E402
from scientist_core.stages.stubs import StubStage  # noqa: E402

TASK_YAML = """\
task_id: diag-test
question: Does a tuned threshold improve macro-F1 over the majority baseline?
domain: machine-learning
deliverables:
  - plan
budget:
  max_llm_calls: 10
  max_wall_minutes: 30
  max_cost_usd: 0
"""


def _protocol(seeds):
    return {
        "protocol_version": "rev-1",
        "question": "Does a tuned threshold improve macro-F1 over the majority baseline?",
        "hypotheses": [
            {
                "id": "H1",
                "statement": "The tuned threshold has higher held-out macro-F1 than the baseline.",
                "prediction": "The mean paired macro-F1 difference is positive.",
                "falsification": "Reject if the mean paired difference is zero or negative.",
            }
        ],
        "variables": {
            "independent": ["threshold rule"],
            "dependent": ["macro_f1"],
            "controlled": ["split"],
        },
        "baseline": {"name": "majority", "why": "explicit comparator"},
        "data": {"source": "data/synthetic.csv", "split_policy": "fixed split"},
        "environment": {"python": "3.13"},
        "execution": {"cells": 1, "seeds": list(seeds)},
        "statistics": {"test": "paired t-test", "correction": "none", "alpha": 0.05},
        "budget": {"llm_calls": 10, "wall_minutes": 30, "cost_usd": 0},
    }


def _examples(offset):
    return [
        {"example_id": "e1", "y_true": 1, "y_pred": 0, "score": 0.02 + offset},
        {"example_id": "e2", "y_true": 1, "y_pred": 0, "score": -0.03 - offset},
        {"example_id": "e3", "y_true": 0, "y_pred": 1, "score": 0.04 + offset},
        {"example_id": "e4", "y_true": 1, "y_pred": 1, "score": 0.01 + offset},
        {"example_id": "e5", "y_true": 0, "y_pred": 0, "score": -0.02 - offset},
        {"example_id": "e6", "y_true": 1, "y_pred": 1, "score": 0.03 + offset},
    ]


def _write_fixture(root: Path, diffs, statuses=None):
    (root / "plan").mkdir(parents=True)
    (root / "experiment" / "raw").mkdir(parents=True)
    (root / "task.yaml").write_text(TASK_YAML, encoding="utf-8")

    seeds = list(range(len(diffs)))
    protocol = _protocol(seeds)
    protocol_path = root / "plan" / "protocol.json"
    protocol_path.write_text(
        json.dumps(protocol, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (root / "plan" / "plan.sha1").write_text(
        sha1_file(protocol_path) + "\n", encoding="utf-8"
    )

    rows = []
    for seed, diff in enumerate(diffs):
        status = (statuses or {}).get(seed, "ok")
        rows.append(
            {
                "cell_id": "c01",
                "seed": seed,
                "params": {"threshold": 0.5},
                "metrics": {"macro_f1": 0.40 + diff, "accuracy": 0.8 + diff / 2},
                "baseline_metrics": {"macro_f1": 0.40, "accuracy": 0.7},
                "examples": _examples(seed * 0.001),
                "status": status,
                "exit_code": 0,
            }
        )
    raw = root / "experiment" / "raw" / "c01.jsonl"
    raw.write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
        encoding="utf-8",
    )

    manifest = {
        "run_id": "2026-12-03-001",
        "protocol_sha1": sha1_file(protocol_path),
        "protocol_match": True,
        "harness": "direct",
        "model": {"id": "test"},
        "environment": {"python": "3.13"},
        "data": [{"name": "data/synthetic.csv", "sha256": "a" * 64}],
        "cells": [
            {
                "cell_id": "c01",
                "params": {"threshold": 0.5},
                "seed": 0,
                "status": "ok",
                "n_runs": len(rows),
            }
        ],
        "started_at": "2026-12-03T00:00:00Z",
        "finished_at": "2026-12-03T00:01:00Z",
    }
    (root / "experiment" / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def _run(root: Path, narrator=None):
    ctx = StageContext(run_dir=root, task=load_task(root / "task.yaml"), state={})
    result = DiagStage(narrator=narrator).run(ctx)
    return result, derive_verdict(result.checks)


def _write_legacy_fixture(root: Path):
    """模拟另一版 EXP：output 里放指标、无 status、无 examples、基线是另一个 cell。"""
    (root / "plan").mkdir(parents=True)
    (root / "experiment" / "raw").mkdir(parents=True)
    (root / "task.yaml").write_text(TASK_YAML, encoding="utf-8")

    protocol = _protocol([0, 1, 2])
    protocol["execution"]["cells"] = 2
    protocol_path = root / "plan" / "protocol.json"
    protocol_path.write_text(
        json.dumps(protocol, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (root / "plan" / "plan.sha1").write_text(
        sha1_file(protocol_path) + "\n", encoding="utf-8"
    )

    rows = []
    for cell, condition, values in (
        ("c01", "raw", [0.96, 0.96, 0.96]),
        ("c02", "zscore", [0.96, 0.955, 0.95]),
    ):
        for seed, accuracy in enumerate(values):
            rows.append(
                {
                    "attempt": 1,
                    "cell_id": cell,
                    "seed": seed,
                    "error": None,
                    "exit_code": 0,
                    "output": {
                        "mean_accuracy": accuracy,
                        "mean_macro_f1": accuracy - 0.002,
                        "fold_accuracy": [accuracy] * 5,
                        "n_splits": 5,
                        "std_accuracy_population": 0.01,
                    },
                    "params": {
                        "condition": condition,
                        "primary_metric": "accuracy",
                        "secondary_metric": "macro_f1",
                    },
                }
            )
    raw = root / "experiment" / "raw" / "all.jsonl"
    raw.write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
        encoding="utf-8",
    )

    manifest = {
        "run_id": "2026-12-03-002",
        "protocol_sha1": sha1_file(protocol_path),
        "protocol_match": True,
        "harness": "local-agent",
        "model": {"id": "test"},
        "environment": {"python": "3.13"},
        "data": [{"name": "sklearn.datasets.load_iris", "sha256": "a" * 64}],
        "cells": [
            {
                "cell_id": "c01",
                "params": {"condition": "raw", "primary_metric": "accuracy"},
                "seed": 0,
                "status": "ok",
                "n_runs": 3,
            },
            {
                "cell_id": "c02",
                "params": {"condition": "zscore", "primary_metric": "accuracy"},
                "seed": 0,
                "status": "ok",
                "n_runs": 3,
            },
        ],
        "started_at": "2026-12-03T00:00:00Z",
    }
    (root / "experiment" / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


class DiagStageTest(unittest.TestCase):
    def test_supported_result_writes_four_layers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_fixture(root, diffs=[0.10, 0.11, 0.09, 0.12, 0.10])

            result, verdict = _run(root)

            self.assertEqual(verdict, "PASS")
            analysis = root / "analysis"
            for name in (
                "report.md",
                "stats.json",
                "issues.jsonl",
                "cases.jsonl",
                "factors.jsonl",
                "confirmations.md",
            ):
                self.assertTrue((analysis / name).is_file(), name)

            self.assertEqual(validate_jsonl(analysis / "issues.jsonl", "issue"), 0)
            self.assertEqual(validate_jsonl(analysis / "cases.jsonl", "case"), 6)
            factors = validate_jsonl(analysis / "factors.jsonl", "factor")
            self.assertGreaterEqual(factors, 1)

            stats = json.loads((analysis / "stats.json").read_text(encoding="utf-8"))
            hypothesis = stats["hypotheses"][0]
            self.assertEqual(hypothesis["outcome"], "supported")
            self.assertIsNotNone(hypothesis["ci95"])
            self.assertLess(hypothesis["p_value"], 0.05)

            factor_rows = [
                json.loads(line)
                for line in (analysis / "factors.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            for factor in factor_rows:
                self.assertTrue(factor["supports"])
                self.assertTrue(factor["controls"])
                self.assertTrue(factor["falsification"])
                self.assertEqual(factor["status"], "exploratory")
                self.assertFalse(factor["human_confirmed"])
                self.assertIn(factor["feedback"]["status"], ("proposed", "no_action"))

    def test_negative_result_is_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_fixture(root, diffs=[-0.10, -0.11, -0.09, -0.12, -0.10])

            _, verdict = _run(root)

            self.assertEqual(verdict, "PASS")
            issues = [
                json.loads(line)
                for line in (root / "analysis" / "issues.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            scientific = [issue for issue in issues if issue["root_cause"] == "scientific"]
            self.assertEqual(len(scientific), 1)
            self.assertEqual(scientific[0]["scientific_outcome"], "negative")
            self.assertFalse(scientific[0]["retryable"])
            self.assertFalse(scientific[0]["needs_rerun"])

    def test_missing_raw_fails_completeness(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_fixture(root, diffs=[0.1])
            for path in (root / "experiment" / "raw").glob("*.jsonl"):
                path.unlink()

            result, verdict = _run(root)

            self.assertEqual(verdict, "FAIL")
            self.assertFalse(next(c for c in result.checks if c.id == "DIAG-COMPLETE").ok)

    def test_does_not_modify_frozen_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_fixture(root, diffs=[0.10, 0.11, 0.09, 0.12, 0.10])
            before = {
                path.relative_to(root).as_posix(): path.read_bytes()
                for path in list((root / "experiment").rglob("*")) + list((root / "plan").rglob("*"))
                if path.is_file()
            }

            _run(root)

            after = {
                path.relative_to(root).as_posix(): path.read_bytes()
                for path in list((root / "experiment").rglob("*")) + list((root / "plan").rglob("*"))
                if path.is_file()
            }
            self.assertEqual(before, after)

    def test_second_run_is_deterministic_except_timestamps(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_fixture(root, diffs=[0.10, 0.11, 0.09, 0.12, 0.10])
            _run(root)
            first = {
                name: _strip_timestamps((root / "analysis" / name).read_text(encoding="utf-8"))
                for name in ("stats.json", "issues.jsonl", "cases.jsonl", "factors.jsonl")
            }

            _run(root)
            second = {
                name: _strip_timestamps((root / "analysis" / name).read_text(encoding="utf-8"))
                for name in ("stats.json", "issues.jsonl", "cases.jsonl", "factors.jsonl")
            }
            self.assertEqual(first, second)

    def test_legacy_output_schema_and_between_cell_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_legacy_fixture(root)

            _, verdict = _run(root)

            self.assertEqual(verdict, "PASS")
            stats = json.loads((root / "analysis" / "stats.json").read_text(encoding="utf-8"))
            self.assertEqual(stats["primary_metric"], "accuracy")
            self.assertEqual(stats["comparison"]["mode"], "between_cell")
            self.assertEqual(stats["comparison"]["baseline_cell"], "c01")
            self.assertEqual(stats["descriptive"]["accuracy"]["n"], 6)
            self.assertEqual(stats["hypotheses"][0]["outcome"], "not_supported")
            self.assertEqual(stats["cases"]["bad"], 0)
            self.assertGreaterEqual(stats["cases"]["good"], 1)
            self.assertEqual(stats["factors"], [])
            validate_jsonl(root / "analysis" / "cases.jsonl", "case")
            validate_jsonl(root / "analysis" / "factors.jsonl", "factor")

    def test_healthy_run_without_bad_case_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_fixture(root, diffs=[0.10, 0.11, 0.09, 0.12, 0.10])

            # 所有样例都分类正确：没有坏例，不应因此 fail。
            raw = root / "experiment" / "raw" / "c01.jsonl"
            rows = [json.loads(line) for line in raw.read_text(encoding="utf-8").splitlines() if line.strip()]
            for row in rows:
                for example in row.get("examples") or []:
                    example["y_pred"] = example["y_true"]
            raw.write_text(
                "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
                encoding="utf-8",
            )

            result, verdict = _run(root)

            self.assertEqual(verdict, "PASS")
            stats = json.loads((root / "analysis" / "stats.json").read_text(encoding="utf-8"))
            self.assertEqual(stats["cases"]["bad"], 0)
            self.assertGreaterEqual(stats["cases"]["good"], 1)
            self.assertEqual(stats["factors"], [])
            checks = {check.id: check for check in result.checks}
            self.assertTrue(checks["DIAG-CASES"].ok)
            self.assertTrue(checks["DIAG-FACTORS"].ok)
            self.assertTrue(checks["DIAG-FEEDBACK"].ok)
            self.assertIn("no bad case", checks["DIAG-CASES"].detail)

    def test_narrator_updates_wording_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_fixture(root, diffs=[0.10, 0.11, 0.09, 0.12, 0.10])
            captured = {}

            def narrator(payload):
                captured["payload"] = payload
                factor = payload["factors"][0]
                return {
                    "factors": [
                        {
                            "factor_id": factor["factor_id"],
                            "statement": "LLM 改写后的因子陈述：阈值与类别不平衡共同造成假阴性。",
                            "mechanism": "LLM 改写后的机制说明：坏例中 3/3 为假阴性，少数类占比约 67%。",
                            "falsification": "LLM 改写后的可证伪路径：阈值扫描不应移动最优点。",
                            "feedback": {
                                "action": "LLM 改写后的反馈动作：预注册阈值规则。",
                                "verification": "LLM 改写后的验证方式：假阴性下降且 macro-F1 不降。",
                            },
                            # 以下字段必须被忽略
                            "status": "confirmatory",
                            "supports": ["case-999"],
                        }
                    ]
                }

            _run(root, narrator=narrator)

            factors = [
                json.loads(line)
                for line in (root / "analysis" / "factors.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            factor = factors[0]
            self.assertIn("LLM 改写", factor["statement"])
            self.assertIn("LLM 改写", factor["mechanism"])
            self.assertIn("LLM 改写", factor["feedback"]["action"])
            self.assertEqual(factor["status"], "exploratory")
            self.assertNotEqual(factor["supports"], ["case-999"])
            self.assertFalse(factor["human_confirmed"])
            self.assertEqual(captured["payload"]["primary_metric"], "macro_f1")

            stats = json.loads((root / "analysis" / "stats.json").read_text(encoding="utf-8"))
            self.assertTrue(stats["narrative"]["used"])

    def test_narrator_cannot_drop_numbers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_fixture(root, diffs=[0.10, 0.11, 0.09, 0.12, 0.10])

            def narrator(payload):
                factor = payload["factors"][0]
                return {
                    "factors": [
                        {
                            "factor_id": factor["factor_id"],
                            "mechanism": "改写后完全不含原来的数字。",
                        }
                    ]
                }

            _run(root, narrator=narrator)

            factors = [
                json.loads(line)
                for line in (root / "analysis" / "factors.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertIn("3/3", factors[0]["mechanism"])
            stats = json.loads((root / "analysis" / "stats.json").read_text(encoding="utf-8"))
            self.assertFalse(stats["narrative"]["used"])

    def test_narrator_failure_keeps_deterministic_text(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_fixture(root, diffs=[0.10, 0.11, 0.09, 0.12, 0.10])

            def narrator(_payload):
                raise RuntimeError("llm unavailable")

            _, verdict = _run(root, narrator=narrator)

            self.assertEqual(verdict, "PASS")
            stats = json.loads((root / "analysis" / "stats.json").read_text(encoding="utf-8"))
            self.assertFalse(stats["narrative"]["used"])
            self.assertIn("llm unavailable", stats["narrative"]["reason"])
            factors = [
                json.loads(line)
                for line in (root / "analysis" / "factors.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertTrue(factors[0]["statement"])
            self.assertTrue(factors[0]["mechanism"])

    def test_confirmations_are_not_overwritten(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_fixture(root, diffs=[0.10, 0.11, 0.09, 0.12, 0.10])
            _run(root)
            path = root / "analysis" / "confirmations.md"
            path.write_text("# Confirmations\n\n| fac-001 | adopted | me | 2026-12-03 | rev-2 |\n", encoding="utf-8")

            _run(root)

            self.assertIn("adopted", path.read_text(encoding="utf-8"))

    def test_registry_switch(self) -> None:
        with mock.patch.dict(os.environ, {"SCIENTIST_DIAG_BACKEND": "rules"}, clear=False):
            self.assertIsInstance(build_registry(live=True)["DIAG"], DiagStage)
        with mock.patch.dict(os.environ, {"SCIENTIST_DIAG_BACKEND": "stub"}, clear=False):
            self.assertIsInstance(build_registry(live=True)["DIAG"], StubStage)


class StatisticsTest(unittest.TestCase):
    def test_zero_variance_falls_back(self) -> None:
        result = st.paired_t_test([0.4, 0.4, 0.4])
        self.assertFalse(result["usable"])
        self.assertEqual(st.sign_test([0.4, 0.4, 0.4])["p_value"], 0.25)

    def test_paired_t_test_detects_clear_effect(self) -> None:
        result = st.paired_t_test([0.10, 0.11, 0.09, 0.12, 0.10])
        self.assertTrue(result["usable"])
        self.assertLess(result["p_value"], 0.01)
        self.assertGreater(result["ci95"][0], 0)

    def test_holm_and_bh_are_monotonic(self) -> None:
        holm, used = st.adjust_pvalues([0.01, 0.04, 0.03], "holm")
        self.assertEqual(used, "holm")
        self.assertEqual(len(holm), 3)
        self.assertTrue(all(0 <= value <= 1 for value in holm))
        self.assertAlmostEqual(holm[0], 0.03)

        bh, used = st.adjust_pvalues([0.01, 0.04, 0.03], "bh")
        self.assertEqual(used, "bh")
        self.assertTrue(all(0 <= value <= 1 for value in bh))
        self.assertAlmostEqual(bh[0], 0.03)

    def test_t_critical_is_reasonable(self) -> None:
        self.assertAlmostEqual(st.t_critical(10, 0.05), 2.228, places=2)


def _strip_timestamps(text: str) -> str:
    lines = []
    for line in text.splitlines():
        if '"generated_at"' in line or '"created_at"' in line:
            continue
        lines.append(line)
    return "\n".join(lines)


if __name__ == "__main__":
    unittest.main()
