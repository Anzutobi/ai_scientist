"""研究对象 schema 与跨引用检查测试。"""
from __future__ import annotations

from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scientist_core.contracts.loader import ContractError, validate_artifact


class ResearchSchemaTests(unittest.TestCase):
    """确保新契约可离线加载，包含嵌套假设 schema 和格式校验。"""

    def test_research_plan_accepts_two_structural_hypotheses(self):
        """ResearchPlan 内嵌假设对象，无网络 schema 解析依赖。"""
        risk = {"score": .5, "reason": "The dataset is small."}
        h = {
            "hypothesis_id": "H1", "claim": "Standardization changes KNN accuracy on Iris.",
            "mechanism": "Different feature scales change Euclidean neighbor distances.",
            "novelty_gap": "The supplied literature evidence did not separate scale from distance weighting.",
            "related_evidence_ids": ["PAPER_1", "PAPER_2"], "predictions": ["The paired delta differs by more than the preregistered threshold."],
            "falsification_criteria": ["The independent held-out set fails the threshold."],
            "confounders": ["Small sample size"], "dataset_candidates": ["sklearn.iris"],
            "baseline_candidates": ["knn.raw"], "method_candidates": ["knn.standardized"],
            "metric_candidates": ["accuracy"], "expected_cost": {"wall_minutes": 2, "api_cost_usd": .05},
            "feasibility": risk, "performance_value": risk, "discovery_value": risk,
            "candidate_experiment_id": "iris_knn",
        }
        validate_artifact("research_plan", {
            "schema_version": 1, "research_id": "2026-11-30-001",
            "research_question": "Does scaling change classifier accuracy?", "literature_synthesis": {
                "summary": "The literature has two contradictory result summaries.",
                "research_gaps": [], "existing_methods": [], "existing_baselines": [],
                "datasets": [], "metrics": [], "conflicts": [], "unknowns": [],
                "evidence_refs": ["PAPER_1", "PAPER_2"],
            }, "hypotheses": [h, {**h, "hypothesis_id": "H2"}],
            "created_at": "2026-11-30T12:00:00Z",
        })

    def test_experiment_schema_accepts_task_specific_effect_and_requires_conditions(self):
        """实验需要预登记条件，原生单位的可选效果阈值可以大于一。"""
        item = {
            "schema_version": 1, "experiment_id": "EXP001-H1", "hypothesis_id": "H1",
            "experiment_kind": "PILOT", "research_question": "Does scaling change Iris accuracy?",
            "executor_id": "iris_knn", "dataset_ref": "sklearn.iris", "split_ref": "stratified-holdout-v1",
            "baseline_ref": "knn.raw", "method_ref": "knn.standardized",
            "evaluator_ref": "builtin.classification.v1", "primary_metric": "accuracy",
            "secondary_metrics": ["macro_f1"], "min_effect": .02, "seeds": [42],
            "resource_budget": {"max_wall_seconds": 120, "max_evaluator_calls": 2},
            "controls": {"same_data_split": True, "paired_seed": True},
            "promotion_conditions": ["Accuracy exceeds a preregistered threshold."],
            "stop_conditions": ["Stop after budget exhaustion."], "source_plan_version": "RP_v1",
        }
        validate_artifact("experiment", item)
        validate_artifact("experiment", {**item, "min_effect": 2.5})
        item.pop("promotion_conditions")
        with self.assertRaises(ContractError):
            validate_artifact("experiment", item)


if __name__ == "__main__":
    unittest.main()
