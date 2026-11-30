# -*- coding: utf-8 -*-
"""Query planner：LLM 优先、规则回退、检索计划字段。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scientist_core.capabilities import search as search_mod  # noqa: E402
from scientist_core.capabilities.query_planner import plan_query  # noqa: E402
from scientist_core.capabilities.search import search_all  # noqa: E402
from scientist_core.capabilities.translate import Translation  # noqa: E402


def fake_translator(text: str, timeout: float) -> Translation:
    return Translation(text, "graph neural networks for node classification", "google")


class QueryPlannerTest(unittest.TestCase):
    def test_rules_plan_translates_and_extracts_keywords(self) -> None:
        plan = plan_query(
            "图神经网络如何提升节点分类",
            planner="rules",
            translator=fake_translator,
        )
        self.assertEqual(plan.provider, "rules")
        self.assertEqual(plan.query_en, "graph neural networks for node classification")
        self.assertIn("graph", plan.keywords)
        self.assertIn("all:graph", plan.arxiv_query)
        self.assertGreaterEqual(len(plan.openalex_queries), 1)
        self.assertGreaterEqual(len(plan.arxiv_queries), 1)
        self.assertEqual(plan.openalex_queries[0], plan.openalex_query)
        self.assertEqual((plan.translation or {})["provider"], "google")

    def test_english_question_does_not_call_translator(self) -> None:
        def boom(text: str, timeout: float) -> Translation:
            raise AssertionError("translator should not be called")

        plan = plan_query("graph neural networks", planner="rules", translator=boom)
        self.assertEqual(plan.query_en, "graph neural networks")
        self.assertIn("graph", plan.keywords)

    def test_llm_plan_uses_structured_output(self) -> None:
        payload = {
            "query_en": "graph neural networks for node classification",
            "keywords": ["graph neural networks", "node classification"],
            "synonyms": ["GNN"],
            "subquestions": ["Which GNN variants improve node classification?"],
            "openalex_queries": [
                "graph neural networks node classification",
                "GNN node classification accuracy",
            ],
            "arxiv_queries": [
                "all:graph AND all:neural AND all:classification",
                "all:gnn AND all:node AND all:classification",
            ],
        }
        plan = plan_query(
            "图神经网络如何提升节点分类",
            planner="llm",
            translator=fake_translator,
            chat=lambda messages: payload,
        )
        self.assertEqual(plan.provider, "llm")
        self.assertEqual(plan.synonyms, ["GNN"])
        self.assertEqual(len(plan.subquestions), 1)
        self.assertEqual(len(plan.openalex_queries), 2)
        self.assertEqual(len(plan.arxiv_queries), 2)
        self.assertEqual(plan.arxiv_query, "all:graph AND all:neural AND all:classification")

    def test_llm_failure_falls_back_to_rules(self) -> None:
        def broken_chat(messages):
            raise RuntimeError("model offline")

        plan = plan_query(
            "图神经网络如何提升节点分类",
            planner="llm",
            translator=fake_translator,
            chat=broken_chat,
        )
        self.assertEqual(plan.provider, "rules")
        self.assertIn("model offline", plan.error or "")
        self.assertEqual(plan.query_en, "graph neural networks for node classification")

    def test_llm_without_query_en_falls_back(self) -> None:
        plan = plan_query(
            "图神经网络如何提升节点分类",
            planner="llm",
            translator=fake_translator,
            chat=lambda messages: {"keywords": ["graph"]},
        )
        self.assertEqual(plan.provider, "rules")
        self.assertIn("query_en", plan.error or "")

    def test_chinese_without_translation_has_no_arxiv_query(self) -> None:
        def identity(text: str, timeout: float) -> Translation:
            return Translation(text, text, "none", error="translation disabled")

        plan = plan_query("图神经网络", planner="rules", translator=identity)
        self.assertEqual(plan.query_en, "图神经网络")
        self.assertEqual(plan.arxiv_query, "")

    def test_search_uses_planner_queries_per_source(self) -> None:
        with mock.patch.object(search_mod, "search_openalex", return_value=[]) as openalex:
            with mock.patch.object(search_mod, "search_arxiv", return_value=[]) as arxiv:
                search_all(
                    "图神经网络",
                    sources=("openalex", "arxiv"),
                    query_en="graph neural networks",
                    source_queries={
                        "openalex": ["graph neural networks node classification", "GNN node classification"],
                        "arxiv": ["all:graph AND all:neural", "all:gnn AND all:node"],
                    },
                )

        self.assertEqual(openalex.call_count, 2)
        openalex.assert_any_call("graph neural networks node classification", 10, 30.0)
        openalex.assert_any_call("GNN node classification", 10, 30.0)

        self.assertEqual(arxiv.call_count, 2)
        arxiv.assert_any_call(
            "graph neural networks", 10, 30.0, search_query="all:graph AND all:neural"
        )
        arxiv.assert_any_call(
            "graph neural networks", 10, 30.0, search_query="all:gnn AND all:node"
        )


if __name__ == "__main__":
    unittest.main()
