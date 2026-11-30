# -*- coding: utf-8 -*-
"""PLAN 证据充分性：数量、关键词覆盖、可用质量。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scientist_core.capabilities.sufficiency import evaluate  # noqa: E402


def row(claim: str, quality: str = "high", title: str = "") -> dict:
    return {"claim": claim, "title": title or claim, "quality": quality}


class SufficiencyTest(unittest.TestCase):
    def test_sufficient_when_count_coverage_and_quality_met(self) -> None:
        rows = [
            row(
                "Our method uses GNN, outperforms the baseline MLP on the benchmark dataset, "
                "and improves accuracy",
                title="Graph neural networks for node classification",
            )
            for _ in range(6)
        ]
        report = evaluate(
            rows,
            {"keywords": ["graph neural networks", "node classification"]},
        )
        self.assertTrue(report.search_sufficient)
        self.assertTrue(report.decision_ready)
        self.assertTrue(report.sufficient)
        self.assertGreaterEqual(report.support_count, 1)
        self.assertEqual(report.missing_dimensions, [])

    def test_enough_literature_is_not_enough_evidence(self) -> None:
        rows = [
            row("Graph neural networks improve accuracy on node classification")
            for _ in range(6)
        ]
        report = evaluate(
            rows, {"keywords": ["graph neural networks", "node classification"]}
        )
        self.assertTrue(report.search_sufficient)
        self.assertFalse(report.decision_ready)
        self.assertIn("baseline", report.missing_dimensions)
        self.assertIn("data", report.missing_dimensions)

    def test_missing_keywords_are_reported(self) -> None:
        rows = [row("Graph neural networks improve accuracy") for _ in range(6)]
        report = evaluate(
            rows,
            {"keywords": ["graph neural networks", "training divergence", "NaN loss"]},
        )
        self.assertFalse(report.sufficient)
        self.assertIn("training divergence", report.missing_keywords)
        self.assertIn("NaN loss", report.missing_keywords)

    def test_low_quality_is_insufficient(self) -> None:
        rows = [row("A claim about tabular data", quality="low") for _ in range(6)]
        report = evaluate(rows, {"keywords": ["tabular data"]})
        self.assertFalse(report.search_sufficient)
        self.assertEqual(report.usable_count, 0)

    def test_too_few_evidence_is_insufficient(self) -> None:
        report = evaluate([row("Graph neural networks")], {"keywords": ["graph neural networks"]})
        self.assertFalse(report.sufficient)
        self.assertIn("evidence", " ".join(report.reasons))

    def test_empty_evidence(self) -> None:
        report = evaluate([], {"keywords": ["graph"]})
        self.assertFalse(report.sufficient)
        self.assertEqual(report.score, 0.0)


if __name__ == "__main__":
    unittest.main()
