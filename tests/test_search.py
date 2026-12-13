# -*- coding: utf-8 -*-
"""检索与 LIT 阶段：解析、去重、落盘。"""

from __future__ import annotations

import json
import http.client
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scientist_core import orchestrator  # noqa: E402
from scientist_core.capabilities.claim_extraction import ClaimExtraction  # noqa: E402
from scientist_core.capabilities.search import Paper, SearchError, SearchReport  # noqa: E402
from scientist_core.capabilities.search import (  # noqa: E402
    build_arxiv_query,
    merge_papers,
    parse_arxiv,
    parse_openalex,
    paper_key,
    save_search,
    search_openalex,
)
from scientist_core.contracts.loader import load_task, now_iso, validate_jsonl  # noqa: E402
from scientist_core.stages.base import StageContext  # noqa: E402
from scientist_core.stages.literature import LiteratureStage  # noqa: E402

TASK_YAML = """\
task_id: toy-search
question: Does graph neural network improve node classification?
domain: machine-learning
deliverables:
  - plan
budget:
  max_llm_calls: 10
  max_wall_minutes: 5
  max_cost_usd: 0.1
  max_papers: 10
"""

OPENALEX_PAYLOAD = {
    "results": [
        {
            "display_name": "Graph Neural Networks",
            "doi": "https://doi.org/10.1000/xyz",
            "publication_year": 2020,
            "authorships": [{"author": {"display_name": "A. Author"}}],
            "primary_location": {
                "landing_page_url": "https://example.org/paper",
                "source": {"display_name": "Journal"},
            },
            "abstract_inverted_index": {
                "Graph": [0],
                "neural": [1],
                "networks": [2],
                "work": [3],
                "well": [4],
            },
            "publication_date": "2020-01-01",
        },
        {"display_name": "", "doi": None},
    ]
}

ARXIV_XML = """\
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">
  <entry>
    <id>http://arxiv.org/abs/2101.00001v1</id>
    <title>Graph Neural Networks for Classification</title>
    <summary>We study graph neural networks for node classification. Results improve.</summary>
    <published>2021-01-01T00:00:00Z</published>
    <author><name>B. Author</name></author>
    <arxiv:doi>10.1000/abc</arxiv:doi>
    <arxiv:journal_ref>TestConf</arxiv:journal_ref>
  </entry>
</feed>
"""


def paper(title: str, doi: str | None, url: str, abstract: str, source: str = "openalex") -> Paper:
    return Paper(
        title=title,
        authors=("A. Author",),
        year=2020,
        doi=doi,
        url=url,
        abstract=abstract,
        venue="Journal",
        source=source,
        published="2020-01-01",
    )


class ParseTest(unittest.TestCase):
    def test_remote_disconnect_is_recordable_search_error(self) -> None:
        """文献服务关闭连接时，将底层异常转换为可记录的 SearchError。"""
        with patch("scientist_core.capabilities.search.urlopen",
                   side_effect=http.client.RemoteDisconnected("Remote end closed connection")):
            with self.assertRaisesRegex(SearchError, "network error.*Remote end closed connection"):
                search_openalex("few-shot medicine", 5)

    def test_openalex_rate_limit_is_retried(self) -> None:
        """OpenAlex 瞬时限流时重试同一查询，避免整组检索失去证据。"""
        calls = []

        def fake(url, timeout):
            calls.append(url)
            if len(calls) == 1:
                raise SearchError("HTTP 429 for https://api.openalex.org/works: rate limit")
            return OPENALEX_PAYLOAD

        with patch("scientist_core.capabilities.search._get_json", side_effect=fake), \
             patch("scientist_core.capabilities.search.time.sleep") as sleep:
            papers = search_openalex("few-shot medicine", 5)
        self.assertEqual(len(papers), 1)
        self.assertEqual(len(calls), 2)
        self.assertEqual(sleep.call_count, 1)

    def test_openalex_rate_limit_reports_after_bounded_retries(self) -> None:
        """连续限流后仍按原样报错，不无限重试。"""
        with patch("scientist_core.capabilities.search._get_json",
                   side_effect=SearchError("HTTP 429 for https://api.openalex.org/works")), \
             patch("scientist_core.capabilities.search.time.sleep"):
            with self.assertRaisesRegex(SearchError, "HTTP 429"):
                search_openalex("few-shot medicine", 5)

    def test_parse_openalex(self) -> None:
        papers = parse_openalex(OPENALEX_PAYLOAD)
        self.assertEqual(len(papers), 1)
        p = papers[0]
        self.assertEqual(p.title, "Graph Neural Networks")
        self.assertEqual(p.doi, "10.1000/xyz")
        self.assertEqual(p.abstract, "Graph neural networks work well")
        self.assertEqual(p.authors, ("A. Author",))
        self.assertEqual(p.year, 2020)

    def test_parse_arxiv(self) -> None:
        papers = parse_arxiv(ARXIV_XML)
        self.assertEqual(len(papers), 1)
        p = papers[0]
        self.assertEqual(p.title, "Graph Neural Networks for Classification")
        self.assertEqual(p.doi, "10.1000/abc")
        self.assertEqual(p.source, "arxiv")
        self.assertEqual(p.venue, "TestConf")
        self.assertEqual(p.year, 2021)

    def test_arxiv_query_uses_terms_and_is_ascii_only(self) -> None:
        query = build_arxiv_query("How does graph neural network improve classification?")
        self.assertEqual(
            query,
            "all:graph AND all:neural AND all:network AND all:improve AND all:classification",
        )
        with self.assertRaises(SearchError):
            build_arxiv_query("图神经网络如何提升节点分类")

    def test_merge_prefers_richer_duplicate(self) -> None:
        sparse = paper("Graph Neural Networks", "10.1000/xyz", "https://a", "short")
        rich = paper("Graph Neural Networks", "10.1000/xyz", "https://b", "a much longer abstract")
        merged = merge_papers([sparse, rich])
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0].url, "https://b")

    def test_save_search_writes_three_files(self) -> None:
        report = SearchReport(
            query="gnn",
            limit_per_source=2,
            sources=("openalex",),
            papers=[paper("T", "10.1000/x", "https://x", "abstract text")],
            counts={"openalex": 1},
            errors={},
            retrieved_at=now_iso(),
        )
        with tempfile.TemporaryDirectory() as tmp:
            paths = save_search(report, Path(tmp))
            self.assertTrue(paths["queries"].is_file())
            self.assertTrue(paths["candidates"].is_file())
            self.assertTrue(paths["results"].is_file())
            rows = (paths["candidates"]).read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(rows), 1)
            self.assertEqual(json.loads(rows[0])["title"], "T")


class LiteratureStageTest(unittest.TestCase):
    def _run_stage(self, searcher, claim_extractor=None) -> tuple[Path, object]:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        task_path = root / "task.yaml"
        task_path.write_text(TASK_YAML, encoding="utf-8")
        run_dir = orchestrator.create_run(task_path, root / "runs")
        task = load_task(run_dir / "task.yaml")
        state = orchestrator.load_state(run_dir)
        ctx = StageContext(run_dir=run_dir, task=task, state=state)
        result = LiteratureStage(searcher=searcher, claim_extractor=claim_extractor).run(ctx)
        return run_dir, result

    def test_stage_writes_candidates_and_evidence(self) -> None:
        def searcher(query, limit_per_source, sources, timeout, **kwargs):
            return SearchReport(
                query=query,
                limit_per_source=limit_per_source,
                sources=tuple(sources),
                papers=[
                    paper("Paper One", "10.1000/a", "https://a", "We show a result. More text."),
                    paper("Paper Two", None, "https://b", "Another abstract."),
                ],
                counts={"openalex": 1, "arxiv": 1},
                errors={},
                retrieved_at=now_iso(),
            )

        run_dir, result = self._run_stage(searcher)
        lit = run_dir / "literature"

        self.assertEqual(validate_jsonl(lit / "evidence.jsonl", "evidence"), 2)
        self.assertEqual(len((lit / "candidates.jsonl").read_text(encoding="utf-8").splitlines()), 2)
        self.assertTrue((lit / "queries.json").is_file())
        self.assertTrue((lit / "query_plan.json").is_file())
        self.assertTrue((lit / "synthesis.md").is_file())
        self.assertTrue((lit / "gap.md").is_file())

        by_id = {check.id: check for check in result.checks}
        self.assertTrue(by_id["LIT-SOURCES"].ok)
        self.assertTrue(by_id["LIT-TRACEABLE"].ok)
        self.assertTrue(by_id["LIT-QUOTE"].ok)
        self.assertEqual(by_id["LIT-KEY-DOUBLE"].severity, "warn")

    def test_stage_fails_when_no_results(self) -> None:
        def searcher(query, limit_per_source, sources, timeout, **kwargs):
            return SearchReport(
                query=query,
                limit_per_source=limit_per_source,
                sources=tuple(sources),
                papers=[],
                counts={"openalex": 0, "arxiv": 0},
                errors={"openalex": "boom", "arxiv": "boom"},
                retrieved_at=now_iso(),
            )

        _, result = self._run_stage(searcher)
        by_id = {check.id: check for check in result.checks}
        self.assertFalse(by_id["LIT-SOURCES"].ok)

    def test_stage_uses_extracted_claims(self) -> None:
        papers = [
            paper("Paper One", "10.1000/a", "https://a", "We show a result. More text."),
            paper("Paper Two", None, "https://b", "Another abstract."),
        ]

        def searcher(query, limit_per_source, sources, timeout, **kwargs):
            return SearchReport(
                query=query,
                limit_per_source=limit_per_source,
                sources=tuple(sources),
                papers=papers,
                counts={"openalex": 2},
                errors={},
                retrieved_at=now_iso(),
            )

        def claim_extractor(items):
            return {
                paper_key(item): ClaimExtraction(
                    claim=f"LLM claim for {item.title}",
                    quote=item.abstract or item.title,
                    locator="abstract" if item.abstract else "title",
                    provider="llm",
                )
                for item in items
            }

        run_dir, _ = self._run_stage(searcher, claim_extractor=claim_extractor)
        rows = [
            json.loads(line)
            for line in (run_dir / "literature" / "evidence.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        self.assertTrue(all(row["claim"].startswith("LLM claim") for row in rows))
        self.assertTrue(all("claim:llm" in row["tags"] for row in rows))
        synthesis = (run_dir / "literature" / "synthesis.md").read_text(encoding="utf-8")
        self.assertIn("claim 来源：llm=2", synthesis)
        self.assertNotIn("claim 为摘要首句", synthesis)


if __name__ == "__main__":
    unittest.main()
