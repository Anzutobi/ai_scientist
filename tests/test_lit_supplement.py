# -*- coding: utf-8 -*-
"""定向阅读补充：LIT 消费 PLAN 的 request，追加证据并受预算约束。"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scientist_core import orchestrator  # noqa: E402
from scientist_core.capabilities.claim_extraction import ClaimExtraction  # noqa: E402
from scientist_core.capabilities.search import Paper, SearchReport, paper_key  # noqa: E402
from scientist_core.contracts.loader import load_task, now_iso  # noqa: E402
from scientist_core.stages.base import StageContext  # noqa: E402
from scientist_core.stages.literature import LiteratureStage  # noqa: E402

TASK_YAML = """\
task_id: supplement-demo
question: graph neural networks for node classification
domain: machine-learning
deliverables:
  - plan
budget:
  max_llm_calls: 10
  max_wall_minutes: 30
  max_cost_usd: 0.1
  max_papers: 10
  max_reading_rounds: 1
"""


def paper(doi: str, title: str, abstract: str) -> Paper:
    return Paper(
        title=title,
        authors=("A. Author",),
        year=2024,
        doi=doi,
        url=f"https://doi.org/{doi}",
        abstract=abstract,
        venue="Journal",
        source="openalex",
        peer_reviewed=True,
        venue_type="journal",
    )


class SupplementTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        task = self.root / "task.yaml"
        task.write_text(TASK_YAML, encoding="utf-8")
        self.run_dir = orchestrator.create_run(task, self.root / "runs")
        self.task = load_task(self.run_dir / "task.yaml")
        self.lit = self.run_dir / "literature"
        self.plan = self.run_dir / "plan"
        self.lit.mkdir()
        self.plan.mkdir()

        (self.lit / "query_plan.json").write_text(
            json.dumps({"query_en": "graph neural networks", "keywords": ["graph neural networks"]}),
            encoding="utf-8",
        )
        (self.lit / "queries.json").write_text("{}", encoding="utf-8")
        (self.lit / "candidates.jsonl").write_text(
            json.dumps({"title": "Old paper", "doi": "10.1000/old"}) + "\n",
            encoding="utf-8",
        )
        (self.lit / "evidence.jsonl").write_text(
            json.dumps(
                {
                    "evidence_id": "ev-001",
                    "title": "Old paper",
                    "claim": "Graph neural networks improve accuracy.",
                    "quality": "high",
                    "quote": "Graph neural networks improve accuracy.",
                    "locator": "abstract",
                    "source": {"type": "paper", "url": "https://doi.org/10.1000/old"},
                }
            )
            + "\n",
            encoding="utf-8",
        )
        (self.plan / "reading_request.json").write_text(
            json.dumps(
                {
                    "round": 1,
                    "query_en": "graph neural networks",
                    "openalex_queries": ["graph neural networks"],
                    "arxiv_queries": [],
                    "missing_keywords": ["graph neural networks"],
                    "max_new_papers": 2,
                }
            ),
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_supplement_appends_new_evidence_and_consumes_request(self) -> None:
        old = paper("10.1000/old", "Old paper", "Graph neural networks improve accuracy.")
        new = paper(
            "10.1000/new",
            "New paper",
            "Graph neural networks improve node classification accuracy.",
        )

        def searcher(query, limit_per_source, sources, timeout, **kwargs):
            return SearchReport(
                query=query,
                limit_per_source=limit_per_source,
                sources=tuple(sources),
                papers=[old, new],
                counts={"openalex": 2},
                errors={},
                retrieved_at=now_iso(),
                query_log=[{"source": "openalex", "query": "graph", "count": 2}],
            )

        def extractor(items):
            return {
                paper_key(item): ClaimExtraction(
                    claim=f"LLM claim for {item.title}",
                    quote=item.abstract,
                    locator="abstract",
                    provider="llm",
                )
                for item in items
            }

        state = orchestrator.load_state(self.run_dir)
        state["supplement_round"] = 1
        ctx = StageContext(run_dir=self.run_dir, task=self.task, state=state)
        result = LiteratureStage(searcher=searcher, claim_extractor=extractor).run(ctx)

        candidates = [
            json.loads(line)
            for line in (self.lit / "candidates.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        evidence = [
            json.loads(line)
            for line in (self.lit / "evidence.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        self.assertEqual(len(candidates), 2)  # 旧 + 新，重复的 old 被过滤
        self.assertEqual(len(evidence), 2)
        self.assertEqual(evidence[1]["evidence_id"], "ev-002")
        self.assertIn("LLM claim", evidence[1]["claim"])
        self.assertTrue((self.lit / "supplement_round_1.json").is_file())
        self.assertFalse((self.plan / "reading_request.json").exists())
        self.assertTrue((self.plan / "reading_request.round-1.json").is_file())

        synthesis = (self.lit / "synthesis.md").read_text(encoding="utf-8")
        self.assertIn("## Supplement round 1", synthesis)
        self.assertIn("added evidence: 1", synthesis)
        self.assertIn("claim sources (new): llm=1", synthesis)
        self.assertIn("| ev-002 |", synthesis)

        checks = {check.id: check for check in result.checks}
        self.assertTrue(checks["LIT-BUDGET"].ok)
        self.assertTrue(checks["LIT-SOURCES"].ok)

    def test_supplement_respects_remaining_budget(self) -> None:
        # 已有 10 条 candidate = 预算上限，不应再检索
        (self.lit / "candidates.jsonl").write_text(
            "\n".join(
                json.dumps({"title": f"p{i}", "doi": f"10.1000/{i}"}) for i in range(10)
            )
            + "\n",
            encoding="utf-8",
        )
        called = {"count": 0}

        def searcher(*args, **kwargs):
            called["count"] += 1
            raise AssertionError("should not search when budget is exhausted")

        state = orchestrator.load_state(self.run_dir)
        state["supplement_round"] = 1
        ctx = StageContext(run_dir=self.run_dir, task=self.task, state=state)
        LiteratureStage(searcher=searcher).run(ctx)

        self.assertEqual(called["count"], 0)
        self.assertTrue((self.lit / "supplement_round_1.json").is_file())
        synthesis = (self.lit / "synthesis.md").read_text(encoding="utf-8")
        self.assertIn("## Supplement round 1", synthesis)
        self.assertIn("added evidence: 0", synthesis)
        self.assertIn("search: skipped", synthesis)

    def test_deep_read_branch_writes_index_and_consumes_request(self) -> None:
        from scientist_core.capabilities.deep_read import DeepReadResult

        (self.plan / "reading_request.json").write_text(
            json.dumps(
                {
                    "mode": "deep_read",
                    "round": 1,
                    "targets": ["doi:10.1000/old"],
                    "max_papers": 1,
                }
            ),
            encoding="utf-8",
        )
        (self.lit / "candidates.jsonl").write_text(
            json.dumps(
                {
                    "title": "Old paper",
                    "doi": "10.1000/old",
                    "url": "https://doi.org/10.1000/old",
                    "authors": ["A. Author"],
                    "year": 2024,
                    "abstract": "Graph neural networks improve accuracy.",
                    "source": "openalex",
                }
            )
            + "\n",
            encoding="utf-8",
        )

        def deep_reader(paper):
            return DeepReadResult(
                paper_key="doi:10.1000/old",
                title=paper.title,
                url=paper.url,
                status="ok",
                provider="llm",
                methods=["message passing"],
                experimental_design=["ablation on depth"],
            )

        state = orchestrator.load_state(self.run_dir)
        state["deep_read_round"] = 1
        ctx = StageContext(run_dir=self.run_dir, task=self.task, state=state)
        result = LiteratureStage(deep_reader=deep_reader).run(ctx)

        index = json.loads(
            (self.lit / "deep_read_index.json").read_text(encoding="utf-8")
        )
        self.assertEqual(len(index["items"]), 1)
        self.assertEqual(index["items"][0]["methods"], ["message passing"])
        self.assertTrue((self.plan / "reading_request.deep_read-1.json").is_file())
        self.assertFalse((self.plan / "reading_request.json").exists())
        checks = {check.id: check for check in result.checks}
        self.assertTrue(checks["LIT-DEEP-READ"].ok)

    def test_deep_read_falls_back_to_next_candidate(self) -> None:
        from scientist_core.capabilities.deep_read import DeepReadResult

        (self.plan / "reading_request.json").write_text(
            json.dumps(
                {
                    "mode": "deep_read",
                    "round": 1,
                    "targets": ["doi:10.1000/old"],
                    "max_papers": 1,
                }
            ),
            encoding="utf-8",
        )
        (self.lit / "candidates.jsonl").write_text(
            json.dumps(
                {
                    "title": "Old paper",
                    "doi": "10.1000/old",
                    "url": "https://doi.org/10.1000/old",
                    "abstract": "Graph neural networks improve accuracy.",
                    "source": "openalex",
                }
            )
            + "\n"
            + json.dumps(
                {
                    "title": "New paper",
                    "doi": "10.1000/new",
                    "url": "https://arxiv.org/abs/2401.00001",
                    "abstract": "Graph neural networks improve accuracy.",
                    "source": "arxiv",
                }
            )
            + "\n",
            encoding="utf-8",
        )

        def deep_reader(paper):
            status = "ok" if paper.doi == "10.1000/new" else "unavailable"
            return DeepReadResult(
                paper_key=f"doi:{paper.doi}",
                title=paper.title,
                url=paper.url,
                status=status,
                provider="llm" if status == "ok" else "none",
                methods=["message passing"] if status == "ok" else [],
                experimental_design=["ablation"] if status == "ok" else [],
                error=None if status == "ok" else "no full text",
            )

        state = orchestrator.load_state(self.run_dir)
        state["deep_read_round"] = 1
        ctx = StageContext(run_dir=self.run_dir, task=self.task, state=state)
        result = LiteratureStage(deep_reader=deep_reader).run(ctx)

        index = json.loads(
            (self.lit / "deep_read_index.json").read_text(encoding="utf-8")
        )
        statuses = {item["paper_key"]: item["status"] for item in index["items"]}
        self.assertEqual(statuses["doi:10.1000/old"], "unavailable")
        self.assertEqual(statuses["doi:10.1000/new"], "ok")
        checks = {check.id: check for check in result.checks}
        self.assertTrue(checks["LIT-DEEP-READ"].ok)


if __name__ == "__main__":
    unittest.main()
