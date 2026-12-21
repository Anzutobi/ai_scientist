"""Research Planner 的结构化结果、证据边界与调用预算测试。"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import json
import sys
from pathlib import Path
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scientist_core.contracts.loader import ContractError, validate_artifact
from scientist_core.research.models import ResearchBrief
from scientist_core.research.planner import (
    PlannerError, ResearchPlanner, _include_reporting_metrics, _normalize_import_packages,
)


def hypothesis(identifier: str = "H1") -> dict:
    """构造测试用的完整结构化假设。"""
    return {
        "hypothesis_id": identifier,
        "claim": "Feature standardization improves nearest-neighbor accuracy.",
        "mechanism": "Scaling features prevents large units dominating Euclidean distance.",
        "novelty_gap": "Existing results leave the preprocessing contribution uncertain.",
        "related_evidence_ids": ["EV_001", "EV_002"],
        "predictions": ["The paired accuracy improvement will exceed the preregistered threshold."],
        "falsification_criteria": ["Confirmation accuracy change stays below the registered threshold."],
        "confounders": ["Seed variability"],
        "dataset_candidates": ["sklearn.iris"],
        "baseline_candidates": ["knn.raw"],
        "method_candidates": ["knn.standardized"],
        "metric_candidates": ["accuracy", "macro_f1"],
        "scientific_claims": [{
            "claim_id": "C1", "statement": "Feature standardization improves nearest-neighbor accuracy.",
            "metric": "accuracy", "direction": "maximize", "required_stage": "CONFIRMATION",
            "role": "primary", "minimum_effect": 0.01,
        }],
        "expected_cost": {"wall_minutes": 1.0, "api_cost_usd": 0.05},
        "feasibility": {"score": 0.8, "reason": "Available CPU and data."},
        "performance_value": {"score": 0.4, "reason": "A measurable accuracy outcome."},
        "discovery_value": {"score": 0.7, "reason": "Tests a controlled preprocessing factor."},
        "candidate_experiment_id": "iris_knn",
    }


def optimization_cards(reference="EV_001") -> list[dict]:
    """构造三个各有独立机制的优化方向。"""
    cards = [
        ("H1", "少数类漏判拉低不平衡数据上的整体分类质量。",
         "根据训练折中的类别频数对损失加权，减少少数类训练偏差。",
         "使用相同分类器比较类别加权与常规训练，保持留出划分一致。",
         "类别加权将提升留出数据上的少数类召回率。",
         "留出数据上的少数类召回率没有稳定提高。", "需要标签和足量少数类样本。", "CPU 支持按类加权"),
        ("H2", "特征尺度差异干扰小样本分类模型的泛化。",
         "在训练折内标准化特征，减少尺度差异对逻辑回归正则化的影响。",
         "比较未标准化和标准化的逻辑回归，沿用相同数据划分。",
         "标准化后在独立留出数据上的宏平均 F1 将提高。",
         "配对确认显示宏平均 F1 的改善低于预登记阈值。", "需要多尺度的有标签表格数据。", "单机 CPU"),
        ("H3", "小样本下直接监督训练难以学到通用表示。",
         "使用大规模无标签数据预训练编码器，再从少量标签学习分类。",
         "比较从头训练与预训练微调，沿用相同下游数据划分。",
         "预训练方案在独立留出数据上的分类质量将提高。",
         "预训练方案未提高独立留出数据上的分类质量。", "需要大规模无标签语料及标签。", "多个 GPU"),
    ]
    return [{
        "hypothesis_id": identifier, "research_problem": problem, "proposed_mechanism": mechanism,
        "approach_outline": outline, "prediction": prediction, "falsification": falsification,
        "data_requirements": data, "execution_requirements": [resource],
        "evidence_refs": [reference] if identifier == "H2" else [],
    } for identifier, problem, mechanism, outline, prediction, falsification, data, resource in cards]


def optimization_review(*, reference="EV_001", blocked=False) -> dict:
    """模拟 Reviewer 逐一评议，条件候选具有更高估计收益。"""
    assessments = []
    for identifier, status, reason, probability, value in (
        ("H1", "CONDITIONAL", "需核对少数类是否有足够的留出样本。", 0.90, 0.95),
        ("H2", "FEASIBLE", "现有表格数据和 CPU 能力支持标准化对比。", 0.75, 0.82),
        ("H3", "INFEASIBLE", "预算无法承担多 GPU 预训练。", None, None),
    ):
        if blocked:
            status, reason, probability, value = "INFEASIBLE", "当前数据缺少所需标签。", None, None
        assessments.append({
            "hypothesis_id": identifier, "feasibility_status": status, "feasibility_reason": reason,
            "blocking_issues": [reason] if status == "INFEASIBLE" else [],
            "success_probability": probability, "performance_value": value,
            "cost_level": "LOW" if identifier == "H2" else "HIGH",
            "risks": ["实际改善幅度有待核验。"] if status != "INFEASIBLE" else [],
        })
    return {
        "status": "NO_FEASIBLE_IDEA" if blocked else "SELECTED",
        "recommended_hypothesis_id": None if blocked else "H2",
        "reason": "当前数据和预算内没有可行方向。" if blocked else "现有数据和 CPU 可直接验证 H2。",
        "risks": [], "evidence_refs": [] if blocked else [reference], "idea_assessments": assessments,
    }


def optimization_expansion(idea: dict) -> dict:
    """构造能交给 Manager 的登记执行器假设。"""
    result = hypothesis(idea["hypothesis_id"])
    result.update(
        candidate_experiment_id="sklearn.wine.v1", dataset_candidates=["sklearn.wine"],
        baseline_candidates=["classification.logistic"], method_candidates=["classification.scaled_logistic"],
        metric_candidates=["macro_f1"], claim="标准化逻辑回归的配对宏平均 F1 改善至少为 0.01。",
        research_question=idea["research_problem"], mechanism=idea["proposed_mechanism"],
        predictions=[idea["prediction"]], falsification_criteria=[idea["falsification"]],
        related_evidence_ids=idea["evidence_refs"],
    )
    result["scientific_claims"][0].update(metric="macro_f1", statement=result["claim"])
    return result


class IdeaCardTests(unittest.TestCase):
    """验证优化规划的实际生成、初审和单候选展开契约。"""

    def setUp(self):
        from scientist_core.research.catalog import CATALOG

        self.brief = ResearchBrief("提高小样本表格分类的表现。", "machine-learning",
                                   {"max_wall_minutes": 20}, {})
        self.synthesis = {"summary": "Comparison of supervised approaches."}
        self.evidence = [{"evidence_id": "EV_001", "paper_id": "paper-1"}]
        self.catalog = CATALOG
        self.ideas = optimization_cards()

    def generate(self, ideas):
        """通过生成入口执行同生产环境相同的候选校验。"""
        planner = ResearchPlanner(lambda _: {"ideas": ideas})
        return planner.generate_idea_cards(self.brief, self.synthesis, self.evidence, self.catalog)

    def review(self, result):
        """通过独立模型调用走可行性门禁。"""
        planner = ResearchPlanner(lambda _: result)
        return planner.review_idea_cards(self.brief, self.synthesis, self.evidence, self.catalog, self.ideas)

    def test_generate_valid_cards_with_evidence_or_paper_id(self):
        self.ideas[1]["evidence_refs"] = ["EV_001", "paper-1"]
        self.assertEqual(self.generate(self.ideas), self.ideas)

    def test_generation_rejects_invalid_inflated_or_repeated_cards(self):
        for field, value in (("hypothesis_id", "H1"), ("evidence_refs", ["unknown"]),
                             ("generated_plan", {}), ("scientific_claims", []),
                             ("proposed_mechanism", self.ideas[0]["proposed_mechanism"] + "。"),
                             ("proposed_mechanism", self.ideas[0]["proposed_mechanism"] + "执行")):
            with self.subTest(field=field, value=value):
                ideas = deepcopy(self.ideas)
                ideas[1][field] = value
                with self.assertRaises(ContractError):
                    self.generate(ideas)
        for ideas in (self.ideas[:1], [self.ideas[0], {"hypothesis_id": "H2"}]):
            with self.assertRaises(ContractError):
                self.generate(ideas)

    def test_reviewer_prefers_feasibility_and_allows_unblocked_conditional(self):
        review = optimization_review()
        self.assertEqual(self.review(review)["recommended_hypothesis_id"], "H2")
        review["idea_assessments"][1]["feasibility_status"] = "CONDITIONAL"
        review["recommended_hypothesis_id"] = "H1"
        self.assertEqual(self.review(review)["recommended_hypothesis_id"], "H1")
        self.assertEqual(self.review(optimization_review(blocked=True))["status"], "NO_FEASIBLE_IDEA")

    def test_reviewer_rejects_invalid_recommendations_and_assessments(self):
        for identifier in ("H1", "H3", "H4"):
            with self.subTest(recommendation=identifier), self.assertRaises(ContractError):
                self.review({**optimization_review(), "recommended_hypothesis_id": identifier})
        for field, value in (("hypothesis_id", "H2"), ("blocking_issues", ["没有标签"]),
                             ("feasibility_status", "UNKNOWN"), ("success_probability", float("nan")),
                             ("success_probability", -0.1), ("performance_value", 1.1),
                             ("cost_level", None)):
            with self.subTest(field=field, value=value), self.assertRaises(ContractError):
                review = optimization_review()
                review["idea_assessments"][0][field] = value
                self.review(review)
        for review in (optimization_review(), optimization_review(blocked=True)):
            with self.subTest(review=review["status"]), self.assertRaises(ContractError):
                review["idea_assessments"].pop()
                self.review(review)
        review = optimization_review(blocked=True)
        with self.assertRaises(ContractError):
            self.review({**review, "status": "SELECTED", "recommended_hypothesis_id": "H2"})

    def test_expansion_reuses_hypothesis_and_claim_validation(self):
        selected = self.ideas[1]
        complete = optimization_expansion(selected)

        def expand(candidates):
            planner = ResearchPlanner(lambda _: {"hypotheses": deepcopy(candidates)})
            return planner.expand_selected_idea(self.brief, self.synthesis, self.evidence, self.catalog,
                                                selected_idea=selected)

        result = expand([complete])
        self.assertEqual(result, complete)
        validate_artifact("hypothesis", result)
        invalid_fields = [
            ("hypothesis_id", "H1"), ("research_question", "改成另一个研究问题，偏离已选方向。"),
            ("mechanism", self.ideas[0]["proposed_mechanism"]),
            ("falsification_criteria", [self.ideas[0]["falsification"]]), ("related_evidence_ids", ["paper-1"]),
            ("candidate_experiment_id", "not.registered"), ("scientific_claims", []), ("metric_candidates", []),
        ]
        for field, value in invalid_fields:
            with self.subTest(field=field), self.assertRaises(PlannerError):
                expand([{**complete, field: value}])
        with self.assertRaisesRegex(PlannerError, "唯一一份完整假设"):
            expand([complete, optimization_expansion(self.ideas[0])])

    def test_expansion_accepts_semantic_prediction_repair(self):
        """验证模型语义审查拒绝反转预测，允许保留原义的拆分与改写。"""
        selected = self.ideas[1]
        selected["prediction"] = "标准化后，独立留出数据的宏平均 F1 将升高，并且跨划分波动会减小。"
        reversed_prediction = ["标准化将使独立留出集上的宏平均 F1 下降。"]
        equivalent_predictions = [
            "使用标准化的方案在独立留出集上取得更高的宏平均 F1。",
            "标准化方案在重复划分之间的表现波动更小。",
        ]
        drafts = iter([reversed_prediction, equivalent_predictions])
        reviewed = []

        def respond(messages):
            payload = json.loads(messages[-1]["content"])
            if "hypothesis_fidelity_review" in payload:
                predictions = payload["hypothesis_fidelity_review"]["predictions"]
                self.assertEqual(payload["selected_idea"]["prediction"], selected["prediction"])
                reviewed.append(predictions)
                if predictions == reversed_prediction:
                    return {"faithful": False, "field_path": "predictions", "reason": "宏平均 F1 的方向反转。"}
                return {"faithful": True, "reason": "两个预期均已保留。"}
            if reviewed:
                self.assertIn("方向反转", payload["format_feedback"])
                self.assertEqual(payload["validation_field_path"], "predictions")
            return {"hypotheses": [{**optimization_expansion(selected), "predictions": next(drafts)}]}

        result = ResearchPlanner(respond).expand_selected_idea(
            self.brief, self.synthesis, self.evidence, self.catalog, selected_idea=selected,
        )
        self.assertEqual(reviewed, [reversed_prediction, equivalent_predictions])
        self.assertEqual(result["predictions"], equivalent_predictions)
        ResearchPlanner.validate_idea_expansion([result], selected)

    def test_innovation_card_screen_blocks_unknown_evidence_and_duplicate_mechanisms(self):
        """初筛的程序校验只拦截有问题的卡片，保留综合分更高的有效候选。"""
        ideas = optimization_cards()
        for idea in ideas:
            idea["evidence_refs"] = ["EV_001"]
        ideas[0]["evidence_refs"].append("unknown-reference")
        ideas[2]["proposed_mechanism"] = ideas[1]["proposed_mechanism"] + "。"
        assessment = {"assessments": [
            {"hypothesis_id": idea["hypothesis_id"], "decision": "ELIGIBLE", "score": score,
             "reason": "可执行性和预期信息价值已初步评估。"}
            for idea, score in zip(ideas, (0.95, 0.9, 0.7))
        ]}
        frame = {"candidate_gaps": [{"evidence_refs": ["EV_001"]}]}
        planner = ResearchPlanner(lambda _: assessment)
        screen = planner.screen_innovation_cards(self.brief, self.synthesis, self.evidence, ideas,
                                                innovation_frame=frame)
        self.assertEqual([row["decision"] for row in screen["assessments"]], ["BLOCKED", "ELIGIBLE", "BLOCKED"])


def forecasting_hypothesis(
    identifier: str, *, recipe: str = "mean_formula", construct: str = "prediction_set_coverage",
    check_count: int = 2,
) -> dict:
    """构造用于验证回归指标与创新终点契约的候选。"""
    item = hypothesis(identifier)
    metric_name = "coverage" if recipe == "mean_formula" else "mae"
    metric = {"recipe": recipe, "direction": "maximize" if recipe == "mean_formula" else "minimize"}
    if recipe == "mean_formula":
        metric["formula"] = "abs(pred - target)"
        metric["checks"] = [
            {"targets": [1], "predictions": [1], "expected": 0},
            {"targets": [1], "predictions": [0], "expected": 1},
        ][:check_count]
    item.update(
        claim="A rolling forecast adaptation improves short-horizon prediction stability.",
        candidate_experiment_id="python.generated.v1",
        dataset_candidates=["demo.timeseries"],
        baseline_candidates=["naive_forecast"],
        method_candidates=["rolling_mean_forecast"],
        metric_candidates=[metric_name],
        scientific_claims=[{
            "claim_id": "C1", "statement": "A rolling forecast adaptation improves short-horizon prediction stability.",
            "metric": metric_name, "direction": metric["direction"], "required_stage": "CONFIRMATION",
            "role": "primary", "minimum_effect": 0.01,
        }],
        generated_plan={
            "task_type": "regression",
            "dataset": {"ref": "demo.timeseries", "source": "discover:public", "format": "csv", "target": "value"},
            "metrics": {metric_name: metric},
        },
        primary_endpoint={
            "construct": construct, "metric": metric_name, "direction": metric["direction"],
            "measurement": "Average error over chronological forecast windows.",
        },
    )
    return item


class PlannerTests(unittest.TestCase):
    """测试 Planner 的来源约束、实验 Schema 和共享调用器。"""

    def brief(self):
        return ResearchBrief("Does scaling improve classifier accuracy?", "machine-learning",
                             {"max_wall_minutes": 20}, {})

    def test_missingness_audit_receives_task_design_and_preserves_verdict(self):
        """审核者区分模拟缺失与自然缺失，并可拒绝不符合研究要求的数据。"""
        import json
        brief = ResearchBrief.from_task({"question": "缺失值研究", "background": "对完整数据模拟缺失"})
        def review(messages):
            payload = json.loads(messages[-1]["content"])
            self.assertEqual(payload["task_background"], brief.background)
            self.assertEqual(payload["quality_statistics"], {"missing": 0})
            self.assertIn("受控注入", messages[0]["content"])
            return {"verdict": "UNSUITABLE", "reason": "本数据没有方案要求的分组字段"}
        result = ResearchPlanner(review).assess_innovation_dataset(brief, {}, {"missing": 0}, {})
        self.assertEqual(result["verdict"], "UNSUITABLE")

    def test_distribution_name_is_normalized_to_python_import_name(self):
        """把模型常写的 scikit-learn 发行名转换为 Worker 可验证的 sklearn 导入名。"""
        self.assertEqual(_normalize_import_packages(["scikit-learn", "numpy", "sklearn"]),
                         ["sklearn", "numpy"])
        self.assertEqual(_normalize_import_packages(["imbalanced-learn"]), ["imblearn"])
        self.assertEqual(_normalize_import_packages(["sentence-transformers"]), ["sentence_transformers"])
        self.assertEqual(_normalize_import_packages(["beautifulsoup4", "PyYAML"]), ["bs4", "yaml"])
        self.assertEqual(_normalize_import_packages(["sklearn.experimental", "sklearn.impute"]), ["sklearn"])

    def test_supported_recipes_follow_task_type_and_label_availability(self):
        """Planner 与评价器共用同一份配方白名单，避免把不兼容指标带进计划。"""
        from scientist_core.research.generated_evaluator import supported_recipes

        self.assertIn("accuracy", supported_recipes("classification"))
        self.assertNotIn("accuracy", supported_recipes("regression"))
        self.assertIn("mae", supported_recipes("regression"))
        self.assertIn("silhouette", supported_recipes("clustering", has_targets=False))
        self.assertNotIn("ari", supported_recipes("clustering", has_targets=False))
        self.assertIn("ari", supported_recipes("clustering", has_targets=True))

    def test_planner_rejects_metric_recipe_incompatible_with_task_type(self):
        """回归任务声明 accuracy 时在 PLAN 阶段快速失败，而不是拖到协议评审。"""
        idea = forecasting_hypothesis("H1")
        idea["generated_plan"]["metrics"] = {"accuracy": {"recipe": "accuracy", "direction": "maximize"}}
        idea["metric_candidates"] = ["accuracy"]
        with self.assertRaisesRegex(PlannerError, "不兼容"):
            ResearchPlanner._validate_hypothesis(idea, {"EV_001", "EV_002"}, self.brief())

    def test_builtin_lifecycle_typo_keeps_primary_and_guardrails(self):
        """复现 WDBC 和 Wine 草案的内置指标误分类。"""
        for dataset in ("sklearn.breast_cancer", "sklearn.wine"):
            with self.subTest(dataset=dataset):
                idea = hypothesis()
                metrics = ["accuracy", "balanced_accuracy", "macro_f1"]
                idea.update(candidate_experiment_id="python.generated.v1", metric_candidates=metrics,
                            dataset_candidates=[dataset])
                idea["primary_endpoint"] = {"construct": "classification_performance", "metric": "accuracy",
                                            "direction": "maximize", "measurement": "Paired test accuracy."}
                for index, name in enumerate(metrics[1:], 2):
                    idea["scientific_claims"].append({
                        "claim_id": f"C{index}", "metric": name, "direction": "maximize",
                        "statement": f"Standardization preserves {name} across the held-out pairs.",
                        "role": "guardrail", "required_stage": "CONFIRMATION", "minimum_effect": -0.02,
                    })
                idea["generated_plan"] = {"task_type": "classification",
                    "dataset": {"ref": dataset, "source": f"builtin:{dataset}", "format": "csv", "target": "target"},
                    "metrics": {name: {"recipe": "lifecycle", "definition_version": "1.0.0",
                                       "construct": "classification_performance", "direction": "maximize"}
                                for name in metrics}}
                claims = idea["scientific_claims"].copy()
                endpoint = idea["primary_endpoint"].copy()
                result = ResearchPlanner._validate_hypothesis(idea, {"EV_001", "EV_002"}, self.brief(), True)
                self.assertEqual(result["scientific_claims"], claims)
                self.assertEqual(result["primary_endpoint"], endpoint)
                self.assertEqual(result["metric_candidates"], metrics)
                self.assertEqual(result["generated_plan"]["metrics"],
                                 {name: {"recipe": name, "direction": "maximize"} for name in metrics})

    def test_builtin_definition_conflict_requires_independent_metric_id(self):
        """内置名称不能通过新 Proposal 重新占用。"""
        idea = hypothesis()
        idea["metric_definition_proposals"] = [{"metric_id": "accuracy"}]
        with self.assertRaisesRegex(PlannerError, "独立 metric_id") as caught:
            ResearchPlanner._validate_hypothesis(idea, {"EV_001", "EV_002"}, self.brief())
        self.assertEqual(caught.exception.field_path, "metric_definition_proposals")

    def test_metric_need_blocks_automatic_builtin_recipe_replacement(self):
        """同一指标的 Claim 已登记现有测量不足时，明确退回给 Planner。"""
        idea = hypothesis()
        idea["generated_plan"] = {"metrics": {"accuracy": {"recipe": "lifecycle"}}}
        idea["metric_needs"] = [{
            "need_id": "group_agreement", "related_claim_ids": ["C1"],
            "construct": "classification_performance", "needed_measurement": "Worst-group agreement.",
            "why_existing_insufficient": "Pooled accuracy hides shifts in the smallest group.",
            "required_observations": ["group labels"], "required_data_acquisition": ["collect group labels"],
            "priority": "PRIMARY", "status": "OPEN",
        }]
        with self.assertRaisesRegex(PlannerError, "独立 metric_id") as caught:
            ResearchPlanner._validate_hypothesis(idea, {"EV_001", "EV_002"}, self.brief())
        self.assertEqual(caught.exception.field_path, "generated_plan.metrics.accuracy")
        self.assertEqual(idea["generated_plan"]["metrics"]["accuracy"]["recipe"], "lifecycle")

    def test_normalized_builtin_still_requires_compatible_direction_and_parameters(self):
        """纠正配方后继续执行当前验证规则。"""
        for name, direction, task_type, message in (
            ("accuracy", "minimize", "classification", "方向"),
            ("accuracy", "maximize", "regression", "不兼容"),
            ("class_recall", "maximize", "classification", "positive_label"),
        ):
            with self.subTest(name=name, task_type=task_type, direction=direction):
                idea = forecasting_hypothesis("H1")
                idea["generated_plan"]["task_type"] = task_type
                idea["generated_plan"]["metrics"] = {name: {"recipe": "lifecycle",
                    "definition_version": "1.0", "construct": "testing", "direction": direction}}
                with self.assertRaisesRegex((PlannerError, ContractError), message):
                    ResearchPlanner._validate_hypothesis(idea, {"EV_001", "EV_002"}, self.brief())

    def test_planner_rejects_string_packages_before_normalization(self):
        """字符串形式的 packages 必须在归一化前拒绝，不能逐字符变成模块名。"""
        idea = forecasting_hypothesis("H1")
        idea["generated_plan"]["packages"] = "numpy"
        with self.assertRaisesRegex(PlannerError, "packages"):
            ResearchPlanner._validate_hypothesis(idea, {"EV_001", "EV_002"}, self.brief())

    def test_planner_rejects_non_string_package_entries(self):
        """packages 数组中的非字符串元素同样在 PLAN 阶段拒绝。"""
        idea = forecasting_hypothesis("H1")
        idea["generated_plan"]["packages"] = ["numpy", 123]
        with self.assertRaisesRegex(PlannerError, "packages"):
            ResearchPlanner._validate_hypothesis(idea, {"EV_001", "EV_002"}, self.brief())

    def test_scientific_claim_metric_must_be_measured_by_experiment(self):
        """主张引用的指标必须出现在实验指标定义中，否则在 PLAN 阶段拒绝。"""
        idea = forecasting_hypothesis("H1")
        idea["scientific_claims"] = [{
            "claim_id": "C1", "statement": "Seed-level recall variability improves.",
            "metric": "seed_recall_std", "direction": "minimize",
            "required_stage": "PILOT", "minimum_effect": 0.01,
        }]
        with self.assertRaisesRegex(PlannerError, "未被实验指标定义覆盖"):
            ResearchPlanner._validate_hypothesis(idea, {"EV_001", "EV_002"}, self.brief())

    def test_claim_contract_applies_to_non_generated_executor(self):
        """非 GENERATED 执行器同样不能绕过结构化 Claim 校验。"""
        idea = hypothesis("H1")
        idea.pop("scientific_claims", None)
        with self.assertRaisesRegex(ContractError, "scientific_claims"):
            ResearchPlanner._validate_hypothesis(
                idea, {"EV_001", "EV_002"}, self.brief(), True)

    def test_metric_gaps_are_validated_and_preserved(self):
        """无法由现有指标测量的构念登记为结构化能力缺口，而不是伪造 Claim 指标。"""
        idea = hypothesis("H1")
        idea["metric_gaps"] = [{
            "construct": "Minority-group calibration under distribution shift",
            "needed_measurement": "A pre-registered calibration error conditioned on minority group and held-out shift.",
            "why_existing_insufficient": "Current ECE is pooled across groups and is not measured on a shifted split.",
            "related_claim_ids": ["C1"],
        }]
        checked = ResearchPlanner._validate_hypothesis(
            idea, {"EV_001", "EV_002"}, self.brief())
        self.assertEqual(checked["metric_gaps"], idea["metric_gaps"])
        broken = {**idea, "metric_gaps": [{"construct": "Unmeasured construct"}]}
        with self.assertRaisesRegex(ContractError, "metric_gaps"):
            ResearchPlanner._validate_hypothesis(
                broken, {"EV_001", "EV_002"}, self.brief())

    def test_generation_retries_until_scientific_claims_are_present(self):
        """删除科学主张会被校验反馈，Planner 必须在有限修订中补回。"""
        valid = [hypothesis("H1"), hypothesis("H2"), hypothesis("H3")]
        missing = json.loads(json.dumps(valid))
        for item in missing:
            item.pop("scientific_claims", None)
        calls = {"count": 0}

        def chat(_messages):
            calls["count"] += 1
            return {"hypotheses": missing if calls["count"] == 1 else valid}

        planner = ResearchPlanner(chat)
        result = planner.generate_hypotheses(
            self.brief(), {}, [{"evidence_id": "EV_001"}, {"evidence_id": "EV_002"}], [])
        self.assertGreaterEqual(calls["count"], 2)
        self.assertEqual(len(result), 3)
        self.assertTrue(all(item.get("scientific_claims") for item in result))

    def test_idea_revision_preserves_controller_owned_hypothesis_id(self):
        """修订稿即使重写了对象 ID，Planner 仍保留编排器分配的稳定身份。"""
        original = {"hypothesis_id": "H2", "related_evidence_ids": ["EV_001"]}
        revised = {"hypothesis_id": "H4", "claim": "A revised testable mechanism."}
        planner = ResearchPlanner(lambda _: revised)
        with patch.object(ResearchPlanner, "_validate_hypothesis", side_effect=lambda item, *_: item):
            result = planner.revise_innovation_idea(
                self.brief(), original, {"comments": "Revise the mechanism."}, [],
            )
        self.assertEqual(result["hypothesis_id"], "H2")

    def test_idea_revision_preserves_and_can_refine_research_question(self):
        """修订稿可重构具体研究问题，遗漏时保留原问题供流程比较。"""
        original = {**hypothesis("H2"),
                    "research_question": "Does pseudo-labeling improve minority recall?"}
        revised = {**original,
                   "research_question": "Does minority pseudo-label reliability vary across training folds?"}
        result = ResearchPlanner(lambda _: revised).revise_innovation_idea(
            self.brief(), original, {"comments": "Focus on reliability across training subsets."},
            [{"evidence_id": "EV_001"}, {"evidence_id": "EV_002"}],
        )
        self.assertEqual(result["research_question"], revised["research_question"])

        preserved = ResearchPlanner(lambda _: {key: value for key, value in revised.items()
                                                if key != "research_question"}).revise_innovation_idea(
            self.brief(), original, {"comments": "Clarify the method."},
            [{"evidence_id": "EV_001"}, {"evidence_id": "EV_002"}],
        )
        self.assertEqual(preserved["research_question"], original["research_question"])

    def test_pseudo_labeling_cannot_train_on_held_out_samples(self):
        """拒绝把测试样本用于伪标签训练，同时允许明确排除测试折的安全描述。"""
        from tests.test_innovation_workflow import innovative_hypothesis

        candidate = innovative_hypothesis("H2")
        candidate["related_evidence_ids"] = ["EV_001", "EV_002"]
        candidate["mechanism"] = (
            "Iteratively add unlabeled or held-out samples with high-confidence pseudo-labels "
            "to the training set."
        )
        with self.assertRaisesRegex(PlannerError, "数据泄漏"):
            ResearchPlanner._validate_hypothesis(candidate, {"EV_001", "EV_002"}, self.brief())

        candidate["mechanism"] = (
            "Within each training fold, create an unlabeled pool from training samples. "
            "Never pseudo-label held-out evaluation samples or add them to training."
        )
        validated = ResearchPlanner._validate_hypothesis(
            candidate, {"EV_001", "EV_002"}, self.brief(),
        )
        self.assertIn("held-out evaluation samples", validated["mechanism"])

    def test_user_requested_transductive_setting_can_use_evaluation_inputs(self):
        """用户明确要求传导式设定时，边界检查保留该研究设计。"""
        from tests.test_innovation_workflow import innovative_hypothesis

        candidate = innovative_hypothesis("H2")
        candidate["related_evidence_ids"] = ["EV_001", "EV_002"]
        candidate["mechanism"] = "Pseudo-label unlabeled test inputs in the explicitly transductive protocol."
        brief = ResearchBrief(
            "Evaluate an explicitly requested transductive learning protocol.", "machine-learning",
            {"max_wall_minutes": 20}, {},
        )
        validated = ResearchPlanner._validate_hypothesis(candidate, {"EV_001", "EV_002"}, brief)
        self.assertEqual(validated["mechanism"], candidate["mechanism"])

        negated_brief = ResearchBrief(
            "Do not use a transductive learning protocol.", "machine-learning",
            {"max_wall_minutes": 20}, {},
        )
        with self.assertRaisesRegex(PlannerError, "数据泄漏"):
            ResearchPlanner._validate_hypothesis(candidate, {"EV_001", "EV_002"}, negated_brief)

    def test_idea_revision_can_cite_any_valid_literature_record(self):
        """修订 Idea 可引用 LIT 快照中原候选未引用的合法文献。"""
        revised = {**hypothesis("H2"), "related_evidence_ids": ["EV_003"]}
        planner = ResearchPlanner(lambda _: revised)
        result = planner.revise_innovation_idea(
            self.brief(), hypothesis("H2"), {"comments": "Clarify the distinct mechanism."},
            [{"evidence_id": "EV_001"}, {"evidence_id": "EV_003"},
             {"paper_id": "review-new-1"}],
        )
        self.assertEqual(result["related_evidence_ids"], ["EV_003"])

    def test_idea_revision_repairs_citation_outside_literature_allowlist(self):
        """修订稿使用白名单外 ID 时定向重试并继续验证。"""
        invalid = {**hypothesis("H2"), "related_evidence_ids": ["review-new-1"]}
        valid = {**hypothesis("H2"), "related_evidence_ids": ["EV_003"]}
        requests = []
        responses = iter([invalid, valid])
        planner = ResearchPlanner(lambda messages: requests.append(messages) or next(responses))
        result = planner.revise_innovation_idea(
            self.brief(), hypothesis("H2"), {"comments": "Clarify the distinct mechanism."},
            [{"evidence_id": "EV_003"}, {"paper_id": "review-new-1"}],
        )
        self.assertEqual(result["related_evidence_ids"], ["EV_003"])
        self.assertEqual(planner.calls, 2)
        self.assertIn("valid_literature_evidence_ids", requests[1][-1]["content"])

    def test_innovation_selection_repairs_ids_outside_available_candidates(self):
        """最终选题只接受可行 Idea 与其来源 ID，模型选错时给一次白名单修复。"""
        calls = iter([
            {"selected_idea_id": "H9", "selected_dataset_source_id": "wrong",
             "reason": "An unsupported selection.", "risks": []},
            {"selected_idea_id": "H2", "selected_dataset_source_id": "source-2",
             "reason": "The method is feasible and the source is versioned.", "risks": ["Small sample"]},
        ])
        requests = []
        planner = ResearchPlanner(lambda messages: requests.append(messages) or next(calls))
        result = planner.select_innovation_idea(
            [{"hypothesis_id": "H2"}],
            {"H2": [{"status": "AVAILABLE", "source_id": "source-2"}]},
            {"max_wall_minutes": 90},
        )
        self.assertEqual(result["recommended_hypothesis_id"], "H2")
        self.assertEqual(result["selected_dataset_source_id"], "source-2")
        self.assertEqual(planner.calls, 2)
        self.assertIn("valid_source_ids_by_idea", requests[1][-1]["content"])

    def test_innovation_selection_fallback_checks_task_constraints_before_ranking(self):
        """模型两次选错后，只对通过任务/数据/方法/执行检查的 Idea 按分数兜底。"""
        from tests.test_innovation_workflow import innovative_hypothesis

        ideas = [innovative_hypothesis("H1"), innovative_hypothesis("H2")]
        for index, idea in enumerate(ideas):
            idea["discovery_value"]["score"] = 0.9 if index == 0 else 0.5
            idea["feasibility"]["score"] = 0.9
            idea["expected_cost"] = {"wall_minutes": 2, "api_cost_usd": 0.1}
        source_rows = {
            "H1": [{"status": "AVAILABLE", "source_id": "a" * 16,
                    "url": "https://example.org/h1.csv", "file_type": "csv",
                    "version": "1", "license": "cc0-1.0"}],
            "H2": [{"status": "AVAILABLE", "source_id": "b" * 16,
                    "url": "https://example.org/h2.csv", "file_type": "csv",
                    "version": "1", "license": "cc0-1.0"}],
        }
        responses = iter([
            {"selected_idea_id": "H9", "selected_dataset_source_id": "x",
             "reason": "unknown id", "risks": []},
            {"selected_idea_id": "H9", "selected_dataset_source_id": "x",
             "reason": "unknown id", "risks": []},
            {"checks": [
                {"idea_id": "H1", "task_match": False, "dataset_constraints": True,
                 "method_scope": True, "execution_ready": True, "reason": "Task mismatch detected."},
                {"idea_id": "H2", "task_match": True, "dataset_constraints": True,
                 "method_scope": True, "execution_ready": True, "reason": "All task constraints pass."},
            ]},
        ])
        planner = ResearchPlanner(lambda _: next(responses))
        brief = ResearchBrief("Study small medical classification datasets.", "machine-learning",
                              {"max_wall_minutes": 30, "max_cost_usd": 1}, {},
                              "Use public CSV datasets with verified licenses.")
        result = planner.select_innovation_idea(
            ideas, source_rows, brief.budget, brief=brief,
        )
        self.assertEqual(result["selected_idea_id"], "H2")
        self.assertEqual(result["selection_source"], "score_fallback")
        self.assertEqual(result["task_constraint_check"], "passed")
        self.assertEqual(result["fallback_reason"], "Planner returned invalid Idea ID twice")

    def test_innovation_selection_requests_human_if_no_fallback_candidate_passes(self):
        """任务约束核验未通过时不自动选择分数更高的 Idea。"""
        from tests.test_innovation_workflow import innovative_hypothesis

        idea = innovative_hypothesis("H1")
        idea["expected_cost"] = {"wall_minutes": 2, "api_cost_usd": 0.1}
        source = {"H1": [{"status": "AVAILABLE", "source_id": "a" * 16,
                          "url": "https://example.org/data.csv", "file_type": "csv",
                          "version": "1", "license": "cc0-1.0"}]}
        responses = iter([
            {"selected_idea_id": "H9", "selected_dataset_source_id": "x",
             "reason": "unknown id", "risks": []},
            {"selected_idea_id": "H9", "selected_dataset_source_id": "x",
             "reason": "unknown id", "risks": []},
            {"checks": [{"idea_id": "H1", "task_match": False, "dataset_constraints": True,
                         "method_scope": True, "execution_ready": True,
                         "reason": "The task does not match."}]},
        ])
        planner = ResearchPlanner(lambda _: next(responses))
        brief = ResearchBrief("A constrained medical classification task.", "machine-learning",
                              {"max_wall_minutes": 30, "max_cost_usd": 1}, {}, "No extra constraints.")
        result = planner.select_innovation_idea([idea], source, brief.budget, brief=brief)
        self.assertIsNone(result["recommended_hypothesis_id"])
        self.assertEqual(result["task_constraint_check"], "failed")

    def test_metric_revision_cannot_replace_audited_dataset(self):
        """评价修订即使返回结构相同的另一项内置数据也不能通过。"""
        h = hypothesis()
        h.update(candidate_experiment_id="python.generated.v1", generated_plan={
            "task_type": "classification",
            "dataset": {"ref": "sklearn.iris", "source": "builtin:sklearn.iris", "format": "csv", "target": "target"},
            "metrics": {"accuracy": {"recipe": "accuracy", "direction": "maximize"}},
        })
        changed = {**h["generated_plan"], "dataset": {**h["generated_plan"]["dataset"],
                   "ref": "sklearn.wine", "source": "builtin:sklearn.wine"}}
        planner = ResearchPlanner(lambda _: {"generated_plan": changed, "dataset_candidates": ["sklearn.wine"]})
        with self.assertRaisesRegex(PlannerError, "不能换掉"):
            planner.revise_evaluation(h, {}, self.brief())
        self.assertEqual(h["generated_plan"]["dataset"]["ref"], "sklearn.iris")

    def test_metric_revision_preserves_data_and_can_reply_to_reviewer(self):
        """字段级修订或只回复意见都保留已审数据。"""
        from tests.test_innovation_workflow import innovative_hypothesis
        idea = innovative_hypothesis("H1")
        idea["dataset_candidates"] = ["sklearn.iris"]
        idea["generated_plan"]["dataset"].update(ref="sklearn.iris", source="builtin:sklearn.iris", target="target")
        metrics = {"accuracy": {"recipe": "accuracy", "direction": "maximize"}}
        for response in ({"metrics": metrics}, {"review_reply": "注入规则将在实验方案中审查。"}):
            revised = ResearchPlanner(lambda _, r=response: dict(r)).revise_evaluation(idea, {}, self.brief())
            self.assertEqual(revised["generated_plan"]["dataset"], idea["generated_plan"]["dataset"])
            if "metrics" in response:
                self.assertEqual(revised["metric_candidates"], ["accuracy"])
            else:
                self.assertEqual(revised["review_reply"], response["review_reply"])

    def test_metric_revision_reconciles_secondary_endpoints(self):
        """评价修订后，辅助终点与实际登记的评分表保持一致。"""
        from tests.test_innovation_workflow import innovative_hypothesis
        idea = innovative_hypothesis("H1")
        idea["dataset_candidates"] = ["sklearn.iris"]
        idea["generated_plan"]["dataset"].update(ref="sklearn.iris", source="builtin:sklearn.iris", target="target")
        idea["primary_endpoint"] = {"construct": "classification_performance", "metric": "accuracy",
                                    "direction": "maximize", "measurement": "Fraction of correct predictions"}
        idea["secondary_endpoints"] = ["macro_f1"]
        metrics = {"accuracy": {"recipe": "accuracy", "direction": "maximize"},
                   "balanced_accuracy": {"recipe": "balanced_accuracy", "direction": "maximize"}}
        revised = ResearchPlanner(lambda _: {"metrics": metrics}).revise_evaluation(idea, {}, self.brief())
        self.assertEqual(revised["secondary_endpoints"], ["balanced_accuracy"])

    def test_revised_class_label_updates_endpoint_measurement(self):
        """修正少数类编码后同步正类说明，保留其他数字与原始假设。"""
        from tests.test_innovation_workflow import innovative_hypothesis
        idea = innovative_hypothesis("H1")
        idea["dataset_candidates"] = ["sklearn.iris"]
        idea["generated_plan"]["dataset"].update(ref="sklearn.iris", source="builtin:sklearn.iris", target="target")
        old = {"recipe": "class_recall", "direction": "maximize", "positive_label": 1}
        idea["generated_plan"]["metrics"] = {"class_recall": old}
        idea["metric_candidates"] = ["class_recall"]
        original = "Recall for the minority class (positive label 1) computed on 1 test set."
        idea["primary_endpoint"] = {"construct": "class_recall", "metric": "class_recall",
                                    "direction": "maximize", "measurement": original}
        corrected = {"class_recall": {**old, "positive_label": 0}}
        revised = ResearchPlanner(lambda _: {"metrics": corrected}).revise_evaluation(idea, {}, self.brief())
        self.assertEqual(revised["primary_endpoint"]["measurement"], original.replace("label 1", "label 0"))
        self.assertEqual(idea["primary_endpoint"]["measurement"], original)

    def test_direct_experiment_freezes_generated_scoring_and_split(self):
        """目录外的概率指标通过直接研究入口保留方法、评价目标与种子。"""
        from tempfile import TemporaryDirectory
        from scientist_core.contracts.loader import read_json
        from scientist_core.stages.research_plan import _write_user_experiment_spec, _load_direct_experiment_spec

        planner = ResearchPlanner(lambda _: {"executor_id": "python.generated.v1"})
        resolved = planner.resolve_direct_experiment(self.brief(), [])
        h = hypothesis()
        h.update(metric_candidates=["brier_score", "ece"], generated_plan={
            "dataset": {"ref": "sklearn.wine"},
            "metrics": {"brier_score": {"recipe": "brier_score"}, "ece": {"recipe": "ece"}}})
        task = {"question": self.brief().research_question}
        with TemporaryDirectory() as temp:
            folder = Path(temp)
            _write_user_experiment_spec(folder, task, h, resolved)
            spec = read_json(folder / "user_experiment_spec.json")
            self.assertEqual(spec, _load_direct_experiment_spec(folder, task=task))
            self.assertEqual(spec["primary_metric"], "brier_score")
            self.assertEqual(spec["secondary_metrics"], ["ece"])
            self.assertEqual(spec["resolved_fields"]["split_ref"], "generated-holdout-v1")

    def test_direct_experiment_resolves_registered_single_factor_methods(self):
        """直接实验规格只选择登记的原始/标准化 KNN 方法对。"""
        catalog = [{"executor_id": "sklearn.iris.v1", "dataset_ref": "sklearn.iris",
                    "baseline_ref": "knn.raw", "method_refs": ["knn.standardized"],
                    "metrics": ["accuracy", "macro_f1"]}]
        planner = ResearchPlanner(lambda _: {
            "dataset_ref": "sklearn.iris", "executor_id": "sklearn.iris.v1",
            "baseline_method_ref": "knn.raw", "candidate_method_ref": "knn.standardized",
            "primary_metric": "accuracy", "secondary_metrics": ["macro_f1"],
        })
        spec = planner.resolve_direct_experiment(self.brief(), catalog)
        before = {key: value for key, value in spec["baseline_config"].items() if key != "standardize"}
        after = {key: value for key, value in spec["candidate_config"].items() if key != "standardize"}
        self.assertEqual(before, after)
        self.assertFalse(spec["baseline_config"]["standardize"])
        self.assertTrue(spec["candidate_config"]["standardize"])

    def test_direct_experiment_generates_only_one_locked_hypothesis(self):
        """直接实验只产出一个假设，并将方法和指标绑定到已解析规格。"""
        evidence = [{"evidence_id": "EV_001"}, {"evidence_id": "EV_002"}]
        direct_spec = {"dataset_ref": "sklearn.iris", "executor_id": "sklearn.iris.v1",
                       "baseline_method_ref": "knn.raw", "candidate_method_ref": "knn.standardized",
                       "primary_metric": "accuracy", "secondary_metrics": ["macro_f1"]}
        response = {"hypotheses": [hypothesis("H1")]}
        planner = ResearchPlanner(lambda _: response)
        result = planner.generate_hypotheses(self.brief(), {}, evidence, [],
                                             direct_experiment=True, direct_spec=direct_spec)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["baseline_candidates"], ["knn.raw"])
        self.assertEqual(result[0]["method_candidates"], ["knn.standardized"])
        self.assertEqual(result[0]["metric_candidates"], ["accuracy", "macro_f1"])

    def test_direct_confirmation_freezes_evaluator_calls_to_metric_count(self):
        """Confirmation 增加种子数量时，独立评价器调用配置仍等于指标数量。"""
        from scientist_core.research.catalog import CATALOG

        entry = next(item for item in CATALOG if item["dataset_ref"] == "sklearn.iris")
        user_spec = {
            "dataset": "sklearn.iris", "executor_id": entry["executor_id"],
            "baseline": {"method_ref": "classification.knn"},
            "candidate": {"method_ref": "classification.scaled_knn"},
            "primary_metric": "accuracy", "secondary_metrics": ["macro_f1"],
            "resolved_fields": {"split_ref": "paired-holdout-v1",
                                "confirmation_seeds": [42, 43, 44]},
        }
        previous = {
            "schema_version": 1, "experiment_id": "EXP001-H1", "hypothesis_id": "H1",
            "experiment_kind": "PILOT", "research_question": self.brief().research_question,
            "executor_id": entry["executor_id"], "dataset_ref": entry["dataset_ref"],
            "dataset_name": entry["dataset_name"], "task_type": entry["task_type"],
            "split_ref": entry["split_ref"], "baseline_ref": user_spec["baseline"]["method_ref"],
            "method_ref": user_spec["candidate"]["method_ref"], "evaluator_ref": entry["evaluator_ref"],
            "primary_metric": "accuracy", "secondary_metrics": ["macro_f1"], "seeds": [42],
            "min_effect": 0.02, "metric_directions": entry["metric_directions"],
            "resource_budget": {"max_wall_seconds": 300, "max_evaluator_calls": 2},
            "controls": {"same_data_split": True, "paired_seed": True},
            "promotion_conditions": ["Pilot meets the registered minimum effect."],
            "stop_conditions": ["Stop if the budget is exhausted."], "source_plan_version": "RP_v1",
            "benchmark_context": "No comparable result was found.",
        }
        response = {**previous, "experiment_id": "EXP002-H1", "experiment_kind": "CONFIRMATION",
                    "seeds": [42, 43, 44],
                    "resource_budget": {"max_wall_seconds": 300, "max_evaluator_calls": 6}}
        planner = ResearchPlanner(lambda _: response)
        frozen = planner.design_pilot(
            self.brief(), hypothesis(), "research-001", [entry], "EXP002-H1", "CONFIRMATION", previous,
            user_experiment_spec=user_spec,
        )
        self.assertEqual(frozen["seeds"], [42, 43, 44])
        self.assertEqual(frozen["resource_budget"]["max_evaluator_calls"], 2)

    def test_repairs_plain_text_knowledge_summary_once(self):
        """模型把 summary 写成普通文字时，按知识报告契约定向修复一次。"""
        source = {"id": "ev-001", "title": "Few-shot learning", "url": "https://example.org/paper",
                  "year": 2024, "evidence_level": "ABSTRACT", "locators": ["abstract"]}
        valid = {
            "summary": {"text": "数据增强可能改善小样本分类。", "support": "SYNTHESIS",
                        "scope": "仅适用于所引分类任务", "evidence_refs": ["ev-001"]},
            "comparison_dimensions": [], "recommendations": [],
            "limitations": ["证据来自摘要，尚需全文核对。"], "unanswered_questions": [],
        }
        responses = iter([{
            "summary": "数据增强可能改善小样本分类。", "comparison_dimensions": [],
            "recommendations": [], "limitations": ["证据来自摘要。"], "unanswered_questions": [],
        }, valid])
        messages = []
        planner = ResearchPlanner(lambda request: messages.append(request) or next(responses))

        result = planner.synthesize_knowledge(self.brief(), [source])

        self.assertEqual(result, valid)
        self.assertEqual(planner.calls, 2)
        self.assertIn("validation_error", messages[1][1]["content"])

    def test_repairs_hypothesis_with_unknown_paper_once(self):
        """候选引用无效文献 ID 时要求模型按反馈修复，并校验重试结果。"""
        calls = iter([
            {"summary": "Studies compare preprocessing.", "research_gaps": [],
             "existing_methods": ["KNN"], "existing_baselines": ["raw KNN"],
             "datasets": ["Iris"], "metrics": ["accuracy"], "conflicts": [],
             "unknowns": [], "evidence_refs": ["EV_001"]},
            {"hypotheses": [hypothesis(f"H{n}") for n in range(1, 4)]},
            {"hypotheses": [
                {**hypothesis(f"H{n}"), "related_evidence_ids": ["EV_001"]}
                for n in range(1, 4)
            ]},
        ])
        planner = ResearchPlanner(lambda _: next(calls))
        synthesis = planner.synthesize_literature(
            self.brief(),
            [{"evidence_id": "EV_001", "claim": "The test evidence improves accuracy."}],
            [],
        )
        result = planner.generate_hypotheses(
            self.brief(), synthesis,
            [{"evidence_id": "EV_001", "claim": "The test evidence improves accuracy."}],
            [{"executor_id": "iris_knn"}],
        )
        self.assertEqual(len(result), 3)
        self.assertEqual(planner.calls, 3)

    def test_hypothesis_count_is_repaired_to_supported_range(self):
        """对过少或过多的候选请求修复，并接受上下界。"""
        evidence = [{"evidence_id": "EV_001"}, {"evidence_id": "EV_002"}]
        for invalid, valid in ((2, 3), (6, 5)):
            with self.subTest(initial=invalid, repaired=valid):
                calls = iter((invalid, valid))
                requests = []

                def chat(messages):
                    """模拟首轮数量错误和接到反馈后的修正。"""
                    requests.append(messages)
                    return {"hypotheses": [hypothesis(f"H{n}") for n in range(1, next(calls) + 1)]}

                result = ResearchPlanner(chat).generate_hypotheses(self.brief(), {}, evidence, [])
                self.assertEqual(len(result), valid)
                self.assertEqual(len(requests), 2)
                self.assertIn("3–5 个候选假设", requests[1][-1]["content"])

    def test_repairs_multiple_candidate_metric_validation_errors_with_prior_draft(self):
        """对样例数量和指标构念错误分别退修，第三次通过后才接受候选池。"""
        evidence = [{"evidence_id": "EV_001"}, {"evidence_id": "EV_002"}]
        short_checks = {"hypotheses": [forecasting_hypothesis(f"H{n}", check_count=1) for n in range(1, 4)]}
        wrong_construct = {"hypotheses": [forecasting_hypothesis(f"H{n}") for n in range(1, 4)]}
        valid = {"hypotheses": [forecasting_hypothesis(f"H{n}", recipe="mae", construct="regression_error")
                                for n in range(1, 4)]}
        responses = iter((short_checks, wrong_construct, valid))
        requests = []

        def chat(messages):
            """按顺序返回两个无效候选池和一个修复后的候选池。"""
            requests.append(messages)
            return next(responses)

        planner = ResearchPlanner(chat)
        planner.validation_feedback = "上次 PLAN 校验错误：coverage 的配方不能测量 prediction_set_coverage。"
        result = planner.generate_hypotheses(
            self.brief(), {}, evidence, [], innovative=True,
            innovation_frame={"research_question": "Can short-horizon forecasts remain stable?"},
        )

        self.assertEqual([item["hypothesis_id"] for item in result], ["H1", "H2", "H3"])
        self.assertEqual(planner.calls, 3)
        first_repair = json.loads(requests[1][1]["content"])
        self.assertIn("previous_plan_validation_feedback", first_repair)
        self.assertIn("too short", first_repair["format_feedback"])
        self.assertEqual(first_repair["invalid_hypotheses"], short_checks["hypotheses"])
        second_repair = json.loads(requests[2][1]["content"])
        self.assertIn("prediction_set_coverage", second_repair["format_feedback"])
        self.assertEqual(second_repair["invalid_hypotheses"], wrong_construct["hypotheses"])

    def test_reporting_metric_error_names_candidate_and_missing_label(self):
        """少数类指标缺少正类编码时，错误须定位到候选、缺失指标和 positive_label。"""
        plan = {"task_type": "classification", "metrics": {}}
        with self.assertRaises(PlannerError) as caught:
            _include_reporting_metrics(
                plan,
                "至少报告 Accuracy、Macro-F1、Balanced Accuracy，并分析少数类 Precision、Recall。",
                hypothesis_id="H4",
            )
        message = str(caught.exception)
        self.assertIn("H4", message)
        self.assertIn("class_precision", message)
        self.assertIn("class_recall", message)
        self.assertIn("positive_label", message)

    def test_reporting_metric_repair_targets_only_invalid_candidate(self):
        """一个候选漏报少数类正类编码时，定向退修该候选且不丢弃其它合格候选。"""
        from tests.test_innovation_workflow import innovative_hypothesis

        def candidate(identifier: str, *, class_label: bool) -> dict:
            item = innovative_hypothesis(identifier)
            item["primary_endpoint"] = {
                "construct": "classification_performance", "metric": "accuracy",
                "direction": "maximize", "measurement": "Fraction of correct predictions.",
            }
            if class_label:
                item["generated_plan"]["metrics"]["minority_recall"] = {
                    "recipe": "class_recall", "direction": "maximize", "positive_label": 0,
                }
                item["metric_candidates"] = ["accuracy", "minority_recall"]
            return item

        valid = [candidate(f"H{n}", class_label=True) for n in range(1, 4)]
        invalid = candidate("H4", class_label=False)
        repaired = candidate("H4", class_label=True)
        responses = iter((
            {"hypotheses": [*valid, invalid]},
            {"hypotheses": [*valid, repaired]},
        ))
        requests = []

        def chat(messages):
            """首轮返回 H4 缺失少数类编码，修复轮返回完整候选。"""
            requests.append(messages)
            return next(responses)

        brief = ResearchBrief(
            "至少报告 Accuracy、Macro-F1、Balanced Accuracy，并分析少数类 Precision、Recall 和重复划分下的波动。",
            "machine-learning", {"max_wall_minutes": 20}, {},
        )
        planner = ResearchPlanner(chat)
        result = planner.generate_hypotheses(
            brief, {}, [{"evidence_id": "EV_001"}, {"evidence_id": "EV_002"}], [],
            innovative=True,
            innovation_frame={"research_question": "Can minority class recognition remain stable?"},
        )

        self.assertEqual([item["hypothesis_id"] for item in result], ["H1", "H2", "H3", "H4"])
        self.assertEqual(planner.calls, 2)
        repair_context = json.loads(requests[1][-1]["content"])
        self.assertIn("H4", repair_context["format_feedback"])
        self.assertIn("class_precision", repair_context["format_feedback"])
        self.assertIn("class_recall", repair_context["format_feedback"])
        self.assertIn("positive_label", repair_context["format_feedback"])

    def test_invalid_candidate_does_not_discard_valid_batch(self):
        """单个候选持续失败时，保留达到数量下限的合格候选，不拖垮整个 PLAN。"""
        evidence = [{"evidence_id": "EV_001"}, {"evidence_id": "EV_002"}]
        valid = [forecasting_hypothesis(f"H{n}", recipe="mae", construct="regression_error")
                 for n in range(1, 4)]
        invalid = forecasting_hypothesis("H4", recipe="mae", construct="regression_error")
        invalid["related_evidence_ids"] = ["MISSING"]
        requests = []

        def chat(messages):
            """每轮都返回同一组候选，其中 H4 的引用持续无效。"""
            requests.append(messages)
            return {"hypotheses": [*valid, invalid]}

        planner = ResearchPlanner(chat)
        result = planner.generate_hypotheses(
            self.brief(), {}, evidence, [], innovative=True,
            innovation_frame={"research_question": "Can short-horizon forecasts remain stable?"},
        )

        self.assertEqual([item["hypothesis_id"] for item in result], ["H1", "H2", "H3"])
        self.assertEqual(planner.calls, 3)
        repair_context = json.loads(requests[1][-1]["content"])
        self.assertIn("H4", repair_context["format_feedback"])
        self.assertIn("MISSING", repair_context["format_feedback"])

    def test_innovation_leakage_repair_names_the_boundary_and_retains_diagnostics(self):
        """伪标签泄漏退修须说明训练折边界，耗尽重试时保留失败证据。"""
        evidence = [{"evidence_id": "EV_001"}, {"evidence_id": "EV_002"}]
        invalid = [forecasting_hypothesis(f"H{n}", recipe="mae", construct="regression_error")
                   for n in range(1, 4)]
        for item in invalid:
            item["mechanism"] = "Train on the held-out evaluation pool using pseudo-labels."
        valid = [forecasting_hypothesis(f"H{n}", recipe="mae", construct="regression_error")
                 for n in range(1, 4)]
        requests = []

        def chat(messages):
            requests.append(messages)
            return {"hypotheses": invalid if len(requests) == 1 else valid}

        result = ResearchPlanner(chat).generate_hypotheses(
            self.brief(), {}, evidence, [], innovative=True,
            innovation_frame={"research_question": "Can short-horizon forecasts remain stable?"},
        )
        self.assertEqual([item["hypothesis_id"] for item in result], ["H1", "H2", "H3"])
        repair_context = json.loads(requests[1][-1]["content"])
        self.assertIn("评估折", repair_context["format_feedback"])
        self.assertIn("当前训练折内", repair_context["format_feedback"])

        exhausted = ResearchPlanner(lambda _: {"hypotheses": invalid})
        with self.assertRaises(PlannerError) as caught:
            exhausted.generate_hypotheses(
                self.brief(), {}, evidence, [], innovative=True,
                innovation_frame={"research_question": "Can short-horizon forecasts remain stable?"},
            )
        self.assertEqual(len(caught.exception.diagnostics["validation_history"]), 3)
        self.assertEqual(caught.exception.diagnostics["last_candidates"][0]["hypothesis_id"], "H1")

    def test_innovation_retry_targets_the_invalid_control_field(self):
        """退修反馈定位缺失的对照字段，让后续草案落实用户要求的比较组。"""
        brief = ResearchBrief("研究含缺失指示变量的简单填补与候选方法。", "machine-learning",
                              {"max_wall_minutes": 20}, {})
        evidence = [{"evidence_id": "EV_001"}, {"evidence_id": "EV_002"}]
        invalid = [forecasting_hypothesis(f"H{n}", recipe="mae", construct="regression_error")
                   for n in range(1, 4)]
        valid = [forecasting_hypothesis(f"H{n}", recipe="mae", construct="regression_error")
                 for n in range(1, 4)]
        for item in (*invalid, *valid):
            item["baseline_candidates"] = ["均值填补"]
            item["method_candidates"] = ["机制候选方法"]
        for item in valid:
            item["baseline_candidates"].append("均值填补与缺失指示变量")
        requests = []
        responses = iter((invalid, valid))
        planner = ResearchPlanner(lambda messages: requests.append(messages) or {"hypotheses": next(responses)})

        result = planner.generate_hypotheses(
            brief, {}, evidence, [], innovative=True,
            innovation_frame={"research_question": "比较缺失指示变量和填补方法"},
        )

        self.assertEqual(len(result), 3)
        repair_context = json.loads(requests[1][-1]["content"])
        self.assertEqual(repair_context["validation_field_path"], "baseline_candidates")
        self.assertIn("baseline_candidates", repair_context["format_feedback"])

    def test_custom_metric_repair_includes_executable_check_examples(self):
        """修复自定义均值公式时要求完整的独立可核算样例。"""
        evidence = [{"evidence_id": "EV_001"}, {"evidence_id": "EV_002"}]
        invalid = [forecasting_hypothesis(f"H{n}", construct="research_specific", check_count=0)
                   for n in range(1, 4)]
        valid = [forecasting_hypothesis(f"H{n}", construct="research_specific") for n in range(1, 4)]
        requests = []
        responses = iter((invalid, valid))
        planner = ResearchPlanner(lambda messages: requests.append(messages) or {"hypotheses": next(responses)})

        planner.generate_hypotheses(
            self.brief(), {}, evidence, [], innovative=True,
            innovation_frame={"research_question": "Can short-horizon forecasts remain stable?"},
        )

        repair_context = json.loads(requests[1][-1]["content"])
        self.assertIn("自定义逐样本均值公式", repair_context["format_feedback"])
        self.assertIn("expected", repair_context["format_feedback"])

    def test_invalid_hypothesis_fails_schema_validation(self):
        """假设必须包含可执行的预测和证伪条件。"""
        item = hypothesis()
        item["falsification_criteria"] = []
        with self.assertRaises(ContractError):
            validate_artifact("hypothesis", item)

    def test_innovation_review_rejects_unbound_references_and_enforces_budget(self):
        """创新审核只能引用检索证据，超出任务额度的 Idea 不会排进数据搜索。"""
        item = hypothesis()
        references = [{"paper_id": "RELATED_1", "title": "Related work"}]
        planner = ResearchPlanner(lambda _: {
            "decision": "ACCEPT", "similarity_score": 0.2,
            "comments": "当前检索材料没有显示明显重复。", "evidence_refs": ["UNKNOWN"],
        })
        with self.assertRaisesRegex(PlannerError, "evidence ID"):
            planner.review_innovation_novelty(
                self.brief(), item, references, [{"evidence_id": "EV_001"}], {}, 1,
            )

        planner = ResearchPlanner(lambda _: {
            "decision": "FEASIBLE", "score": 0.9, "reason": "执行难度与目标相符。",
            "wall_minutes": 30, "api_cost_usd": 0.1,
        })
        assessment = planner.assess_innovation_feasibility(self.brief(), item)
        self.assertEqual(assessment["decision"], "INFEASIBLE")

    def test_innovation_frame_requires_evidence_bound_gaps(self):
        """Idea 生成前的研究问题框架必须把候选 Gap 绑定输入文献。"""
        response = {"research_question": "How does uncertainty affect minority learning?",
                    "target_setting": "Small-sample medical tabular classification.",
                    "target_phenomenon": "Minority recall and generalization stability.",
                    "candidate_gaps": [{"gap": "Minority pseudo-label reliability is unclear.",
                                        "evidence_refs": ["EV_001"]}],
                    "unknowns": ["No direct comparative benchmark was retrieved."],
                    "evidence_refs": ["EV_001"]}
        frame = ResearchPlanner(lambda _: response).frame_innovation_question(
            self.brief(), {"summary": "Evidence summary."}, [{"evidence_id": "EV_001"}],
        )
        self.assertEqual(frame["candidate_gaps"][0]["evidence_refs"], ["EV_001"])
        partial = {**response, "evidence_refs": [], "unknowns": [], "candidate_gaps": [
            *response["candidate_gaps"], {"gap": "This open question needs evidence.", "evidence_refs": []},
        ]}
        normalized = ResearchPlanner(lambda _: partial).frame_innovation_question(
            self.brief(), {}, [{"evidence_id": "EV_001"}],
        )
        self.assertEqual(normalized["evidence_refs"], ["EV_001"])
        self.assertEqual(normalized["candidate_gaps"], response["candidate_gaps"])
        self.assertEqual(normalized["unknowns"], ["This open question needs evidence."])
        invalid = {**response, "candidate_gaps": [{"gap": "Unsupported claimed gap.",
                                                    "evidence_refs": ["UNKNOWN"]}]}
        with self.assertRaisesRegex(PlannerError, "不存在"):
            ResearchPlanner(lambda _: invalid).frame_innovation_question(
                self.brief(), {}, [{"evidence_id": "EV_001"}],
            )

    def test_innovative_ideas_inherit_the_focused_frame_question(self):
        """创新候选逐条保留研究框架中的具体研究问题，供修订和新检索使用。"""
        from tests.test_innovation_workflow import innovative_hypothesis

        focused_question = "Does minority-feature stability across training subsets predict recall?"
        frame = {"research_question": focused_question, "target_setting": "Small medical tables.",
                 "target_phenomenon": "Minority-feature stability.",
                 "candidate_gaps": [{"gap": "The relation is not measured.",
                                     "evidence_refs": ["EV_001"]}],
                 "unknowns": [], "evidence_refs": ["EV_001"]}
        payload = {"hypotheses": [innovative_hypothesis(f"H{index}") for index in range(1, 4)]}
        for candidate in payload["hypotheses"]:
            candidate.update(primary_claim="The candidate improves classification accuracy.",
                             primary_endpoint={"construct": "classification_performance", "metric": "accuracy",
                                               "direction": "maximize", "measurement": "Fraction of correct predictions."})
        def respond(messages):
            """在创新入口核对数据目录与实验能力目录。"""
            context = json.loads(messages[-1]["content"])
            self.assertEqual(context["experiment_catalog"], [])
            self.assertIn("sklearn.breast_cancer", {row["dataset_id"] for row in context["dataset_catalog"]})
            self.assertTrue(all("executor_id" not in row for row in context["dataset_catalog"]))
            return payload

        ideas = ResearchPlanner(respond).generate_innovative_ideas(
            self.brief(), {"summary": "Evidence summary."},
            [{"evidence_id": "EV_001"}, {"evidence_id": "EV_002"}],
            innovation_frame=frame,
        )
        self.assertEqual([item["research_question"] for item in ideas], [focused_question] * 3)

    def test_novelty_queries_are_multiple_short_and_distinct(self):
        """定向新颖性检索分别覆盖机制、任务和近邻方法，避免长句截断。"""
        queries = ["uncertainty-aware pseudo-label selection", "minority recall small medical tables",
                   "class-balanced self-training closest methods"]
        result = ResearchPlanner(lambda _: {"queries": queries}).plan_innovation_search_queries(
            self.brief(), hypothesis(),
        )
        self.assertEqual(result, queries)

    def test_paper_assessment_discards_quotes_not_found_in_abstract(self):
        """逐篇相关性输出只保留可以在来源摘要中逐字验证的领域字段。"""
        paper = {"paper_id": "P1", "title": "A nearby method", "abstract":
                 "The method uses calibrated confidence for tabular classification."}
        response = {"paper_assessments": [{
            "paper_id": "P1", "relevance": "HIGH", "reason": "It uses a nearby mechanism.",
            "core_mechanism": {"value": "Calibrated confidence", "quote": "uses calibrated confidence",
                               "source": "abstract", "quote_verified": True},
            "task_setting": {"value": "Tabular classification", "quote": "tabular classification",
                             "source": "abstract", "quote_verified": True},
            "contribution": {"value": "Improves minority recall", "quote": "improves minority recall",
                             "source": "abstract", "quote_verified": True},
            "limitations": None, "full_text_needed": True,
        }]}
        assessment = ResearchPlanner(lambda _: response).assess_innovation_evidence(
            self.brief(), hypothesis(), [paper],
        )[0]
        self.assertEqual(assessment["core_mechanism"]["value"], "Calibrated confidence")
        self.assertIsNone(assessment["contribution"])
        self.assertTrue(assessment["full_text_needed"])

    def test_short_abbreviation_is_valid_when_its_quote_is_verified(self):
        """允许来源中真实存在的短领域缩写进入新颖性证据。"""
        paper = {"paper_id": "P1", "title": "GIL calibration", "abstract":
                 "GIL improves confidence calibration in small classification datasets."}
        response = {"paper_assessments": [{
            "paper_id": "P1", "relevance": "HIGH", "reason": "The source names the same calibration method.",
            "core_mechanism": {"value": "GIL", "quote": "GIL improves confidence calibration",
                               "source": "abstract", "quote_verified": True},
            "task_setting": None, "contribution": None, "limitations": None, "full_text_needed": False,
        }]}
        assessment = ResearchPlanner(lambda _: response).assess_innovation_evidence(
            self.brief(), hypothesis(), [paper],
        )[0]
        self.assertEqual(assessment["core_mechanism"]["value"], "GIL")

    def test_empty_evidence_cannot_be_rejected_and_rejection_needs_direct_coverage(self):
        """空证据或未核验的相似主题不得支撑 REJECT。"""
        comparison = {"closest_work": ["P1"], "mechanism_overlap": "The mechanism is shared.",
                      "problem_solved": "The prior work addresses the same task.",
                      "research_gap": "No meaningful gap remains.", "difference_is_only_combination": True,
                      "no_meaningful_gap": True,
                      "distinguishing_experiment": "A comparison cannot distinguish the claims.",
                      "reasoning": "The core mechanism and target setting are directly covered."}
        response = {"decision": "REJECT", "similarity_score": 0.95,
                    "comments": "The core mechanism is covered by a cited work.",
                    "evidence_refs": [], "comparison": comparison}
        insufficient = ResearchPlanner(lambda _: response).review_innovation_novelty(
            self.brief(), hypothesis(), [], [{"evidence_id": "EV_001"}], {}, 1,
            evidence_status="INSUFFICIENT",
        )
        self.assertEqual(insufficient["decision"], "INSUFFICIENT_EVIDENCE")

        reference = {"paper_id": "P1", "title": "Prior mechanism"}
        weak_assessment = {"paper_id": "P1", "relevance": "MEDIUM",
                           "core_mechanism": {"quote_verified": True},
                           "task_setting": {"quote_verified": True}}
        weak = ResearchPlanner(lambda _: {**response, "evidence_refs": ["P1"]}).review_innovation_novelty(
            self.brief(), hypothesis(), [reference], [], {}, 1,
            paper_assessments=[weak_assessment], evidence_status="SUFFICIENT",
        )
        self.assertEqual(weak["decision"], "INSUFFICIENT_EVIDENCE")

        direct = {**weak_assessment, "relevance": "HIGH"}
        accepted_rejection = ResearchPlanner(lambda _: {**response, "evidence_refs": ["P1"]}).review_innovation_novelty(
            self.brief(), hypothesis(), [reference], [], {}, 1,
            paper_assessments=[direct], evidence_status="SUFFICIENT",
        )
        self.assertEqual(accepted_rejection["decision"], "REJECT")

        partial_overlap = {**response, "evidence_refs": ["P1"], "comparison": {
            **comparison, "no_meaningful_gap": False, "difference_is_only_combination": False,
        }}
        preserved_gap = ResearchPlanner(lambda _: partial_overlap).review_innovation_novelty(
            self.brief(), hypothesis(), [reference], [], {}, 1,
            paper_assessments=[direct], evidence_status="SUFFICIENT",
        )
        self.assertEqual(preserved_gap["decision"], "INSUFFICIENT_EVIDENCE")

        malformed_pass = ResearchPlanner(lambda _: {
            "decision": "PASS", "similarity_score": 0.2,
            "comments": "There may be a distinct contribution.", "evidence_refs": [],
            "comparison": None,
        }).review_innovation_novelty(
            self.brief(), hypothesis(), [reference], [], {}, 1,
            paper_assessments=[direct], evidence_status="SUFFICIENT",
        )
        self.assertEqual(malformed_pass["decision"], "INSUFFICIENT_EVIDENCE")

    def test_research_decision_requires_verified_refs_and_user_approval_to_switch(self):
        """ResearchDecision 引用必须已核验，跨假设路线必须交由用户批准。"""
        assessment = {"run_id": "research-0001-run-01", "verification_status": "VERIFIED",
                      "supporting_evidence_ids": ["evaluation-001"],
                      "contradicting_evidence_ids": [], "scientific_status": "INCONCLUSIVE"}
        payload = {"proposed_action": "SWITCH_HYPOTHESIS", "target_hypothesis_id": "H2",
                   "reason": "H2 remains viable after this branch loses support.",
                   "evidence_refs": ["evaluation-001"], "required_checks": ["BUDGET", "PROTOCOL"],
                   "user_approval_required": True}
        decision = ResearchPlanner(lambda _: payload).propose_research_decision(
            assessment, {"hypothesis_id": "H1"}, [{"hypothesis_id": "H2"}], [],
            {"remaining_wall_seconds": 90},
        )
        self.assertEqual(decision["status"], "PENDING_VALIDATION")
        self.assertEqual(decision["proposed_action"], "SWITCH_HYPOTHESIS")
        validate_artifact("research_decision", decision)

        bad = {**payload, "user_approval_required": False}
        with self.assertRaisesRegex(PlannerError, "用户批准"):
            ResearchPlanner(lambda _: bad).propose_research_decision(
                assessment, {"hypothesis_id": "H1"}, [{"hypothesis_id": "H2"}], [],
                {"remaining_wall_seconds": 90},
            )

    def test_pilot_output_is_clamped_and_schema_checked(self):
        """模型不能改变 Manager 传入的假设 ID、预算类型和实验来源。"""
        calls = iter([{
            "executor_id": "iris_knn", "dataset_ref": "sklearn.iris",
            "split_ref": "stratified-holdout-v1", "baseline_ref": "knn.raw",
            "method_ref": "knn.standardized", "evaluator_ref": "builtin.classification.v1",
            "primary_metric": "accuracy", "secondary_metrics": ["macro_f1"],
            "min_effect": 0.02, "seeds": [42],
            "resource_budget": {"max_wall_seconds": 60, "max_evaluator_calls": 2},
            "controls": {"same_data_split": True, "paired_seed": True},
            "promotion_conditions": ["Pilot clears the minimum effect."],
            "stop_conditions": ["Budget limit is reached."],
        }])
        result = ResearchPlanner(lambda _: next(calls)).design_pilot(
            self.brief(), hypothesis(), "2026-11-30-001", [
                {"executor_id": "iris_knn", "dataset_ref": "sklearn.iris",
                 "split_ref": "stratified-holdout-v1", "baseline_ref": "knn.raw",
                 "method_refs": ["knn.standardized"], "evaluator_ref": "builtin.classification.v1",
                 "metrics": ["accuracy", "macro_f1"]},
            ], "EXP001-H1", "PILOT",
        )
        self.assertEqual(result["hypothesis_id"], "H1")
        self.assertEqual(result["experiment_id"], "EXP001-H1")
        self.assertEqual(result["experiment_kind"], "PILOT")

    def test_generated_pilot_binds_only_registered_independent_control(self):
        """两组草案移除模型多写的对照，明确要求第三组时仍需独立登记及步骤。"""
        from scientist_core.research.resources import generated_entry
        from tests.test_innovation_workflow import innovative_hypothesis

        candidate = innovative_hypothesis("H1")
        entry = generated_entry(candidate)
        procedure = {"description": "Classifier", "steps": [
            {"operation": "fit_estimator", "method": "classifier", "input": ["training_fold"],
             "output": "model"},
            {"operation": "predict", "method": "classifier", "input": ["model", "evaluation_fold"],
             "output": "predictions"},
        ]}
        draft = {
            "control_ref": candidate["baseline_candidates"][0],
            "experimental_procedure": dict.fromkeys(("baseline", "candidate", "control"), procedure),
            "promotion_conditions": ["The confirmation effect exceeds the registered threshold."],
            "stop_conditions": ["Training cannot produce predictions."],
        }
        planner = ResearchPlanner(lambda _: dict(draft))
        result = planner.design_pilot(self.brief(), candidate, "2026-11-30-001", [entry], "EXP001-H1", "PILOT")
        self.assertNotIn("control_ref", result)
        self.assertNotIn("control", result["experimental_procedure"])
        self.assertIn("control", draft["experimental_procedure"])

        requested = ResearchBrief("比较简单填补、带缺失指示变量的方案和候选方法。", "machine-learning", {}, {})
        with self.assertRaisesRegex(PlannerError, "未登记该对照"):
            planner.design_pilot(requested, candidate, "2026-11-30-001", [entry], "EXP001-H1", "PILOT")
        candidate["baseline_candidates"].append("baseline_with_indicators")
        with self.assertRaisesRegex(PlannerError, "独立登记的 control_ref"):
            planner.design_pilot(requested, candidate, "2026-11-30-001", [entry], "EXP001-H1", "PILOT")
        draft.pop("control_ref")
        result = planner.design_pilot(requested, candidate, "2026-11-30-001", [entry], "EXP001-H1", "PILOT")
        self.assertEqual(result["control_ref"], "baseline_with_indicators")
        self.assertIn("control", result["experimental_procedure"])

    def test_pilot_procedure_repair_only_merges_affected_arms(self):
        """修订候选步骤时，即使模型同时返回基线，也应保留已审核的基线和实验条件。"""
        import json
        from scientist_core.research.resources import generated_entry
        from tests.test_innovation_workflow import innovative_hypothesis

        candidate = innovative_hypothesis("H1")
        entry = generated_entry(candidate)
        baseline = {"description": "Original baseline", "steps": [
            {"operation": "fit_estimator", "method": "classifier", "input": ["training_fold"],
             "output": "model"},
            {"operation": "predict", "method": "classifier", "input": ["model", "evaluation_fold"],
             "output": "predictions"},
        ]}
        revised = {**baseline, "description": "Corrected candidate"}
        draft = {"experimental_procedure": {"baseline": baseline, "candidate": baseline},
                 "promotion_conditions": ["Report confirmation effect."], "stop_conditions": ["Invalid input."]}
        repair = {"draft": draft, "issues": [{"issue_id": "method", "field": "draft.experimental_procedure.candidate.steps.0",
                                             "revision_example": "使用预先登记的分类器和参数"}]}
        decision = {"issue_id": "method", "decision": "adapt", "reason": "保留既有基线，仅澄清候选算法"}
        responses = []

        def reply(messages):
            self.assertEqual(json.loads(messages[-1]["content"])["editable_procedure_arms"], ["candidate"])
            return {"experimental_procedure": {"baseline": revised, "candidate": revised}, "revision_responses": [decision],
                    "promotion_conditions": ["New condition."]}

        spec = ResearchPlanner(reply).design_pilot(
            self.brief(), candidate, "2026-11-30-001", [entry], "EXP001-H1", "PILOT", protocol_feedback=repair,
            revision_responses=responses,
        )
        self.assertEqual(responses, [decision])
        self.assertNotIn("revision_responses", spec)
        self.assertEqual(spec["experimental_procedure"], {"baseline": baseline, "candidate": revised})
        self.assertEqual(spec["promotion_conditions"], draft["promotion_conditions"])

    def test_pilot_generic_procedure_issue_can_revise_full_draft(self):
        """审稿问题未定位到现有组时走完整草案修订，允许新增组和跨字段修改。"""
        from scientist_core.research.resources import generated_entry
        from tests.test_innovation_workflow import innovative_hypothesis

        candidate = innovative_hypothesis("H1")
        entry = generated_entry(candidate)
        procedure = {"description": "Original", "steps": []}
        draft = {"experimental_procedure": {"baseline": procedure, "candidate": procedure},
                 "promotion_conditions": ["Report confirmation effect."],
                 "stop_conditions": ["Invalid input."]}
        repair = {
            "draft": draft,
            "issues": [{"issue_id": "add-arm", "category": "protocol",
                        "field": "draft.experimental_procedure",
                        "reason": "需要增加新的对照方案。", "action": "增加新组及步骤。"}],
        }
        seen = {}

        def reply(messages):
            payload = json.loads(messages[-1]["content"])
            seen["editable"] = "editable_procedure_arms" in payload
            seen["system"] = messages[0]["content"]
            raise RuntimeError("停止在修订前检查")

        with self.assertRaisesRegex(PlannerError, "停止在修订前检查"):
            ResearchPlanner(reply).design_pilot(
                self.brief(), candidate, "2026-11-30-001", [entry], "EXP001-H1", "PILOT",
                protocol_feedback=repair, revision_responses=[],
            )
        self.assertFalse(seen["editable"])
        self.assertIn("当前分支可以修订 groups", seen["system"])

    def test_missing_indicator_study_rejects_missing_or_reused_baselines(self):
        """必需的两个基线在候选审查时登记，Pilot 禁止把指示对照当作创新方法。"""
        from scientist_core.research.resources import generated_entry
        from tests.test_innovation_workflow import innovative_hypothesis

        brief = ResearchBrief("比较简单填补、带缺失指示变量的方案和候选方法。", "machine-learning", {}, {})
        candidate = innovative_hypothesis("H1")
        valid_ids = set(candidate["related_evidence_ids"])
        with self.assertRaisesRegex(PlannerError, "未登记该对照"):
            ResearchPlanner._validate_hypothesis(candidate, valid_ids, brief)
        candidate["baseline_candidates"].append("baseline_with_indicators")
        candidate["method_candidates"] = ["baseline_with_indicators"]
        with self.assertRaisesRegex(PlannerError, "与两种填补对照不同"):
            ResearchPlanner._validate_hypothesis(candidate, valid_ids, brief)
        candidate["method_candidates"].append("new_candidate")
        checked = ResearchPlanner._validate_hypothesis(candidate, valid_ids, brief)
        entry = generated_entry(checked)
        planner = ResearchPlanner(lambda _: {"method_ref": "baseline_with_indicators"})
        with self.assertRaisesRegex(PlannerError, "把基线当作待检验方法"):
            planner.design_pilot(brief, checked, "2026-11-30-001", [entry], "EXP001-H1", "PILOT")

    def test_indicator_acronym_does_not_create_a_third_method(self):
        """原始 H1 的括号缩写仍是同一对照，带不同算法的修订可以继续。"""
        from scientist_core.research.resources import generated_entry
        from tests.test_innovation_workflow import innovative_hypothesis

        brief = ResearchBrief("比较简单填补、缺失指示变量和候选方法。", "machine-learning", {}, {})
        h = innovative_hypothesis("H1")
        indicator = "简单填补加缺失指示变量"
        h["baseline_candidates"] = ["简单填补（均值填补）", indicator]
        h["method_candidates"] = [indicator + "（MIMI）"]
        evidence = set(h["related_evidence_ids"])
        with self.assertRaisesRegex(PlannerError, "与两种填补对照不同"):
            ResearchPlanner._validate_hypothesis(h, evidence, brief)
        h["method_candidates"].append(indicator + "（模式子模型）")
        checked = ResearchPlanner._validate_hypothesis(h, evidence, brief)
        planner = ResearchPlanner(lambda _: {"method_ref": indicator + " (MIMI)"})
        with self.assertRaisesRegex(PlannerError, "把基线当作待检验方法"):
            planner.design_pilot(brief, checked, "2026-11-30-001", [generated_entry(checked)], "EXP001-H1", "PILOT")

    def test_endpoint_completion_accepts_unwrapped_and_repairs_wrong_construct(self):
        """允许直接返回终点对象，错误构念须反馈并重新校验。"""
        from tests.test_innovation_workflow import innovative_hypothesis
        idea = innovative_hypothesis("H1")
        endpoint = {"construct": "classification_performance", "metric": "accuracy",
                    "direction": "maximize", "measurement": "Fraction of correct predictions"}
        ids = set(idea["related_evidence_ids"])
        for initial in (endpoint, {"primary_endpoint": endpoint}):
            checked = ResearchPlanner(lambda _: initial)._complete_endpoint(idea, ids, self.brief())
            self.assertEqual(checked["primary_endpoint"], endpoint)
        replies = iter(({**endpoint, "construct": "feature_selection_stability"}, endpoint))
        planner = ResearchPlanner(lambda _: next(replies))
        self.assertEqual(planner._complete_endpoint(idea, ids, self.brief())["primary_endpoint"], endpoint)
        self.assertEqual(planner.calls, 2)
        with self.assertRaisesRegex(ContractError, "H1 的主终点补全失败"):
            ResearchPlanner(lambda _: {})._complete_endpoint(idea, ids, self.brief())

    def test_redundant_endpoint_lists_are_resolved_against_evaluator(self):
        """重复的主指标声明不会拦截候选，已提供的辅助指标继续保留。"""
        from tests.test_innovation_workflow import innovative_hypothesis

        candidate = innovative_hypothesis("H1")
        candidate["primary_endpoint"] = {
            "construct": "classification_performance", "metric": "accuracy",
            "direction": "maximize", "measurement": "Fraction of correct predictions",
        }
        candidate["secondary_endpoints"] = ["accuracy", "macro_f1"]
        candidate["generated_plan"]["metrics"]["macro_f1"] = {"recipe": "macro_f1", "direction": "maximize"}
        checked = ResearchPlanner._validate_hypothesis(
            candidate, set(candidate["related_evidence_ids"]), self.brief(),
        )
        self.assertEqual(checked["secondary_endpoints"], ["macro_f1"])

    def test_requested_report_metrics_survive_revision_without_replacing_primary_endpoint(self):
        """医学任务的五个报告指标与创新主终点同时登记，修订遗漏时补回。"""
        from scientist_core.research.generated_evaluator import validate_metrics
        from tests.test_innovation_workflow import innovative_hypothesis
        h = innovative_hypothesis("H1")
        h["generated_plan"]["dataset"].update(ref="sklearn.iris", source="builtin:sklearn.iris", target="target")
        h["dataset_candidates"] = ["sklearn.iris"]
        metrics = {"stability": {"recipe": "selection_stability_jaccard", "direction": "maximize"},
                   "minority_recall": {"recipe": "class_recall", "positive_label": 0, "direction": "maximize"}}
        h["generated_plan"]["metrics"] = metrics
        h["metric_candidates"] = list(metrics)
        h["primary_endpoint"] = {"construct": "feature_selection_stability", "metric": "stability",
                                 "direction": "maximize", "measurement": "Mean paired Jaccard score"}
        brief = ResearchBrief("至少报告 Accuracy、Macro-F1、Balanced Accuracy，并分析少数类 Precision、Recall 和重复划分下的波动。",
                              "machine-learning", {}, {})
        checked = ResearchPlanner._validate_hypothesis(h, set(h["related_evidence_ids"]), brief)
        revised = ResearchPlanner(lambda _: {"metrics": metrics}).revise_evaluation(checked, {}, brief)
        for item in (checked, {**checked, **revised}):
            registered = item["generated_plan"]["metrics"]
            self.assertEqual(set(registered), {"accuracy", "macro_f1", "balanced_accuracy", "minority_recall",
                                               "class_precision", "stability"})
            self.assertEqual(item["primary_endpoint"]["metric"], "stability")
            self.assertEqual(set(item["secondary_endpoints"]), set(registered) - {"stability"})
            self.assertEqual(registered["class_precision"]["positive_label"], 0)
            self.assertEqual(set(validate_metrics(registered, "classification")), set(registered))

    def test_reported_balanced_accuracy_does_not_imply_plain_accuracy(self):
        """明确区分均衡准确率与总体准确率；少数类编码不能猜测。"""
        from scientist_core.research.planner import _include_reporting_metrics
        plan = {"task_type": "classification", "metrics": {}}
        _include_reporting_metrics(plan, "至少报告 Balanced Accuracy。不需要报告 Accuracy。")
        self.assertEqual(set(plan["metrics"]), {"balanced_accuracy"})
        plan["metrics"].clear()
        _include_reporting_metrics(plan, "报告 Macro-F1，但不需要报告 Accuracy。")
        self.assertEqual(set(plan["metrics"]), {"macro_f1"})
        with self.assertRaisesRegex(PlannerError, "positive_label"):
            _include_reporting_metrics(plan, "报告少数类 Recall。")

    def test_rejects_analysis_without_approved_supervisor_result(self):
        """Planner 不分析 Worker 自报或隔离的结果。"""
        with self.assertRaisesRegex(PlannerError, "unverified"):
            ResearchPlanner(lambda _: {}).analyze_experiment(
                {"experiment_id": "EXP001-H1"}, {"verification_status": "QUARANTINED"}, {},
            )

    def test_assessment_repairs_invalid_citation_once(self):
        """允许模型更正一次错误引用，反复引用不存在记录仍然拒绝。"""
        import json
        spec = {"experiment_id": "EXP001-H1", "hypothesis_id": "H1", "experiment_kind": "PILOT"}
        record = {"verification_status": "VERIFIED", "run_id": "2026-12-01-001-EXP001-H1-R01",
                  "metrics": {}, "evaluation_ids": ["cell-A/evaluation_001"]}
        response = {"scientific_status": "INCONCLUSIVE", "recommended_action": "TERMINATE_INCONCLUSIVE",
                    "supporting_evidence_ids": [], "contradicting_evidence_ids": [],
                    "pilot_evidence_ids": ["unknown"], "limitations": ["Only one seed."],
                    "reasoning_summary": "Only one pilot result is available."}
        def revise(messages):
            context = json.loads(messages[-1]["content"])
            return {**response, "pilot_evidence_ids": context.get("citation_feedback", {}).get(
                "evaluation_ids", ["unknown"])}
        self.assertEqual(ResearchPlanner(revise).analyze_experiment(spec, record, {})["pilot_evidence_ids"],
                         record["evaluation_ids"])
        with self.assertRaisesRegex(PlannerError, "不存在"):
            ResearchPlanner(lambda _: dict(response)).analyze_experiment(spec, record, {})
        response.update(recommended_action="RUN_CONFIRMATION", pilot_evidence_ids=[])
        planner = ResearchPlanner(lambda messages: {**response, "pilot_evidence_ids":
            json.loads(messages[-1]["content"]).get("citation_feedback", {}).get("evaluation_ids", [])})
        self.assertEqual(planner.analyze_experiment(spec, record, {})["pilot_evidence_ids"], record["evaluation_ids"])
        self.assertEqual(planner.calls, 1)
        with self.assertRaisesRegex(PlannerError, "没有可核验"):
            ResearchPlanner(lambda _: dict(response)).analyze_experiment(spec, {**record, "evaluation_ids": []}, {})

    def test_assessment_scopes_pilot_and_confirmation_ids(self):
        """阶段字段由当前运行绑定，历史 Pilot ID 不能成为 Confirmation 引用。"""
        spec = {"experiment_id": "EXP001-H1", "hypothesis_id": "H1", "experiment_kind": "PILOT"}
        ids = [f"cell-{index}/evaluation_001" for index in range(6)]
        record = {"verification_status": "VERIFIED", "run_id": "2026-12-01-001-EXP001-H1-R01",
                  "metrics": {}, "evaluation_ids": ids}
        response = {"scientific_status": "INCONCLUSIVE", "recommended_action": "TERMINATE_INCONCLUSIVE",
                    "supporting_evidence_ids": ids[:1], "contradicting_evidence_ids": ids[1:2],
                    "limitations": [], "reasoning_summary": "Only the current experiment is assessed."}
        for kind, pilot_ids in (("PILOT", []), ("CONFIRMATION", []), ("CONFIRMATION", ["pilot/old"])):
            planner = ResearchPlanner(lambda _: {**response, "pilot_evidence_ids": pilot_ids})
            result = planner.analyze_experiment({**spec, "experiment_kind": kind}, record, {})
            self.assertNotIn("pilot_evidence_ids", result)
            self.assertEqual(result["supporting_evidence_ids"], ids[:1])
            self.assertEqual(result["contradicting_evidence_ids"], ids[1:2])
            self.assertEqual(planner.calls, 1)
        planner = ResearchPlanner(lambda _: {**response, "recommended_action": "RUN_CONFIRMATION"})
        self.assertEqual(planner.analyze_experiment(spec, record, {})["pilot_evidence_ids"], ids)
        self.assertEqual(planner.calls, 1)
        for field in ("supporting_evidence_ids", "contradicting_evidence_ids"):
            planner = ResearchPlanner(lambda _: {**response, field: ["pilot/old"], "pilot_evidence_ids": ["pilot/old"]})
            with self.assertRaisesRegex(PlannerError, "不存在"):
                planner.analyze_experiment({**spec, "experiment_kind": "CONFIRMATION"}, record, {})
            self.assertEqual(planner.calls, 2)

    def test_assessment_normalizes_null_optional_protocol_change(self):
        """OpenAI-compatible null for an omitted optional change request is normalized away."""
        response = {
            "scientific_status": "INCONCLUSIVE", "recommended_action": "TERMINATE_INCONCLUSIVE",
            "supporting_evidence_ids": [], "contradicting_evidence_ids": [],
            "limitations": ["A single pilot is preliminary."],
            "reasoning_summary": "The pilot does not provide enough evidence for confirmation.",
            "protocol_change_request": None,
        }
        result = ResearchPlanner(lambda _: response).analyze_experiment(
            {"experiment_id": "EXP001-H1", "hypothesis_id": "H1", "experiment_kind": "PILOT"},
            {"verification_status": "VERIFIED", "run_id": "2026-12-01-001-EXP001-H1-R01",
             "metrics": {}, "evaluation_ids": []}, {},
        )
        self.assertNotIn("protocol_change_request", result)


if __name__ == "__main__":
    unittest.main()
