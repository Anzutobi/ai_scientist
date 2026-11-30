# -*- coding: utf-8 -*-
"""候选文献二次排序：标题优先、摘要补充、短语加分。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scientist_core.capabilities.ranking import rank_papers  # noqa: E402
from scientist_core.capabilities.search import Paper  # noqa: E402


def make_paper(title: str, abstract: str, year: int = 2020) -> Paper:
    return Paper(
        title=title,
        authors=("A. Author",),
        year=year,
        doi="10.1000/x",
        url="https://example.org",
        abstract=abstract,
        venue="Journal",
        source="openalex",
    )


class RankingTest(unittest.TestCase):
    def test_relevant_title_ranks_first(self) -> None:
        relevant = make_paper(
            "Learning rate and training divergence in MLP",
            "We study NaN loss and training instability.",
        )
        irrelevant = make_paper(
            "Tabular data synthesis with GANs",
            "We generate synthetic tables.",
        )
        ranked = rank_papers(
            [irrelevant, relevant],
            ["learning rate", "training divergence", "NaN loss"],
        )
        self.assertEqual(ranked[0][1].title, relevant.title)
        self.assertGreater(ranked[0][0], ranked[1][0])

    def test_abstract_only_still_gets_score(self) -> None:
        paper = make_paper(
            "A generic title",
            "This paper studies learning rate and training divergence.",
        )
        ranked = rank_papers([paper], ["learning rate", "training divergence"])
        self.assertGreater(ranked[0][0], 0)

    def test_no_terms_falls_back_to_year_order(self) -> None:
        older = make_paper("Older", "", year=2019)
        newer = make_paper("Newer", "", year=2024)
        ranked = rank_papers([older, newer], [])
        self.assertEqual([p.year for _, p in ranked], [2024, 2019])


if __name__ == "__main__":
    unittest.main()
