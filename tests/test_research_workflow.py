"""无模型调用的 Planner→Manager 研究闭环集成测试。"""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scientist_core.contracts.loader import now_iso, read_json, write_json_atomic, write_jsonl_atomic
from scientist_core.research.manager import ExperimentManager
from scientist_core.stages.base import StageContext
from scientist_core.stages.research_plan import ResearchPlanStage, _previous_plan_validation_feedback
from tests.test_research_manager import FakePlanner, FakeSupervisor, manager_state, plan_fixture
from tests.test_research_planner import hypothesis


class FakeChat:
    """测试替身报告一次本地 Planner 生成。"""

    calls = 1

    def __call__(self, messages):
        raise AssertionError("the injected planner returns deterministic objects")


class StubPlanner:
    """依 schema 验证并返回登记的 PaperEvidence 引用。"""

    def __init__(self, _chat):
        self.value = plan_fixture()

    def classify_intent(self, brief):
        return {"mode": "DIRECT_EXPERIMENT", "reason": "The task specifies the KNN scaling comparison."}

    def synthesize_literature(self, brief, evidence, enrichments):
        return self.value["literature_synthesis"]

    def resolve_direct_experiment(self, brief, catalog):
        """为用户明确的 Iris 标准化比较返回登记方法、指标和默认配置。"""
        from scientist_core.research.catalog import model_config

        entry = next(item for item in catalog if item["dataset_ref"] == "sklearn.iris")
        baseline_ref, candidate_ref = "knn.raw", "knn.standardized"
        return {
            "dataset_ref": entry["dataset_ref"], "executor_id": "iris_knn",
            "baseline_method_ref": baseline_ref, "candidate_method_ref": candidate_ref,
            "primary_metric": "accuracy", "secondary_metrics": ["macro_f1"],
            "baseline_config": model_config(baseline_ref), "candidate_config": model_config(candidate_ref),
            "source": {"path": "task.yaml", "field": "question", "text": brief.research_question},
        }

    def frame_innovation_question(self, brief, synthesis, evidence):
        """为兼容 PLAN 测试替身提供带有现有文献来源的研究框架。"""
        refs = list(synthesis.get("evidence_refs", []))
        return {"schema_version": 1, "research_question": brief.research_question,
                "target_setting": brief.domain, "target_phenomenon": brief.research_question,
                "candidate_gaps": [{"gap": "The documented mechanism has an unresolved limitation.",
                                    "evidence_refs": refs}],
                "unknowns": [], "evidence_refs": refs}

    def generate_hypotheses(self, brief, synthesis, evidence, catalog, *, direct_experiment=False,
                            direct_spec=None):
        if not direct_experiment:
            return self.value["hypotheses"]
        hypothesis = dict(self.value["hypotheses"][0])
        hypothesis.update(
            dataset_candidates=[direct_spec["dataset_ref"]],
            baseline_candidates=[direct_spec["baseline_method_ref"]],
            method_candidates=[direct_spec["candidate_method_ref"]],
            metric_candidates=[direct_spec["primary_metric"], *direct_spec["secondary_metrics"]],
            candidate_experiment_id=direct_spec["executor_id"],
        )
        return [hypothesis]

    def recommend_hypothesis(self, hypotheses, synthesis, budget):
        return {"recommended_hypothesis_id": "H1",
                "reason": "Documented citations and the bounded CPU pilot make H1 feasible.",
                "risks": [], "evidence_refs": ["PAPER_A", "PAPER_B"]}


class WorkflowTests(unittest.TestCase):
    """验证全链路交接使用持久化 JSON 文件而不是共享模型记忆。"""

    def test_plan_retry_reads_the_previous_gate_diagnostic(self):
        """恢复或自动重试 PLAN 时，读取上次失败的确定性校验反馈。"""
        with tempfile.TemporaryDirectory(prefix="ai-scientist-plan-retry-") as directory:
            root = Path(directory)
            gates = root / "gates"
            gates.mkdir()
            gate = {
                "stage": "PLAN", "verdict": "FAIL",
                "checks": [{"id": "RESEARCH-PLAN", "ok": False,
                            "detail": "coverage 配方不能测量 prediction_set_coverage"}],
            }
            write_json_atomic(gates / "02_plan.json", gate)
            context = StageContext(root, {}, {"stage": "PLAN"})

            self.assertEqual(
                _previous_plan_validation_feedback(context),
                "RESEARCH-PLAN: coverage 配方不能测量 prediction_set_coverage",
            )

            write_json_atomic(gates / "02_plan.json", {**gate, "verdict": "PASS"})
            self.assertIsNone(_previous_plan_validation_feedback(context))

    def test_full_offline_agent_handoff_reaches_supervised_feasibility(self):
        """LLM stub 只替换科学文本生成，实验由真实本地 Supervisor 交付物替身推进。"""
        with tempfile.TemporaryDirectory(prefix="ai-scientist-workflow-") as directory:
            root = Path(directory)
            task = {
                "question": "On Iris, compare standardized KNN with raw KNN using classification accuracy.",
                "domain": "machine-learning",
                "budget": {
                    "max_llm_calls": 20, "max_tool_calls": 100, "max_wall_minutes": 100,
                    "max_cost_usd": 2, "max_reading_rounds": 0, "max_deep_reads": 0,
                    "max_deep_read_rounds": 0, "max_papers": 5, "max_experiment_cells": 12,
                    "max_retries_per_stage": 1,
                },
                "constraints": {"no_paid_apis": True, "must_use_local_model": False},
            }
            evidence = [
                {"evidence_id": "PAPER_A", "claim": "The standardized classifier improves accuracy."},
                {"evidence_id": "PAPER_B", "claim": "The scale-controlled baseline is an open question."},
            ]
            fields = {
                name: [{"value": value, "quote": f"The manuscript evaluates {value} under the same fixed protocol.",
                        "locator": "section:Experiments", "evidence_level": "FULLTEXT_QUOTED"}]
                for name, value in {
                    "methods": "KNN", "baselines": "Raw KNN", "datasets": "Iris",
                        "metrics": "Accuracy",
                }.items()
            }
            enrichments = [{
                "paper_id": paper, "title": "A full-text paper", "source_url": "https://example.org/paper",
                "fulltext_status": "ok", "extraction_status": "FULLTEXT_EXTRACTED",
                "fields": {**fields, "experimental_design": [], "reported_results": [], "limitations": []},
                "unknown_fields": ["experimental_design", "reported_results", "limitations"],
            } for paper in ("PAPER_A", "PAPER_B")]
            literature = root / "literature"
            literature.mkdir()
            write_jsonl_atomic(literature / "evidence.jsonl", evidence)
            write_jsonl_atomic(literature / "paper_evidence.jsonl", enrichments)
            write_json_atomic(root / "state.json", {
                **manager_state(), "run_id": "2026-11-30-001",
            })
            task_path = root / "task.yaml"
            import yaml
            task_path.write_text(yaml.safe_dump(task, allow_unicode=True), encoding="utf-8")
            plan_dir = root / "plan"
            plan_dir.mkdir()
            write_json_atomic(literature / "query_plan.json", {"keywords": [], "query_en": task["question"]})
            stage_ctx = StageContext(run_dir=root, task=task,
                                     state={**manager_state(), "run_id": "2026-11-30-001"})

            with patch("scientist_core.stages.research_plan.ResearchChat", return_value=FakeChat()), \
                 patch("scientist_core.stages.research_plan.ResearchPlanner", StubPlanner):
                gate = ResearchPlanStage().run(stage_ctx)
                self.assertTrue(gate.checks[0].ok, gate.checks[0].detail)
                self.assertEqual(
                    read_json(root / "plan" / "research_plan.v1.json")["claim_contract"],
                    "REQUIRED",
                )
                self.assertFalse((plan_dir / "idea_pool.jsonl").exists())
                spec = read_json(plan_dir / "user_experiment_spec.json")
                self.assertEqual(spec["research_question"], task["question"])
                self.assertEqual(len(read_json(plan_dir / "research_plan.v1.json")["hypotheses"]), 1)

            manager = ExperimentManager(
                root, stage_ctx.state, task, FakePlanner(), FakeSupervisor(),
            )
            tree = manager.run()
            self.assertEqual(tree["status"], "FEASIBILITY_COMPLETE")
            self.assertTrue((root / "research/feasibility.md").is_file())
            self.assertEqual([item["event"] for item in tree["events"] if item["event"] in {
                "RESEARCH_INITIALIZED", "HYPOTHESIS_ACTIVATED", "EXPERIMENT_RESERVED", "RUN_VERIFIED",
            }].count("RUN_VERIFIED"), 2)


if __name__ == "__main__":
    unittest.main()
