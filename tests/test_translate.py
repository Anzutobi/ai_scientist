# -*- coding: utf-8 -*-
"""中文 -> 英文翻译：provider 选择、回退与检索集成。"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scientist_core.capabilities import search as search_mod  # noqa: E402
from scientist_core.capabilities.search import Paper, format_results, search_all  # noqa: E402
from scientist_core.capabilities.translate import (  # noqa: E402
    Translation,
    TranslationError,
    needs_translation,
    translate_to_english,
)

GOOGLE_JSON = json.dumps([[["graph neural networks", "图神经网络", None, None]], None, "en"])
MYMEMORY_JSON = json.dumps(
    {"responseStatus": 200, "responseData": {"translatedText": "graph neural networks"}}
)


def fake_google(url: str, timeout: float) -> str:
    return GOOGLE_JSON


def fake_fallback(url: str, timeout: float) -> str:
    if "googleapis" in url:
        raise TranslationError("blocked")
    return MYMEMORY_JSON


def fake_fail(url: str, timeout: float) -> str:
    raise TranslationError("blocked")


class TranslateTest(unittest.TestCase):
    def test_needs_translation(self) -> None:
        self.assertTrue(needs_translation("图神经网络如何提升节点分类"))
        self.assertTrue(needs_translation("グラフニューラルネットワーク"))
        self.assertFalse(needs_translation("graph neural networks"))

    def test_google_provider(self) -> None:
        result = translate_to_english("图神经网络", provider="google", fetch=fake_google)
        self.assertEqual(result.text, "graph neural networks")
        self.assertEqual(result.provider, "google")
        self.assertTrue(result.changed)

    def test_auto_falls_back_to_mymemory(self) -> None:
        result = translate_to_english("图神经网络", provider="auto", fetch=fake_fallback)
        self.assertEqual(result.provider, "mymemory")
        self.assertEqual(result.text, "graph neural networks")

    def test_all_providers_fail_returns_original(self) -> None:
        result = translate_to_english("图神经网络", provider="auto", fetch=fake_fail)
        self.assertEqual(result.text, "图神经网络")
        self.assertEqual(result.provider, "none")
        self.assertIn("blocked", result.error or "")

    def test_disabled_provider_returns_original(self) -> None:
        result = translate_to_english("图神经网络", provider="none", fetch=fake_fail)
        self.assertEqual(result.text, "图神经网络")
        self.assertEqual(result.error, "translation disabled")

    def test_english_input_skips_fetch(self) -> None:
        def boom(url: str, timeout: float) -> str:
            raise AssertionError("should not fetch")

        result = translate_to_english("graph neural networks", fetch=boom)
        self.assertEqual(result.provider, "none")
        self.assertFalse(result.changed)


class SearchTranslationTest(unittest.TestCase):
    def test_search_uses_english_query(self) -> None:
        sample = Paper(
            title="Graph Neural Networks",
            authors=("A. Author",),
            year=2020,
            doi="10.1000/xyz",
            url="https://example.org",
            abstract="Graph neural networks work.",
            venue="Journal",
            source="openalex",
        )
        translator = lambda text, timeout: Translation(text, "graph neural networks", "google")

        with mock.patch.object(search_mod, "search_openalex", return_value=[sample]) as fake:
            report = search_all(
                "图神经网络如何提升节点分类",
                limit_per_source=3,
                sources=("openalex",),
                translator=translator,
            )

        fake.assert_called_once_with("graph neural networks", 3, 30.0)
        self.assertEqual(report.query, "图神经网络如何提升节点分类")
        self.assertEqual(report.query_en, "graph neural networks")
        self.assertEqual((report.translation or {})["provider"], "google")
        self.assertIn("query_en: graph neural networks", format_results(report))

    def test_translation_failure_is_recorded_not_raised(self) -> None:
        translator = lambda text, timeout: Translation(
            text, text, "none", error="translation disabled"
        )

        with mock.patch.object(search_mod, "search_openalex", return_value=[]):
            report = search_all(
                "图神经网络",
                limit_per_source=3,
                sources=("openalex",),
                translator=translator,
            )

        self.assertEqual(report.query_en, "图神经网络")
        self.assertEqual((report.translation or {})["error"], "translation disabled")


if __name__ == "__main__":
    unittest.main()
