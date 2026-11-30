# -*- coding: utf-8 -*-
"""端到端：LIT 初筛 → PLAN 请求 → LIT 补充去重 → PLAN 重评估 → 有限退出。

不联网、不调用 LLM：用假 searcher / planner / claim extractor 驱动真实阶段。
"""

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
from scientist_core.capabilities.deep_read import DeepReadResult  # noqa: E402
from scientist_core.capabilities.query_planner import QueryPlan  # noqa: E402
from scientist_core.capabilities.search import Paper, SearchReport, paper_key  # noqa: E402
from scientist_core.contracts.loader import now_iso  # noqa: E402
from scientist_core.stages.literature import LiteratureStage  # noqa: E402
from scientist_core.stages.plan import PlanStage  # noqa: E402
from scientist_core.stages.registry import build_registry  # noqa: E402

TASK_YAML = """\
task_id: e2e-plan-loop
question: graph neural networks for node classification
domain: machine-learning
deliverables:
  - plan
budget:
  max_llm_calls: 10
  max_wall_minutes: 10
  max_cost_usd: 0.1
  max_papers: 8
  max_reading_rounds: 1
  max_deep_reads: 0
  max_deep_read_rounds: 0
"""

DEEP_TASK_YAML = """\
task_id: e2e-deep-read
question: graph neural networks for node classification
domain: machine-learning
deliverables:
  - plan
budget:
  max_llm_calls: 10
  max_wall_minutes: 10
  max_cost_usd: 0.1
  max_papers: 8
  max_reading_rounds: 1
  max_deep_reads: 1
  max_deep_read_rounds: 1
"""


def make_paper(index: int) -> Paper:
    title = f"Graph neural networks node classification paper {index}"
    return Paper(
        title=title,
        authors=("A. Author",),
        year=2024,
        doi=f"10.1000/{index}",
        url=f"https://doi.org/10.1000/{index}",
        pdf_url=f"https://arxiv.org/pdf/2401.0000{index}.pdf",
        abstract=(
            "Our method uses graph neural networks, outperforms the baseline MLP "
            "on the benchmark dataset, and improves node classification accuracy."
        ),
        venue="Journal",
        source="openalex",
        peer_reviewed=True,
        venue_type="journal",
    )


def report(papers) -> SearchReport:
    return SearchReport(
        query="graph neural networks for node classification",
        limit_per_source=5,
        sources=("openalex",),
        papers=list(papers),
        counts={"openalex": len(papers)},
        errors={},
        retrieved_at=now_iso(),
    )


class PlanLoopE2ETest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        task = self.root / "task.yaml"
        task.write_text(TASK_YAML, encoding="utf-8")
        self.run_dir = orchestrator.create_run(task, self.root / "runs")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _planner(self, question: str, domain: str = "") -> QueryPlan:
        return QueryPlan(
            original=question,
            query_en="graph neural networks node classification",
            keywords=["graph neural networks", "node classification"],
            synonyms=[],
            subquestions=[],
            openalex_query="graph neural networks node classification",
            arxiv_query="all:graph AND all:neural AND all:classification",
            provider="rules",
            openalex_queries=["graph neural networks node classification"],
            arxiv_queries=["all:graph AND all:neural AND all:classification"],
        )

    def _extractor(self, papers):
        return {
            paper_key(item): ClaimExtraction(
                claim=(
                    "Our method uses graph neural networks, outperforms the baseline MLP "
                    "on the benchmark dataset, and improves node classification accuracy."
                ),
                quote=item.abstract,
                locator="abstract",
                provider="test",
            )
            for item in papers
        }

    def _weak_extractor(self, papers):
        return {
            paper_key(item): ClaimExtraction(
                claim="Our method improves accuracy on graph neural networks.",
                quote=item.abstract,
                locator="abstract",
                provider="test",
            )
            for item in papers
        }

    def _registry(self, searcher, claim_extractor=None, deep_reader=None):
        registry = build_registry()  # 其余阶段保持空实现
        registry["LIT"] = LiteratureStage(
            searcher=searcher,
            planner=self._planner,
            claim_extractor=claim_extractor or self._extractor,
            deep_reader=deep_reader,
        )
        registry["PLAN"] = PlanStage()
        return registry

    def _new_run(self, task_yaml: str):
        task = self.root / f"task-{len(list(self.root.glob('task-*.yaml')))}.yaml"
        task.write_text(task_yaml, encoding="utf-8")
        return orchestrator.create_run(task, self.root / "runs-extra")

    def test_supplement_dedupes_and_reaches_plan(self) -> None:
        initial = [make_paper(i) for i in range(3)]
        duplicate = initial[0]
        added = [make_paper(3), make_paper(4)]
        calls = {"count": 0}

        def searcher(query, limit_per_source, sources, timeout, **kwargs):
            calls["count"] += 1
            if calls["count"] == 1:
                return report(initial)
            return report([duplicate, *added])

        events = []
        state = orchestrator.run(
            self.run_dir, registry=self._registry(searcher), on_event=events.append
        )

        self.assertEqual(state["status"], "DONE")
        self.assertEqual(state["supplement_round"], 1)
        self.assertEqual(calls["count"], 2)  # 初筛 + 补充各一次

        evidence = [
            json.loads(line)
            for line in (self.run_dir / "literature" / "evidence.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        candidates = [
            json.loads(line)
            for line in (self.run_dir / "literature" / "candidates.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        self.assertEqual(len(evidence), 5)
        self.assertEqual(len(candidates), 5)
        self.assertEqual(len({row["doi"] for row in candidates}), 5)  # 重复 DOI 被去掉

        self.assertTrue((self.run_dir / "plan" / "plan.md").is_file())
        self.assertTrue((self.run_dir / "plan" / "reading_request.round-1.json").is_file())
        self.assertTrue((self.run_dir / "literature" / "supplement_round_1.json").is_file())
        self.assertFalse((self.run_dir / "plan" / "reading_request.json").exists())

        synthesis = (self.run_dir / "literature" / "synthesis.md").read_text(encoding="utf-8")
        self.assertIn("## Supplement round 1", synthesis)
        self.assertIn("added evidence: 2", synthesis)
        self.assertIn("claim sources (new): test=2", synthesis)

        events_kind = [event.get("type") for event in events]
        self.assertIn("supplement", events_kind)
        self.assertEqual(
            len([h for h in state["history"] if h["event"] == "SUPPLEMENT"]), 1
        )

    def test_limited_exit_when_supplement_adds_nothing(self) -> None:
        initial = [make_paper(i) for i in range(3)]
        calls = {"count": 0}

        def searcher(query, limit_per_source, sources, timeout, **kwargs):
            calls["count"] += 1
            if calls["count"] == 1:
                return report(initial)
            return report([initial[0]])  # 只有重复，没有新增

        state = orchestrator.run(self.run_dir, registry=self._registry(searcher))

        self.assertEqual(state["status"], "DONE")
        self.assertEqual(state["supplement_round"], 1)
        self.assertEqual(calls["count"], 2)  # 只补充一轮，不无限循环

        risks = self.run_dir / "plan" / "risks.md"
        decision = json.loads(
            (self.run_dir / "plan" / "decision.json").read_text(encoding="utf-8")
        )
        self.assertTrue(risks.is_file())
        self.assertEqual(decision["mode"], "engineering_defaults")
        self.assertFalse((self.run_dir / "plan" / "reading_request.json").exists())

    def test_deep_read_request_returns_to_plan(self) -> None:
        run_dir = self._new_run(DEEP_TASK_YAML)
        papers = [make_paper(i) for i in range(6)]
        calls = {"count": 0}

        def searcher(query, limit_per_source, sources, timeout, **kwargs):
            calls["count"] += 1
            return report(papers)

        def deep_reader(paper):
            if paper.doi == "10.1000/0":
                return DeepReadResult(
                    paper_key=f"doi:{paper.doi}",
                    title=paper.title,
                    url=paper.url,
                    status="unavailable",
                    provider="none",
                    error="no full text",
                )
            return DeepReadResult(
                paper_key=f"doi:{paper.doi}",
                title=paper.title,
                url=paper.url,
                status="ok",
                provider="test",
                methods=["message passing"],
                baselines=["MLP"],
                datasets=["benchmark"],
                metrics=["accuracy"],
                experimental_design=["3 seeds"],
            )

        events = []
        state = orchestrator.run(
            run_dir,
            registry=self._registry(
                searcher, claim_extractor=self._weak_extractor, deep_reader=deep_reader
            ),
            on_event=events.append,
        )

        self.assertEqual(state["status"], "DONE")
        self.assertEqual(state["deep_read_round"], 1)
        self.assertEqual(state["supplement_round"], 0)  # 没有走补充检索
        self.assertEqual(calls["count"], 1)  # 只有初筛，没有额外搜索

        index = json.loads(
            (run_dir / "literature" / "deep_read_index.json").read_text(encoding="utf-8")
        )
        statuses = {item["paper_key"]: item["status"] for item in index["items"]}
        self.assertEqual(statuses["doi:10.1000/0"], "unavailable")
        self.assertEqual(statuses["doi:10.1000/1"], "ok")

        decision = json.loads(
            (run_dir / "plan" / "decision.json").read_text(encoding="utf-8")
        )
        self.assertEqual(decision["mode"], "sufficient")
        self.assertTrue(decision["decision_ready"])
        self.assertEqual(len(decision["deep_reads"]), 2)

        plan_text = (run_dir / "plan" / "plan.md").read_text(encoding="utf-8")
        self.assertIn("Deep reads", plan_text)
        self.assertIn("message passing", plan_text)
        self.assertTrue((run_dir / "plan" / "reading_request.deep_read-1.json").is_file())
        self.assertFalse((run_dir / "plan" / "reading_request.json").exists())
        self.assertIn("deep_read", [event.get("type") for event in events])


if __name__ == "__main__":
    unittest.main()
