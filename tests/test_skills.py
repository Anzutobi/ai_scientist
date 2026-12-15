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
    resolve_skills,
    skill_context,
    skill_context_for,
    skill_for_stage,
    skills_dir,
)
from scientist_core.contracts.loader import ContractError  # noqa: E402
from scientist_core.research.models import ResearchBrief  # noqa: E402
from scientist_core.research.planner import ResearchPlanner  # noqa: E402
from scientist_core.research.protocol_management import ProtocolManagement  # noqa: E402
from tempfile import TemporaryDirectory  # noqa: E402
from unittest.mock import patch  # noqa: E402


class _StopPrompt(Exception):
    """测试用：捕获 system prompt 后立即停止，避免真正调用模型。"""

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
        self.assertIn("machine-learning-experiment-design", names)
        self.assertIn("paper-method-extraction", names)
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

    def test_deep_read_receives_method_extraction_skill(self) -> None:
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
        self.assertIn("Loaded skill: paper-method-extraction", captured["system"])
        self.assertNotIn("Loaded skill: experiment-design", captured["system"])

    def test_plan_loads_generic_and_machine_learning_skills(self) -> None:
        """PLAN 同时加载通用实验设计与匹配的机器学习领域 Skill。"""
        brief = ResearchBrief("How to improve imbalanced tabular classification?",
                              "machine-learning", {"max_wall_minutes": 10, "max_cost_usd": 1}, {})
        names = {skill.name for skill in resolve_skills("PLAN", brief, purpose="hypothesis")}
        self.assertIn("experiment-design", names)
        self.assertIn("machine-learning-experiment-design", names)
        self.assertNotIn("experiment-execution", names)
        text = skill_context_for("PLAN", brief, purpose="hypothesis")
        self.assertIn("Loaded skill: experiment-design", text)
        self.assertIn("Loaded skill: machine-learning-experiment-design", text)

    def test_unknown_domain_does_not_load_ml_skill(self) -> None:
        """领域不匹配时不加载其他领域指导，但通用科研 Skill 仍可用。"""
        brief = ResearchBrief("How to improve imbalanced classification?",
                              "bioinformatics", {"max_wall_minutes": 10, "max_cost_usd": 1}, {})
        names = {skill.name for skill in resolve_skills("PLAN", brief, purpose="hypothesis")}
        self.assertIn("experiment-design", names)
        self.assertNotIn("machine-learning-experiment-design", names)

    def test_old_frontmatter_still_works(self) -> None:
        """没有新元数据的旧 Skill 仍按阶段映射兼容加载。"""
        self.assertEqual(skill_for_stage("LIT").name, "literature-review")
        self.assertEqual(skill_for_stage("WRITE").name, "paper-writing")
        self.assertIsNotNone(load_skill("memory-curation").body)

    def test_skill_budget_preserves_priority_sections(self) -> None:
        """字符预算不能退化成只保留开头的截断。"""
        brief = ResearchBrief("How to improve imbalanced classification?",
                              "machine-learning", {"max_wall_minutes": 10, "max_cost_usd": 1}, {})
        text = skill_context_for("PLAN", brief, purpose="hypothesis", max_chars=600)
        self.assertLessEqual(len(text), 600)
        self.assertTrue("反模式" in text or "超出字符预算" in text)

    def test_deep_read_skill_has_no_legacy_protocol_outputs(self) -> None:
        """通用实验设计 Skill 对齐当前工作流，不再要求旧 protocol.json/plan.sha1。"""
        body = load_skill("experiment-design").body
        self.assertNotIn("protocol.json", body)
        self.assertNotIn("plan.sha1", body)

    def test_hypothesis_generation_receives_dynamic_skills(self) -> None:
        """generate_hypotheses 的 system prompt 必须包含通用与领域 Skill。"""
        captured = {}

        def fake_ask(system_prompt, payload):
            captured["system"] = system_prompt
            raise _StopPrompt()

        brief = ResearchBrief("How to improve imbalanced tabular classification?",
                              "machine-learning", {"max_wall_minutes": 10, "max_cost_usd": 1}, {})
        planner = ResearchPlanner(chat_json=lambda messages: {})
        with patch.object(planner, "_ask", side_effect=fake_ask):
            with self.assertRaises(_StopPrompt):
                planner.generate_hypotheses(brief, {}, [], [])
        self.assertIn("Loaded skill: experiment-design", captured["system"])
        self.assertIn("Loaded skill: machine-learning-experiment-design", captured["system"])

    def test_pilot_design_receives_dynamic_skills(self) -> None:
        """design_pilot 的 system prompt 包含实验设计、领域与预实验 Skill。"""
        captured = {}

        def fake_ask(system_prompt, payload):
            captured["system"] = system_prompt
            raise _StopPrompt()

        brief = ResearchBrief("How to improve imbalanced tabular classification?",
                              "machine-learning", {"max_wall_minutes": 10, "max_cost_usd": 1}, {})
        planner = ResearchPlanner(chat_json=lambda messages: {})
        hypothesis = {"hypothesis_id": "H1", "claim": "A candidate improves accuracy.",
                      "metric_candidates": ["accuracy"], "baseline_candidates": ["lr"],
                      "method_candidates": ["candidate"], "dataset_candidates": ["sklearn.iris"]}
        with patch.object(planner, "_ask", side_effect=fake_ask):
            with self.assertRaises(_StopPrompt):
                planner.design_pilot(brief, hypothesis, "research-001", [], "EXP001-H1", "PILOT")
        self.assertIn("Loaded skill: experiment-design", captured["system"])
        self.assertIn("Loaded skill: machine-learning-experiment-design", captured["system"])
        self.assertIn("Loaded skill: pilot-experiment", captured["system"])

    def test_protocol_review_receives_dynamic_skills(self) -> None:
        """独立实验审稿加载同样的通用与领域知识。"""
        captured = {}
        with TemporaryDirectory() as temporary:
            task = {"question": "How to improve imbalanced tabular classification?",
                    "domain": "machine-learning", "background": "", "constraints": [],
                    "budget": {"max_wall_minutes": 10, "max_cost_usd": 1}}
            protocol = ProtocolManagement(Path(temporary), {}, task, lambda messages: {}, "fixture")

            def fake_ask(payload, system_prompt=""):
                captured["system"] = system_prompt
                raise _StopPrompt()

            with patch.object(protocol, "_ask", side_effect=fake_ask):
                with self.assertRaises(_StopPrompt):
                    protocol._review("experiment", {"experiment_kind": "PILOT"}, {}, [], [], {})
        self.assertIn("Loaded skill: experiment-design", captured["system"])
        self.assertIn("Loaded skill: machine-learning-experiment-design", captured["system"])
        self.assertIn("Loaded skill: pilot-experiment", captured["system"])


if __name__ == "__main__":
    unittest.main()
