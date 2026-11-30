# -*- coding: utf-8 -*-
"""LLM claim 抽取：摘要生成 claim、数字校验、失败回退。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scientist_core.capabilities.claim_extraction import (  # noqa: E402
    extract_claims,
    fallback_extraction,
)
from scientist_core.capabilities.search import Paper, paper_key  # noqa: E402


def make_paper(abstract: str, title: str = "A paper title") -> Paper:
    return Paper(
        title=title,
        authors=("A. Author",),
        year=2024,
        doi=f"10.1000/{title.lower().replace(' ', '-')}",
        url="https://example.org",
        abstract=abstract,
        venue="Journal",
        source="openalex",
    )


class ClaimExtractionTest(unittest.TestCase):
    def test_llm_claim_keeps_full_abstract_as_quote(self) -> None:
        abstract = "We show that learning rate 0.01 causes NaN loss in 20% of runs. More text."
        paper = make_paper(abstract)
        claims = extract_claims(
            [paper],
            use_llm=True,
            chat=lambda messages: {
                "claims": [
                    {
                        "id": "p1",
                        "claim": "Learning rate 0.01 caused NaN loss in 20% of runs.",
                    }
                ]
            },
        )
        result = claims[paper_key(paper)]
        self.assertEqual(result.provider, "llm")
        self.assertEqual(result.locator, "abstract")
        self.assertEqual(result.quote, abstract)
        self.assertIn("0.01", result.claim)

    def test_numbers_not_in_abstract_are_rejected(self) -> None:
        abstract = "We show that learning rate 0.01 causes NaN loss in 20% of runs."
        paper = make_paper(abstract)
        claims = extract_claims(
            [paper],
            use_llm=True,
            chat=lambda messages: {
                "claims": [{"id": "p1", "claim": "Learning rate 0.01 caused NaN loss in 30% of runs."}]
            },
        )
        result = claims[paper_key(paper)]
        self.assertEqual(result.provider, "abstract_sentence")
        self.assertNotIn("30%", result.claim)

    def test_llm_failure_falls_back_to_first_sentence(self) -> None:
        abstract = "First finding sentence. Second sentence."
        paper = make_paper(abstract)

        def broken_chat(messages):
            raise RuntimeError("model offline")

        claims = extract_claims([paper], use_llm=True, chat=broken_chat)
        result = claims[paper_key(paper)]
        self.assertEqual(result.provider, "abstract_sentence")
        self.assertEqual(result.claim, "First finding sentence.")

    def test_no_abstract_uses_title(self) -> None:
        paper = make_paper("", title="A title with enough length")
        result = fallback_extraction(paper)
        self.assertEqual(result.locator, "title")
        self.assertEqual(result.provider, "title")
        self.assertEqual(result.quote, "A title with enough length")

    def test_use_llm_false_skips_chat(self) -> None:
        def boom(messages):
            raise AssertionError("should not call LLM")

        paper = make_paper("A finding sentence.")
        claims = extract_claims([paper], use_llm=False, chat=boom)
        self.assertEqual(claims[paper_key(paper)].provider, "abstract_sentence")

    def test_batch_ids_are_mapped_correctly(self) -> None:
        first = make_paper("We report accuracy 91.2 on dataset A.", title="First")
        second = make_paper("We report accuracy 87.5 on dataset B.", title="Second")
        claims = extract_claims(
            [first, second],
            use_llm=True,
            chat=lambda messages: {
                "claims": [
                    {"id": "p1", "claim": "Accuracy reaches 91.2 on dataset A."},
                    {"id": "p2", "claim": "Accuracy reaches 87.5 on dataset B."},
                ]
            },
        )
        self.assertEqual(claims[paper_key(first)].provider, "llm")
        self.assertEqual(claims[paper_key(second)].provider, "llm")
        self.assertIn("91.2", claims[paper_key(first)].claim)
        self.assertIn("87.5", claims[paper_key(second)].claim)


if __name__ == "__main__":
    unittest.main()
