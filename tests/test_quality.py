# -*- coding: utf-8 -*-
"""证据质量分级：同行评审 > 预印本，DOI 本身不代表高质量。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scientist_core.capabilities.quality import assess_quality  # noqa: E402
from scientist_core.capabilities.search import Paper  # noqa: E402


def make_paper(**overrides) -> Paper:
    data = dict(
        title="A paper",
        authors=("A. Author",),
        year=2024,
        doi="10.1000/x",
        url="https://example.org",
        abstract="We report a result.",
        venue="Journal",
        source="openalex",
    )
    data.update(overrides)
    return Paper(**data)


class QualityTest(unittest.TestCase):
    def test_peer_reviewed_with_abstract_is_high(self) -> None:
        quality, reason = assess_quality(
            make_paper(peer_reviewed=True, venue_type="journal")
        )
        self.assertEqual(quality, "high")
        self.assertIn("peer-reviewed", reason)

    def test_preprint_is_low(self) -> None:
        quality, reason = assess_quality(
            make_paper(peer_reviewed=False, is_preprint=True, venue_type="repository")
        )
        self.assertEqual(quality, "low")
        self.assertIn("preprint", reason)

    def test_doi_and_abstract_but_unknown_review_is_medium(self) -> None:
        quality, reason = assess_quality(make_paper(peer_reviewed=None))
        self.assertEqual(quality, "medium")
        self.assertIn("unknown", reason)

    def test_retracted_is_low(self) -> None:
        quality, reason = assess_quality(
            make_paper(peer_reviewed=True, is_retracted=True)
        )
        self.assertEqual(quality, "low")
        self.assertIn("retracted", reason)

    def test_peer_reviewed_without_abstract_is_medium(self) -> None:
        quality, _ = assess_quality(make_paper(peer_reviewed=True, abstract=""))
        self.assertEqual(quality, "medium")

    def test_no_doi_or_review_status_is_low(self) -> None:
        quality, _ = assess_quality(make_paper(doi=None, peer_reviewed=None))
        self.assertEqual(quality, "low")


if __name__ == "__main__":
    unittest.main()
