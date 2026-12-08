# -*- coding: utf-8 -*-
"""深度阅读：全文抓取、章节切分、LLM 方法与实验设计抽取。"""

from __future__ import annotations

import sys
import unittest
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scientist_core.capabilities.deep_read import (  # noqa: E402
    FullTextError,
    _pdf_to_text,
    deep_read,
    fetch_fulltext,
    select_excerpt,
    split_sections,
)
from scientist_core.capabilities.search import Paper  # noqa: E402
from scientist_core.capabilities.paper_enrichment import build_paper_evidence

HTML = """
<html><body>
<h1>A paper</h1>
<h2>3 Method</h2>
<p>We use message passing over a graph.</p>
<h2>4 Experimental Setup</h2>
<p>We compare GNN against MLP with 3 seeds and an ablation on depth.</p>
<h2>5 Results</h2>
<p>The GNN improves accuracy.</p>
</body></html>
"""


def make_paper() -> Paper:
    return Paper(
        title="A paper",
        authors=("A. Author",),
        year=2024,
        doi="10.1000/x",
        url="https://example.org/paper",
        abstract="Graph neural networks improve accuracy.",
        venue="Journal",
        source="openalex",
        html_url="https://example.org/paper.html",
    )


class DeepReadTest(unittest.TestCase):
    def test_fetch_fulltext_from_html(self) -> None:
        full = fetch_fulltext(make_paper(), fetch_text=lambda url, timeout: HTML)
        self.assertEqual(full.source, "html")
        self.assertIn("message passing", full.text)

    def test_section_split_and_excerpt(self) -> None:
        sections = split_sections(
            "1 Introduction\nBackground.\n2 Method\nWe use GNN.\n"
            "3 Experimental Setup\nWe compare GNN and MLP.\n4 Results\nBetter."
        )
        names = " ".join(section["name"].lower() for section in sections)
        self.assertIn("method", names)
        self.assertIn("experimental", names)
        excerpt = select_excerpt(sections)
        self.assertIn("We use GNN", excerpt)

    def test_llm_extracts_methods_and_design(self) -> None:
        def chat(messages):
            return {
                "methods": ["message passing"],
                "baselines": ["MLP"],
                "datasets": ["toy graph"],
                "metrics": ["accuracy"],
                "reported_results": ["The GNN improves accuracy."],
                "experimental_design": ["GNN vs MLP, 3 seeds, depth ablation"],
                "useful_methods": ["depth ablation"],
                "limitations": ["single dataset"],
            }

        result = deep_read(
            make_paper(),
            use_llm=True,
            chat=chat,
            fetch_text=lambda url, timeout: HTML,
        )
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.provider, "llm")
        self.assertIn("message passing", result.methods)
        self.assertEqual(result.reported_results, ["The GNN improves accuracy."])
        self.assertIn("GNN vs MLP, 3 seeds, depth ablation", result.experimental_design)

    def test_llm_failure_keeps_sections(self) -> None:
        def broken(messages):
            raise RuntimeError("offline")

        result = deep_read(
            make_paper(),
            use_llm=True,
            chat=broken,
            fetch_text=lambda url, timeout: HTML,
        )
        self.assertEqual(result.status, "partial")
        self.assertEqual(result.provider, "sections")
        self.assertTrue(result.sections)

    def test_paper_evidence_requires_verbatim_source(self) -> None:
        """保留基线的真实位置，拒绝模型补造的基准数据。"""
        def chat(_messages):
            return {"methods": ["message passing"], "field_evidence": [
                {"field": "baselines", "value": "MLP",
                 "quote": "We compare GNN against MLP with 3 seeds"},
                {"field": "datasets", "value": "Cora", "quote": "We evaluated on Cora."},
            ]}

        result = deep_read(make_paper(), use_llm=True, chat=chat, fetch_text=lambda *_: HTML)
        evidence = build_paper_evidence(result)
        self.assertEqual(evidence["fields"]["baselines"][0]["locator"], "section:4 Experimental Setup")
        self.assertIn("datasets", evidence["unknown_fields"])

    def test_unavailable_fulltext(self) -> None:
        def fail(url, timeout):
            raise OSError("not found")

        result = deep_read(make_paper(), use_llm=False, fetch_text=fail)
        self.assertEqual(result.status, "unavailable")
        self.assertFalse(result.methods)

    def test_html_error_page_at_pdf_url_is_recorded_as_unavailable(self) -> None:
        """PDF URL 返回 HTML 时按单篇全文不可用处理，不让 pypdf 崩溃整个任务。"""
        paper = replace(make_paper(), html_url=None, url="https://example.org/paper.pdf",
                        pdf_url="https://example.org/paper.pdf")
        html_error = b"\n<!DOCTYPE html><html><body>Access denied</body></html>"

        with self.assertRaisesRegex(FullTextError, "missing %PDF- header"):
            _pdf_to_text(html_error)

        result = deep_read(paper, use_llm=False, fetch_bytes=lambda *_: html_error)
        self.assertEqual(result.status, "unavailable")
        self.assertIn("not a PDF", result.error)

    def test_truncated_pdf_parser_error_is_wrapped_for_source_fallback(self) -> None:
        """pypdf 格式异常转为全文源错误，由 fetch_fulltext 记录并继续。"""
        paper = replace(make_paper(), html_url=None, url="https://example.org/paper.pdf",
                        pdf_url="https://example.org/paper.pdf")
        truncated = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n"
        full = fetch_fulltext(paper, fetch_bytes=lambda *_: truncated)
        self.assertFalse(full.text)
        self.assertIn("missing %%EOF marker", full.error)


if __name__ == "__main__":
    unittest.main()
