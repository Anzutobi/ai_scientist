# -*- coding: utf-8 -*-
"""技能加载器：frontmatter、阶段映射、注入到 LLM system prompt。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scientist_core.capabilities.claim_extraction import extract_claims  # noqa: E402
from scientist_core.capabilities.deep_read import deep_read  # noqa: E402
from scientist_core.capabilities.query_planner import plan_query  # noqa: E402
from scientist_core.capabilities.search import Paper  # noqa: E402
from scientist_core.capabilities.skills import (  # noqa: E402
    list_skills,
    load_skill,
    skill_context,
    skill_for_stage,
    skills_dir,
)

HTML = (
    "<html><body><h2>3 Method</h2><p>We use message passing over the graph.</p>"
    "<h2>4 Experimental Setup</h2><p>We compare GNN with MLP on the benchmark "
    "dataset using three seeds and an ablation on depth.</p></body></html>"
)


def make_paper() -> Paper:
    return Paper(
        title="A paper",
        authors=("A. Author",),
        year=2024,
        doi="10.1000/x",
        url="https://example.org/paper",
        abstract="We study graph neural networks.",
        venue="Journal",
        source="openalex",
        html_url="https://example.org/paper.html",
    )


class SkillLoaderTest(unittest.TestCase):
    def test_skills_directory_and_list(self) -> None:
        root = skills_dir()
        self.assertIsNotNone(root)
        names = {skill.name for skill in list_skills()}
        self.assertIn("literature-review", names)
        self.assertIn("experiment-design", names)
        self.assertIn("memory-curation", names)

    def test_load_skill_frontmatter(self) -> None:
        skill = load_skill("literature-review")
        self.assertIsNotNone(skill)
        self.assertEqual(skill.name, "literature-review")
        self.assertTrue(skill.description)
        self.assertIn("Literature Review", skill.body)

    def test_stage_mapping(self) -> None:
        self.assertEqual(skill_for_stage("LIT").name, "literature-review")
        self.assertEqual(skill_for_stage("PLAN").name, "experiment-design")
        self.assertIsNone(skill_for_stage("UNKNOWN"))
        text = skill_context("LIT", 200)
        self.assertIn("Loaded skill: literature-review", text)

    def test_planner_receives_lit_skill(self) -> None:
        captured = {}

        def chat(messages):
            captured["system"] = messages[0]["content"]
            return {
                "query_en": "graph neural networks",
                "keywords": ["graph neural networks"],
                "openalex_queries": ["graph neural networks"],
                "arxiv_queries": ["all:graph AND all:neural"],
            }

        plan_query("graph neural networks", planner="llm", chat=chat)
        self.assertIn("Loaded skill: literature-review", captured["system"])

    def test_claim_extraction_receives_lit_skill(self) -> None:
        captured = {}

        def chat(messages):
            captured["system"] = messages[0]["content"]
            return {"claims": [{"id": "p1", "claim": "Graph neural networks help."}]}

        extract_claims([make_paper()], use_llm=True, chat=chat)
        self.assertIn("Loaded skill: literature-review", captured["system"])

    def test_deep_read_receives_plan_skill(self) -> None:
        captured = {}

        def chat(messages):
            captured["system"] = messages[0]["content"]
            return {"methods": ["message passing"], "experimental_design": ["ablation"]}

        result = deep_read(
            make_paper(),
            use_llm=True,
            chat=chat,
            fetch_text=lambda url, timeout: HTML,
        )
        self.assertEqual(result.status, "ok")
        self.assertIn("Loaded skill: experiment-design", captured["system"])


if __name__ == "__main__":
    unittest.main()
