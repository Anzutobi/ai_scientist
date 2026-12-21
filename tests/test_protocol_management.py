"""验证独立审稿、联网取证和局部分支阻断。"""
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import unittest
from unittest.mock import patch

from scientist_core.capabilities.search import Paper, SearchError, SearchReport
from scientist_core.contracts.loader import ContractError, load_schema, now_iso, read_json, write_json_atomic
from scientist_core.research.budget import CallRetryExhausted
from scientist_core.research.generated_worker import train
from scientist_core.research.manager import ExperimentManager
from scientist_core.research.protocol_management import ProtocolChangeRequested, ProtocolManagement, digest
from scientist_core.research.resources import GENERATED, generated_entry
from scientist_core.research.writer import build_writer_input
from tests.test_research_manager import FakePlanner, FakeSupervisor, experiment, plan_fixture

APPROVE = {"verdict": "APPROVED", "reason": "设计和已核对的证据支持有限范围的试验。",
           "issues": [], "evidence_refs": []}


class ProtocolTests(unittest.TestCase):
    """以独立模型替身验证实际的协议决策和版本文件。"""

    def setUp(self):
        """建立仓库外的研究记录，并提供本轮时间及实验预算。"""
        temporary = TemporaryDirectory(prefix="protocol-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.plan = plan_fixture()
        self.state = {"created_at": now_iso(), "output_layout": "by_hypothesis"}
        self.task = {"question": self.plan["research_question"], "domain": "ML", "constraints": {},
                     "budget": {"max_wall_minutes": 10, "max_cost_usd": 1, "max_experiment_cells": 12}}
        write_json_atomic(self.root / "plan/research_plan.v1.json", self.plan)
        write_json_atomic(self.root / "plan/recommendation.json", {
            "recommended_hypothesis_id": "H1", "reason": "试验优先覆盖 H1",
        })
        self.supervisor = FakeSupervisor()
        self.supervisor.evaluators = {
            "builtin.classification.v1": {"status": "APPROVED", "supported_metrics": [
                "accuracy", "macro_f1", "balanced_accuracy"]}
        }

    def manager(self, planner, reviewer):
        """用不同接口注入 Planner 和独立审稿人。"""
        protocol = ProtocolManagement(self.root, self.state, self.task, reviewer, "review-fixture")
        return ExperimentManager(self.root, self.state, self.task, planner, self.supervisor, protocol=protocol)

    def test_required_claim_evidence_reaches_supported_through_protocol_binding(self):
        """真实 Manager/Protocol 绑定与已核验结果可让确认性 Claim 得到 SUPPORTED。"""
        manager = self.manager(FakePlanner(), lambda _: APPROVE)
        tree = manager.run()
        self.assertEqual(tree["status"], "FEASIBILITY_COMPLETE")
        evidence = read_json(self.root / "research" / "claim_evidence.json")
        statuses = {item["hypothesis_id"]: item["status"] for item in evidence["hypotheses"]}
        self.assertEqual(statuses["H1"], "SUPPORTED")
        self.assertTrue(all(claim["status"] == "SUPPORTED" for claim in evidence["claims"]
                            if claim["hypothesis_id"] == "H1"))

    def test_contradicted_claim_prevents_manager_success_terminal_state(self):
        """数值结果反驳预登记 Claim 时，Manager 不能保留成功终态。"""
        class ContradictingSupervisor(FakeSupervisor):
            def execute(self, research_id, spec, directory, pilot_directory=None):
                result = super().execute(research_id, spec, directory, pilot_directory)
                result["metrics"].update(
                    baseline_accuracy=0.9, candidate_accuracy=0.8,
                    delta_accuracy=-0.1, improvement_accuracy=-0.1,
                    baseline_macro_f1=0.9, candidate_macro_f1=0.8,
                    delta_macro_f1=-0.1, improvement_macro_f1=-0.1,
                )
                return result

        supervisor = ContradictingSupervisor()
        supervisor.evaluators = self.supervisor.evaluators
        self.supervisor = supervisor
        tree = self.manager(FakePlanner(), lambda _: APPROVE).run()
        self.assertEqual(tree["status"], "INCONCLUSIVE")
        evidence = read_json(self.root / "research" / "claim_evidence.json")
        statuses = {item["hypothesis_id"]: item["status"] for item in evidence["hypotheses"]}
        self.assertEqual(statuses["H1"], "CONTRADICTED")
        self.assertEqual(next(item for item in tree["hypotheses"]
                             if item["hypothesis_id"] == "H1")["status"], "CONTRADICTED")

    def test_invalid_measurement_prevents_manager_success_terminal_state(self):
        """Claim 回执无效时，Manager 不能以确认成功终态结束。"""
        class MissingRegistrationSupervisor(FakeSupervisor):
            def execute(self, research_id, spec, directory, pilot_directory=None):
                result = super().execute(research_id, spec, directory, pilot_directory)
                (directory / "evaluator_registration.json").unlink()
                return result

        supervisor = MissingRegistrationSupervisor()
        supervisor.evaluators = self.supervisor.evaluators
        self.supervisor = supervisor
        tree = self.manager(FakePlanner(), lambda _: APPROVE).run()
        self.assertEqual(tree["status"], "INCONCLUSIVE")
        evidence = read_json(self.root / "research" / "claim_evidence.json")
        h1_plans = [plan for claim in evidence["claims"] if claim["hypothesis_id"] == "H1"
                    for plan in claim["plans"]]
        self.assertTrue(any(plan["status"] == "MEASUREMENT_INVALID" for plan in h1_plans))

    def test_protocol_blocked_manager_cannot_reach_reportable_success_stage(self):
        """候选协议被阻断或等待人工时，Writer 不能生成论文。"""
        def blocking_reviewer(messages):
            payload = json.loads(messages[-1]["content"])
            if payload.get("protocol_review_kind") in {"charter", "evaluation"}:
                return APPROVE
            return {"verdict": "NEEDS_REVISION", "reason": "阻断测试协议的固定缺陷。",
                    "issues": [{"issue_id": "blocking-protocol", "category": "protocol",
                                "field": "promotion_conditions", "reason": "测试用阻断缺陷。",
                                "action": "必须修订该字段"}], "evidence_refs": []}

        tree = self.manager(FakePlanner(), blocking_reviewer).run()
        self.assertIn(tree["status"], {"PROTOCOL_BLOCKED", "WAITING_HUMAN"})
        self.assertTrue(all(item["status"] == "BLOCKED_PROTOCOL"
                            for item in tree["hypotheses"]))
        write_json_atomic(self.root / "state.json", self.state)
        (self.root / "task.yaml").write_text(
            (Path(__file__).resolve().parents[1] / "configs/feasibility_task.yaml").read_text(
                encoding="utf-8"), encoding="utf-8")
        with self.assertRaisesRegex(ContractError, "not reached a reportable outcome"):
            build_writer_input(self.root)

    def test_outdated_charter_review_is_versioned_with_idea_phase_context(self):
        """新审查规则复核旧版 Charter，并说明创新候选在后续阶段生成。"""
        draft = {key: self.task[key] for key in ("question", "domain", "background", "constraints",
                                                  "budget", "deliverables", "dataset_input") if key in self.task}
        draft["integrity"] = ["保留失败记录", "隔离参考标签与训练输入", "独立计算评价指标"]
        write_json_atomic(self.root / "plan/research_mode.json", {"mode": "INNOVATION_DISCOVERY"})
        old = {"kind": "charter", "version": 1, "draft": draft, "draft_sha256": digest(draft),
               "prompt_version": "protocol-review-v2", "ruleset": "protocol-rules-v2",
               "verdict": "NEEDS_REVISION", "reason": "旧审查要求预先给出假设。", "issues": []}
        write_json_atomic(self.root / "research/protocols/charter-v001.json", old)

        def reviewer(messages):
            """核对修订后的 Charter 提示及程序验证上下文。"""
            self.assertIn("不要要求 Charter 预先包含", messages[0]["content"])
            request = json.loads(messages[-1]["content"])
            self.assertEqual(request["context"]["research_mode"], "INNOVATION_DISCOVERY")
            self.assertIn("registered evaluator", " ".join(request["context"]["integrity_enforcement"]))
            return APPROVE

        result = ProtocolManagement(self.root, self.state, self.task, reviewer,
                                    "review-fixture").charter()

        self.assertEqual(result["path"], "research/protocols/charter-v002.json")
        self.assertEqual(result["parent_sha256"], digest(old))
        self.assertEqual(read_json(self.root / "research/protocols/charter-v001.json"), old)

    def test_direct_experiment_blocks_any_non_requested_method_difference(self):
        """直接实验的登记执行配置只允许 Candidate 增加 StandardScaler。"""
        user_spec = {
            "executor_id": "sklearn.iris.v1", "dataset": "sklearn.iris",
            "baseline": {"method_ref": "classification.knn", "execution": {
                "estimator": "KNeighborsClassifier", "params": {"n_neighbors": 5, "weights": "uniform"},
                "standardize": False,
            }},
            "candidate": {"method_ref": "classification.scaled_knn", "execution": {
                "estimator": "KNeighborsClassifier", "params": {"n_neighbors": 5, "weights": "uniform"},
                "standardize": True,
            }},
            "primary_metric": "accuracy", "secondary_metrics": ["macro_f1"],
            "experiment_stages": ["PILOT", "CONFIRMATION"],
            "resolved_fields": {"split_ref": "paired-holdout-v1", "pilot_seeds": [42],
                                "confirmation_seeds": [42, 43, 44],
                                "estimator_params": {"n_neighbors": 5, "weights": "uniform"}},
            "defaults_used": {"seeds": {"pilot": [42], "confirmation": [42, 43, 44]}},
        }
        spec = {"executor_id": "sklearn.iris.v1", "dataset_ref": "sklearn.iris",
                "split_ref": "paired-holdout-v1", "baseline_ref": "classification.knn",
                "method_ref": "classification.scaled_knn", "primary_metric": "accuracy",
                "secondary_metrics": ["macro_f1"], "seeds": [42],
                "resource_budget": {"max_evaluator_calls": 2}, "experiment_kind": "PILOT"}
        problems = []
        ProtocolManagement._validate_user_experiment_config(spec, user_spec, problems)
        self.assertEqual(problems, [])

        user_spec["candidate"]["execution"]["params"]["weights"] = "distance"
        problems = []
        ProtocolManagement._validate_user_experiment_config(spec, user_spec, problems)
        self.assertEqual(problems[0]["field"], "method_config")

    def test_analysis_task_is_protocol_reviewed_and_bound_to_dataset_hash(self):
        calls = []

        def reviewer(messages):
            calls.append(json.loads(messages[-1]["content"])["protocol_review_kind"])
            return APPROVE

        protocol = ProtocolManagement(self.root, self.state, self.task, reviewer, "review-fixture")
        task = {
            "task_id": "audit-001", "research_id": "research-001", "hypothesis_id": None,
            "analysis_type": "dataset_audit", "parameters": {"max_actions": 4, "timeout_seconds": 30},
            "dataset_ref": "input:dataset",
        }
        dataset_hash = "a" * 64

        first = protocol.review_analysis(task, dataset_hash)
        second = protocol.review_analysis(task, dataset_hash)

        self.assertEqual(first["verdict"], "APPROVED")
        self.assertEqual(first, second)
        self.assertEqual(calls, ["charter", "analysis"])
        self.assertEqual(len(first["context"]["actions"]), 2)
        self.assertIn("留出集保留原始标签", first["context"]["downstream_use"])
        self.assertEqual(read_json(self.root / first["path"])["draft"]["dataset_sha256"], dataset_hash)

    def test_registered_quality_audit_does_not_require_model_approval(self):
        """固定统计 Skill 由控制器授权，后续仍须校验输入和回执。"""
        calls = []

        def reviewer(messages):
            calls.append(json.loads(messages[-1]["content"])["protocol_review_kind"])
            return APPROVE

        protocol = ProtocolManagement(self.root, self.state, self.task, reviewer, "review-fixture")
        spec = {"task_id": "audit-registered", "research_id": "research-001", "hypothesis_id": "H1",
                "analysis_type": "dataset_audit", "dataset_ref": "input:dataset",
                "parameters": {"max_actions": 2, "dataset_contract": {
                    "format": "csv", "task_type": "classification", "target": "label",
                }}}
        record = protocol.review_analysis(spec, "a" * 64)
        self.assertEqual(record["verdict"], "APPROVED")
        self.assertFalse(record["agent_reviewed"])
        self.assertEqual(calls, ["charter"])

    def test_scientific_revision_and_blocked_branch_do_not_consume_training_budget(self):
        """H1 待人工时继续 H2，H2 独立查证并重审后才执行。"""
        paper = Paper(title="A paper on evaluation protocols", authors=("Example Author",),
                      year=2024, doi="10.0000/protocol", url="https://example.org/paper",
                      abstract="Fixed holdout and class-aware metrics enable paired comparison.", venue="Example journal",
                      source="openalex")
        search = SearchReport("paired holdout validation", 2, ("openalex",), [paper], {"openalex": 1}, {}, now_iso())
        calls = []

        def reviewer(messages):
            """为不同假设给出独立决定，并在退修时核对收到的新草案。"""
            args = json.loads(messages[-1]["content"])
            kind, draft = args["protocol_review_kind"], args["draft"]
            calls.append(kind)
            if draft.get("hypothesis_id") == "H1":
                return {"verdict": "HUMAN_REVIEW_REQUIRED", "reason": "标签构念未获证据支持。",
                        "issues": [{"field": "metrics", "reason": "目标口径含混", "action": "请领域专家确认"}]}
            if kind == "evaluation" and "search" not in args:
                return {"verdict": "NEEDS_EVIDENCE", "reason": "需要核对配对划分。",
                        "search_query": "paired holdout validation"}
            if kind == "evaluation":
                source_id = args["evidence"][0]["paper_id"]
                self.assertTrue(source_id.startswith("review-"))
                return {**APPROVE, "evidence_refs": [source_id]}
            if kind == "experiment" and draft["experiment_kind"] == "PILOT" and "控制说明" not in draft["controls"]:
                return {"verdict": "NEEDS_REVISION", "reason": "需要补充配对控制说明。",
                        "issues": [{"field": "controls", "reason": "划分描述不足", "action": "明确相同的预处理"}]}
            if kind == "experiment" and args["context"].get("previous_issues"):
                return {**APPROVE, "resolutions": [
                    {"issue_id": item["issue_id"], "reason": "草案已明确两组沿用相同预处理与划分"}
                    for item in args["context"]["previous_issues"]
                ]}
            return APPROVE

        class RevisingPlanner(FakePlanner):
            """在第二版草案回应 Reviewer 的具体问题。"""

            def design_pilot(self, *args, **kwargs):
                """从审稿反馈修订控制字段。"""
                draft = super().design_pilot(*args, **kwargs)
                if kwargs.get("protocol_feedback"):
                    draft["controls"]["控制说明"] = "两组沿用同一预处理与数据划分。"
                return draft

        with patch("scientist_core.research.protocol_management.search_all", return_value=search) as lookup:
            manager = self.manager(RevisingPlanner(), reviewer)
            tree = manager.run()
            self.assertEqual(manager.run(), tree)
            lookup.assert_called_once()
        self.assertEqual(calls.count("charter"), 1)
        self.assertEqual(tree["hypotheses"][0]["status"], "BLOCKED_PROTOCOL")
        self.assertEqual(tree["status"], "FEASIBILITY_COMPLETE")
        self.assertEqual(tree["budget"]["cells_used"], 8)
        self.assertEqual(self.supervisor.runs, ["EXP001-H2", "EXP002-H2"])
        folder = self.root / "H2/protocols"
        rejected = read_json(folder / "experiment-v001.json")
        approved = read_json(folder / "experiment-v002.json")
        self.assertEqual(rejected["verdict"], "NEEDS_REVISION")
        self.assertEqual(approved["parent_sha256"], digest(rejected))
        profile = read_json(folder / "evaluation-v001.json")
        self.assertEqual(profile["search"]["status"], "FOUND")
        self.assertEqual(profile["evidence_refs"], [profile["evidence"][0]["paper_id"]])
        node = next(node for node in tree["nodes"] if node.get("spec"))
        manager.protocol.assert_active(node["spec"])
        approved["reason"] = "unauthorized edit"
        write_json_atomic(folder / "experiment-v002.json", approved)
        with self.assertRaisesRegex(ContractError, "已更改"):
            manager.protocol.assert_active(node["spec"])

    def test_crossref_fallback_respects_offline_constraint(self):
        """主要来源无结果时查询备用来源，离线任务不发起查询。"""
        paper = Paper(title="Adjusted Rand Index", authors=(), year=2020, doi="10.0000/ari",
                      url="https://doi.org/10.0000/ari", abstract="", venue=None, source="crossref")
        empty = SearchReport("Rand index", 2, ("openalex", "arxiv"), [], {}, {"openalex": "HTTP 429"}, now_iso())
        protocol = ProtocolManagement(self.root, self.state, self.task, lambda _: APPROVE, "review-fixture")
        with patch("scientist_core.research.protocol_management.search_all", return_value=empty) as primary, \
             patch("scientist_core.research.protocol_management.search_crossref", return_value=[paper]) as fallback:
            summary, evidence = protocol._search("Rand index")
            self.assertEqual(summary["sources"], ["openalex", "arxiv", "crossref"])
            self.assertEqual(evidence[0]["doi"], paper.doi)
            self.task["constraints"]["offline"] = True
            self.assertEqual(protocol._search("Rand index")[0]["status"], "UNAVAILABLE")
            primary.assert_called_once()
            fallback.assert_called_once()

    def test_fake_ari_formula_is_blocked_by_rules_and_cannot_consume_training_budget(self):
        """复现聚类问题，错误指标在激活前进入分支退修。"""
        config = {
            "task_type": "structured",
            "dataset": {"ref": "sklearn.wine", "format": "csv", "target": "target",
                        "source": "builtin:sklearn.wine"},
            "metrics": {"adjusted_rand_index": {
                "recipe": "mean_formula", "direction": "maximize", "formula": "abs(pred - target)",
                "checks": [{"targets": [0], "predictions": [0], "expected": 0}] * 2,
            }},
        }
        candidate = self.plan["hypotheses"][0]
        candidate.update(candidate_experiment_id=GENERATED, generated_plan=config,
                         dataset_candidates=["sklearn.wine"], baseline_candidates=["K-means"],
                         method_candidates=["DBSCAN"], metric_candidates=["adjusted_rand_index"])
        protocol = ProtocolManagement(self.root, self.state, self.task, lambda _: APPROVE, "review-fixture")
        report = protocol.evaluation(candidate, generated_entry(candidate), [], {})
        self.assertFalse(report["agent_reviewed"])
        self.assertEqual(report["verdict"], "NEEDS_REVISION")
        self.assertIn("同名计算配方", report["reason"])
        self.assertEqual(report["issues"][0]["field"], "generated_plan.metrics")

    def test_generated_evaluator_registration_is_explained_to_reviewer(self):
        """通用指标执行器按实验运行登记，协议上下文提供实现和校验凭据。"""
        config = {
            "task_type": "classification",
            "dataset": {"ref": "sklearn.iris", "format": "csv", "target": "target",
                        "source": "builtin:sklearn.iris"},
            "metrics": {"macro_f1": {"recipe": "macro_f1", "direction": "maximize"}},
        }
        candidate = self.plan["hypotheses"][0]
        candidate.update(candidate_experiment_id=GENERATED, generated_plan=config,
                         dataset_candidates=["sklearn.iris"], baseline_candidates=["simple.baseline"],
                         method_candidates=["simple.candidate"], metric_candidates=["macro_f1"])
        reviewed = []

        def reviewer(messages):
            reviewed.append(json.loads(messages[-1]["content"]))
            return APPROVE

        report = ProtocolManagement(self.root, self.state, self.task, reviewer, "review-fixture").evaluation(
            candidate, generated_entry(candidate), [], {},
        )
        runtime = report["context"]["runtime_evaluator"]
        self.assertEqual(runtime["evaluator_ref"], "generated.metrics.v1")
        self.assertEqual(runtime["registration_artifact"], "evaluator_registration.json")
        self.assertIn("runtime_evaluator", reviewed[-1]["context"])

        def reviewer_requires_extra_validation(messages):
            request = json.loads(messages[-1]["content"])
            if request["protocol_review_kind"] == "charter":
                return APPROVE
            return {"verdict": "NEEDS_REVISION", "reason": "要求重复验算评分", "issues": [
                {"issue_id": "duplicate-fixture", "category": "builtin_metric_validation",
                 "field": "generated_plan.metrics.macro_f1", "reason": "未提供手算样例", "action": "补手算"},
            ]}

        deferred = ProtocolManagement(
            self.root, self.state, self.task, reviewer_requires_extra_validation, "review-fixture-2",
        ).evaluation(candidate, generated_entry(candidate), [], {})
        self.assertEqual(deferred["verdict"], "APPROVED")
        self.assertEqual(deferred["suggestions"][0]["issue_id"], "duplicate-fixture")

    def test_minority_label_review_respects_complete_binary_counts(self):
        """实测 H3 错误要求把 0 改回 1。复核只处置与完整审计冲突的改号意见。"""
        from tests.test_innovation_workflow import innovative_hypothesis
        candidate = innovative_hypothesis("H1")
        config = candidate["generated_plan"]
        config["dataset"].update(ref="sklearn.breast_cancer", source="builtin:sklearn.breast_cancer", target="target")
        candidate["dataset_candidates"] = [config["dataset"]["ref"]]
        candidate["metric_candidates"] = ["class_recall"]
        config["metrics"] = {"class_recall": {"recipe": "class_recall", "direction": "maximize", "positive_label": 0}}
        self.task["question"] = "研究少数类识别能力"
        field = "generated_plan.metrics.class_recall.positive_label"
        flip = {"issue_id": "wrong-flip", "field": field, "reason": "Class 1 is the minority.",
                "action": "Change positive_label to 1 in generated_plan.metrics.class_recall and in the top-level metrics definition."}
        other = {"issue_id": "coverage", "field": "primary_endpoint", "reason": "覆盖率定义不清", "action": "定义覆盖率"}
        def reviewer(messages):
            if json.loads(messages[-1]["content"])["protocol_review_kind"] == "charter":
                return APPROVE
            return {**APPROVE, "verdict": "NEEDS_REVISION", "issues": [flip, other]}
        protocol = ProtocolManagement(self.root, self.state, self.task, reviewer, "review-fixture")
        stats = {"sample_truncated": False, "class_counts_by_encoded_id": [212, 357]}
        def review(audit):
            return protocol.evaluation(candidate, generated_entry(candidate), [], {}, audit_statistics=audit)
        report = review(stats)
        self.assertEqual(report["context"]["verified_minority_fields"], {field: 0})
        self.assertEqual([i["issue_id"] for i in report["issues"]], ["coverage"])
        self.assertIn("audit_resolution", report["suggestions"][0])
        self.assertEqual(report["verdict"], "NEEDS_REVISION")
        self.assertNotIn("verified_minority_fields", review({**stats, "sample_truncated": True})["context"])
        self.assertNotIn("verified_minority_fields", review({**stats, "class_counts_by_encoded_id": [2, 2]})["context"])
        config["data_interventions"] = [{"type": "class_downsampling", "class_id": 1, "rate": .5,
                                         "scope": "training_fold", "mechanism": "stratified"}]
        self.assertNotIn("verified_minority_fields", review(stats)["context"])

    def test_evaluation_blocks_new_formula_and_preserves_registered_legacy(self):
        """新公式不能从评价协议直接注册，旧版已登记的公式仍可使用。"""
        from scientist_core.research.generated_evaluator import GeneratedEvaluator
        from scientist_core.research.metric_registry import expand_registered_metrics, publish_metric, registered_metrics

        quote = "Twice the true positives divided by twice the true positives plus errors."
        definition = {"recipe": "confusion_formula", "direction": "maximize", "paper_id": "PAPER_A",
                      "source_quote": quote, "positive_label": 1, "formula": "2*tp/max(1,2*tp+fp+fn)",
                      "checks": [{"targets": [1, 0], "predictions": [1, 0], "expected": 1},
                                 {"targets": [1, 1], "predictions": [1, 0], "expected": 2/3}]}
        evidence = [{"paper_id": "PAPER_A", "source_url": "https://example.org/study", "fields": {
            "metrics": [{"value": "F1", "quote": quote, "locator": "section 2", "evidence_level": "FULLTEXT_QUOTED"}]}}]
        config = {"task_type": "classification", "dataset": {"ref": "sklearn.iris", "format": "csv",
                  "target": "target", "source": "builtin:sklearn.iris"}, "metrics": {"class_one_f1": definition}}
        candidate = self.plan["hypotheses"][0]
        candidate.update(candidate_experiment_id=GENERATED, generated_plan=config, dataset_candidates=["sklearn.iris"],
                         metric_candidates=["class_one_f1"])
        entry = generated_entry(candidate)
        with patch.dict("os.environ", SCIENTIST_METRIC_REGISTRY=str(self.root / "registry")):
            protocol = ProtocolManagement(self.root, self.state, self.task, lambda _: APPROVE, "fixture")
            self.assertEqual(protocol.evaluation(candidate, entry, [], {})["verdict"], "NEEDS_REVISION")
            self.assertEqual(registered_metrics(), {})
            record = protocol.evaluation(candidate, entry, evidence, {})
            self.assertEqual(record["verdict"], "NEEDS_REVISION")
            self.assertEqual(registered_metrics(), {})
            self.assertIn("独立实现审核", record["reason"])
            publish_metric("class_one_f1", definition, "classification",
                           {"paper_id": "PAPER_A", "quote": quote, "locator": "section 2"}, "a" * 64)
            self.assertEqual(protocol.evaluation(candidate, entry, evidence, {})["verdict"], "APPROVED")
            resolved = expand_registered_metrics({**config, "metrics": registered_metrics()})
            score = GeneratedEvaluator({"candidate_id": "new-run", "targets": [1, 1, 0],
                                        "predictions": [1, 0, 1], "metric_definitions": resolved["metrics"]})
            self.assertEqual(score.score("class_one_f1"), 0.5)

    def test_novelty_full_text_reader_returns_quote_verified_paper_fields(self):
        """新颖性流程可读取高相关论文全文，并通过全文引句返回机制证据。"""
        from types import SimpleNamespace

        protocol = ProtocolManagement(self.root, self.state, self.task, lambda _: APPROVE, "review-fixture")
        record = SimpleNamespace(
            paper_key="doi:10.1000/example", title="Related method", url="https://example.org/paper",
            status="ok", provider="llm", methods=["Uncertainty-weighted sample selection"],
            baselines=["Empirical risk minimization"], datasets=["Medical tabular dataset"],
            metrics=["Balanced accuracy"],
            experimental_design=["Compared methods across stratified validation folds"],
            useful_methods=[], limitations=["Only one cohort was evaluated"],
            sections=[{"name": "Method", "text": "Method details."}], error=None,
            field_evidence=[
                {"field": "methods", "value": "Uncertainty-weighted sample selection",
                 "quote": "We select minority samples using predictive uncertainty.",
                 "locator": "section:Method"},
                {"field": "datasets", "value": "Medical tabular dataset",
                 "quote": "We evaluate a medical tabular dataset.", "locator": "section:Experiments"},
            ], fulltext_url="https://example.org/fulltext",
        )
        with patch("scientist_core.research.protocol_management.deep_read", return_value=record) as reader:
            rows = protocol.deep_read_related_works([{
                "paper_id": "review-paper-1", "title": "Related method", "year": 2024,
                "source_url": "https://example.org/paper", "abstract": "Short abstract.",
                "html_url": "https://example.org/fulltext", "source": "openalex",
            }])
        reader.assert_called_once()
        self.assertEqual(rows[0]["deep_read_status"], "ok")
        self.assertEqual(rows[0]["paper_id"], "review-paper-1")
        method = rows[0]["full_text_fields"]["methods"][0]
        self.assertEqual(method["quote"], "We select minority samples using predictive uncertainty.")
        self.assertEqual(method["evidence_level"], "FULLTEXT_QUOTED")

    def test_related_work_search_distinguishes_empty_results_from_unavailable_sources(self):
        """所有来源报错时标记不可用，至少一个成功响应空结果时才记录无命中。"""
        from types import SimpleNamespace

        protocol = ProtocolManagement(self.root, self.state, self.task, lambda _: APPROVE, "review-fixture")
        unavailable = SimpleNamespace(
            sources=("openalex", "arxiv"), errors={"openalex": "timeout", "arxiv": "connection reset"},
            papers=[],
        )
        with patch("scientist_core.research.protocol_management.search_all", return_value=unavailable), \
             patch("scientist_core.research.protocol_management.search_crossref",
                   side_effect=SearchError("crossref timeout")), \
             patch("scientist_core.research.protocol_management.remaining_seconds", side_effect=[30, 20]):
            status, papers = protocol.search_related_works("minority stability selection")
        self.assertEqual(status["status"], "UNAVAILABLE")
        self.assertFalse(papers)

        empty_result = SimpleNamespace(
            sources=("openalex", "arxiv"), errors={"arxiv": "connection reset"}, papers=[],
        )
        with patch("scientist_core.research.protocol_management.search_all", return_value=empty_result), \
             patch("scientist_core.research.protocol_management.search_crossref", return_value=[]), \
             patch("scientist_core.research.protocol_management.remaining_seconds", side_effect=[30, 20]):
            status, papers = protocol.search_related_works("minority stability selection")
        self.assertEqual(status["status"], "NO_RESULTS")
        self.assertFalse(papers)

    def test_no_approved_branch_is_distinct_from_scientific_negative(self):
        """全部评价待处理时，没有运行预留也没有科学结论。"""
        def reviewer(messages):
            """各分支等待人工厘清不同评价口径。"""
            if json.loads(messages[-1]["content"])["protocol_review_kind"] == "charter":
                return APPROVE
            return {"verdict": "HUMAN_REVIEW_REQUIRED", "reason": "缺乏标签定义。",
                    "issues": [{"field": "metrics", "reason": "标签未定义", "action": "人工确认标签"}]}

        tree = self.manager(FakePlanner(), reviewer).run()
        self.assertEqual(tree["status"], "WAITING_HUMAN")
        self.assertEqual(set(tree["pending_protocol_review"]["hypothesis_ids"]), {"H1", "H2"})
        self.assertEqual(tree["budget"]["cells_used"], 0)
        self.assertFalse(self.supervisor.runs)

    def test_scientific_pending_review_preserves_form_metadata(self):
        """Manager 暂缓科学协议时保留版本路径和问题，人工复核表单可据此生成。"""
        from scientist_core.research.human_review import load_review_form

        state = {**self.state, "run_id": self.plan["research_id"], "scientific_protocol_version": 1}

        class ScientificPlanner(FakePlanner):
            def design_scientific_protocol(self, brief, hypothesis, evidence, feedback=None, *, identity=None, **kwargs):
                return {"scientific_protocol": {
                    "research_question": brief.research_question,
                    "design": "固定划分上的配对比较。",
                    "claims": [{"id": "effect", "statement": "候选方法提升准确率。"}],
                    "sources": [{"id": "data", "description": "iris"}],
                    "groups": [{"id": "A", "description": "baseline"}, {"id": "B", "description": "candidate"}],
                    "measurements": [{"id": "accuracy", "name": "accuracy", "construct": "分类准确率",
                                      "operationalization": "独立留出集准确率", "claim_refs": ["effect"]}],
                    "procedure": ["在训练划分拟合", "在留出集评分"],
                    "analysis_plan": "配对差值。",
                }}

        def reviewer(messages):
            payload = json.loads(messages[-1]["content"])
            if payload["protocol_review_kind"] == "scientific":
                return {
                    "verdict": "HUMAN_REVIEW_REQUIRED", "reason": "设计需要研究者确认。",
                    "issues": [{"issue_id": "design_issue", "category": "design", "field": "procedure",
                                "reason": "步骤说明不足。", "action": "补充配对步骤。",
                                "severity": "blocking", "blocking_scope": ["PILOT", "CONFIRMATION"],
                                "human_input": {"question": "确认配对流程？", "description": "决定训练步骤。",
                                                "required": True}}],
                    "evidence_refs": [],
                    "execution_assessment": {"status": "UNSUPPORTED", "reason": "步骤尚无法映射。"},
                }
            return APPROVE

        protocol = ProtocolManagement(self.root, state, self.task, reviewer, "review-fixture")
        manager = ExperimentManager(self.root, state, self.task, ScientificPlanner(), self.supervisor,
                                    protocol=protocol)
        tree = manager.run()
        self.assertEqual(tree["status"], "WAITING_HUMAN")
        for hypothesis in tree["hypotheses"]:
            review = hypothesis["protocol_review"]
            self.assertEqual(review["kind"], "scientific")
            self.assertTrue(review["path"])
            self.assertEqual(review["issues"][0]["issue_id"], "design_issue")
        tree, form = load_review_form(self.root)
        self.assertTrue(form["candidates"])
        for candidate in form["candidates"]:
            self.assertEqual(candidate["kind"], "scientific")
            self.assertTrue(candidate["review_path"])
            self.assertIn("design_issue", {question["issue_id"] for question in candidate["questions"]})

    def test_only_one_terminal_edits_each_review_form(self):
        from scientist_core.research.human_review import review_form_session
        (self.root / "research").mkdir(exist_ok=True)
        with review_form_session(self.root):
            with self.assertRaisesRegex(ContractError, "另一个终端"):
                with review_form_session(self.root):
                    self.fail("同一表单不应由两个会话同时编辑")
        with review_form_session(self.root):
            self.assertTrue((self.root / "research/tree.json").exists() or (self.root / "research").is_dir())

    def test_optional_human_input_null_does_not_invalidate_review(self):
        """模型返回空的可选人工输入时，保留原阻塞意见。"""
        protocol = ProtocolManagement(self.root, self.state, self.task, lambda _: {
            **APPROVE, "verdict": "NEEDS_REVISION", "issues": [
                {"field": "controls", "reason": "检查配对", "action": "说明配对", "human_input": None},
            ],
        }, "review-fixture")
        result = protocol._ask({"protocol_review_kind": "experiment", "draft": {"experiment_kind": "PILOT"},
                                "context": {}, "evidence": []})
        self.assertEqual(result["verdict"], "NEEDS_REVISION")
        self.assertNotIn("human_input", result["issues"][0])

    @staticmethod
    def _human_answer(target, updates):
        """模拟将表单意见转换成 JSON Pointer 补丁的模型响应。"""
        return {"target": target, "updates": [
            {"issue_id": identifier, "path": path, "value": value, "reason": "研究者明确指定"}
            for identifier, path, value in updates
        ], "unresolved": [], "explanation": "按表单修改。"}

    def _submit_human_answers(self, fields):
        """通过和 CLI 相同的表单入口提交意见，停止其余候选。"""
        from scientist_core.research.human_review import load_review_form, save_review_form, submit_review_form

        tree, form = load_review_form(self.root)
        for candidate in form["candidates"]:
            identifier = candidate["hypothesis_id"]
            if identifier != "H1":
                form["answers"][identifier] = {"decision": "stop"}
            else:
                form["answers"][identifier] = {"decision": "continue", "fields": {
                    key: {"source": "user", "value": value} for key, value in fields.items()
                }}
        save_review_form(self.root, tree)
        return submit_review_form(self.root)

    def test_patch_validates_nested_arrays_types_and_conflicts_atomically(self):
        """在真实 Experiment Schema 中验证条件分支、本地引用及任意 JSON 参数。"""
        from scientist_core.research.human_constraints import apply_protocol_updates

        draft = experiment("PILOT", [42])
        draft["experimental_procedure"] = self._parameterized_procedure()
        parameters = "/experimental_procedure/candidate/steps/0/parameters"
        updates = [
            {"path": parameters + "/a~1b~0c/0", "value": 0.25},
            {"path": parameters + "/folds", "value": 3},
            {"path": parameters + "/optional", "value": None},
            {"path": "/controls/paired_seed", "value": False},
            {"path": "/stop_conditions", "value": ["Use the approved budget."]},
        ]
        schema = load_schema("experiment")
        patched = apply_protocol_updates(draft, updates, schema)
        self.assertIs(patched["controls"]["paired_seed"], False)
        self.assertEqual(patched["stop_conditions"], ["Use the approved budget."])
        self.assertEqual(patched["experimental_procedure"]["candidate"]["steps"][0]["parameters"],
                         {"a/b~c": [0.25], "folds": 3, "optional": None})
        expected = digest(draft)
        for invalid in (
            [{"path": "/seeds/1", "value": 8}],
            [{"path": "/seeds/01", "value": 8}],
            [{"path": "/seeds/0", "value": True}],
            [{"path": "/stop_conditions", "value": []}],
            [{"path": "/dataset_defintion", "value": {}}],
            [{"path": parameters + "/new_field", "value": False}],
            [{"path": parameters + "/a~2b", "value": 1}],
            [{"path": parameters, "value": "wrong type"}],
            [updates[0], {**updates[0], "value": 2}],
            [updates[0], {"path": parameters, "value": {}}],
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ContractError):
                apply_protocol_updates(draft, [updates[3], *invalid], schema)
            self.assertEqual(digest(draft), expected)

    @staticmethod
    def _parameterized_procedure():
        """提供可编译的训练和预测步骤，参数用于验证人工补丁。"""
        result = {}
        for arm, method in (("baseline", "knn.raw"), ("candidate", "knn.standardized")):
            result[arm] = {"description": method, "steps": [
                {"operation": "fit_estimator", "input": ["training_fold"], "output": "model",
                 "method": method, "parameters": {"a/b~c": [1.0], "folds": 5, "optional": True}},
                {"operation": "predict", "input": ["model", "evaluation_fold"], "output": "predictions",
                 "method": "predict"},
            ]}
        return result

    def _generated_first_candidate(self):
        """为 H1 登记可接受可执行实验步骤的通用 Python 后端。"""
        candidate = self.plan["hypotheses"][0]
        candidate.update(candidate_experiment_id=GENERATED, generated_plan={
            "task_type": "classification",
            "dataset": {"ref": "sklearn.iris", "source": "builtin:sklearn.iris",
                        "format": "csv", "target": "target"},
            "metrics": {"accuracy": {"recipe": "accuracy", "direction": "maximize"},
                        "macro_f1": {"recipe": "macro_f1", "direction": "maximize"}},
        })
        write_json_atomic(self.root / "plan/research_plan.v1.json", self.plan)
        return candidate

    def test_two_human_rounds_resume_on_versioned_draft_and_bind_final_hash(self):
        """真实表单和 Manager 两轮复审，覆盖复审前后各一次进程中断。"""
        budget = {"issue_id": "tuning-budget", "field": "experimental_procedure.candidate.steps.0.parameters",
                  "reason": "调参预算不明确", "action": "明确网格及内部交叉验证"}
        statistics = {"issue_id": "statistics", "field": "statistical_plan",
                      "reason": "统计方案不充分", "action": "选择显著性水平"}
        tuning = {"tau_grid": [1.0], "C_grid": [0.01, 0.1, 1.0, 10.0],
                  "tuning_config_count": 4, "inner_cv": {"folds": 3, "shuffle": False}}
        parameters = "/experimental_procedure/candidate/steps/0/parameters"
        self._generated_first_candidate()
        translations, reviews = [], []

        def reviewer(messages):
            data = json.loads(messages[-1]["content"])
            if "candidates" in data:
                return {"order": ["H1"], "reason": "优先已经审核的候选"}
            if "submission" in data:
                translations.append(data)
                ids = data["submission"]["answers"].keys()
                if "tuning-budget" in ids:
                    execution = self._human_answer("experiment", [
                        ("tuning-budget", parameters, tuning),
                        ("statistics", "/statistical_plan/alpha", 0.025),
                    ])
                    design = self._human_answer("hypothesis", [
                        ("tuning-budget", "/generated_plan/dataset/max_rows", 150),
                    ])
                    return {"patches": [execution, design], "explanation": "配对调参与数据上限。"}
                return self._human_answer("experiment", [(next(iter(ids)), "/statistical_plan/test", "sign_test")])
            draft, context = data["draft"], data["context"]
            if data["protocol_review_kind"] != "experiment" or draft.get("experiment_kind") != "PILOT":
                return APPROVE
            self.assertNotIn("resolution_request", data)
            if "human_review" not in context:
                return {**APPROVE, "verdict": "HUMAN_REVIEW_REQUIRED", "issues": [budget, statistics]}
            reviews.append(data)
            self.assertEqual(draft["experimental_procedure"]["candidate"]["steps"][0]["parameters"], tuning)
            self.assertEqual(draft["statistical_plan"]["alpha"], 0.025)
            self.assertEqual(draft["generated_plan"]["dataset"]["max_rows"], 150)
            self.assertEqual(context["approved_evaluation"]["generated_plan"], draft["generated_plan"])
            self.assertIn("human_draft_diff", context)
            if draft["statistical_plan"]["test"] == "sign_test":
                return {**APPROVE, "verdict": "NEEDS_REVISION", "issues": [budget]}
            if len(reviews) == 1:
                raise RuntimeError("simulated crash before Reviewer reply")
            return {**APPROVE, "verdict": "HUMAN_REVIEW_REQUIRED", "issues": [
                budget, {**statistics, "reason": "仅有一个配对设计适用当前比较条件", "action": "请选择符号检验",
                         "follow_up": {"previous_issue_id": "statistics", "previous_change": "alpha 调整至 0.025",
                                       "remaining_problem": "配对差分的分布假设仍欠支持",
                                       "why_insufficient": "显著性水平不决定检验的分布假设",
                                       "requested_change": "采用配对符号检验"}},
            ]}

        class ProcedurePlanner(FakePlanner):
            def design_pilot(self, *args, **kwargs):
                """正常生成第一份协议，确认实验沿用已审步骤。"""
                draft = super().design_pilot(*args, **kwargs)
                previous = args[6]
                if draft["hypothesis_id"] == "H1":
                    selected = args[1]
                    entry = generated_entry(selected)
                    draft.update({key: entry[key] for key in
                                  ("executor_id", "dataset_ref", "split_ref", "task_type",
                                   "baseline_ref", "evaluator_ref", "metric_directions")})
                    draft["generated_plan"] = selected["generated_plan"]
                if previous:
                    for key in ("experimental_procedure", "statistical_plan"):
                        draft[key] = previous[key]
                else:
                    draft["experimental_procedure"] = ProtocolTests._parameterized_procedure()
                return draft

        planner = ProcedurePlanner()
        manager = self.manager(planner, reviewer)
        tree = manager.run()
        self.assertEqual(tree["status"], "WAITING_HUMAN")
        self._submit_human_answers({"tuning-budget": "tau=[1.0], C=[0.01, 0.1, 1.0, 10.0]；内部三折，不打乱；最多使用 150 条数据",
                                    "statistics": "alpha=0.025"})
        with self.assertRaisesRegex(RuntimeError, "crash before Reviewer"):
            self.manager(planner, reviewer).run()
        folder = self.root / "H1/protocols"
        pending = read_json(folder / "experiment-v002.json")
        self.assertEqual(pending["verdict"], "PENDING_REVIEW")
        self.assertEqual(len(translations), 1)
        self.assertEqual(len(self.supervisor.runs), 0)

        tree = self.manager(planner, reviewer).run()
        self.assertEqual(tree["status"], "WAITING_HUMAN")
        second = read_json(folder / "experiment-v002.json")
        self.assertEqual(second["draft_sha256"], pending["draft_sha256"])
        self.assertEqual(set(second["resolved_issue_ids"]), {"tuning-budget", "statistics"})
        follow_up, = second["issues"]
        self.assertNotEqual(follow_up["issue_id"], statistics["issue_id"])
        self.assertEqual(follow_up["follow_up"]["previous_issue_id"], statistics["issue_id"])
        self.assertEqual(planner.designs, 2)
        submission = self._submit_human_answers({follow_up["issue_id"]: "使用配对符号检验"})
        candidate = submission["hypotheses"][0]["protocol_review"]["human_submission"]["candidate"]
        self.assertEqual(candidate["draft_sha256"], second["draft_sha256"])

        manager = self.manager(planner, reviewer)
        with patch.object(manager.protocol, "bind", side_effect=RuntimeError("crash after Reviewer")):
            with self.assertRaisesRegex(RuntimeError, "crash after Reviewer"):
                manager.run()
        final = read_json(folder / "experiment-v003.json")
        self.assertEqual(final["verdict"], "APPROVED")
        self.assertIn("tuning-budget", final["resolved_issue_ids"])
        review_count = len(reviews)
        result = self.manager(planner, reviewer).run()
        self.assertEqual(len(translations), 2)
        self.assertEqual(len(reviews), review_count)
        self.assertTrue(self.supervisor.runs)
        spec = next(node["spec"] for node in result["nodes"] if node.get("spec"))
        self.assertEqual(planner.designs, 3)
        self.assertEqual(spec["protocol_binding"]["draft_sha256"], final["draft_sha256"])
        self.assertEqual(final["parent_sha256"], digest(second))
        self.assertEqual(final["context"]["human_review"]["before_draft_sha256"], second["draft_sha256"])
        self.assertEqual(final["context"]["human_review"]["after_draft_sha256"], digest(final["draft"]))
        authority = result["hypotheses"][0]
        self.assertNotIn("human_field_constraints", authority)
        self.assertEqual(authority["generated_plan"], spec["generated_plan"])
        self.assertEqual(authority["generated_plan"]["metrics"], self.plan["hypotheses"][0]["generated_plan"]["metrics"])
        self.assertEqual(spec["statistical_plan"]["test"], "sign_test")
        self.assertEqual(spec["statistical_plan"]["alpha"], 0.025)
        self.assertEqual(spec["experimental_procedure"]["candidate"]["steps"][0]["parameters"], tuning)

    def test_human_draft_keeps_its_experiment_id_after_other_candidate_reserves(self):
        """候选等待人工期间其他分支可占用节点编号，恢复时使用已审实验标识。"""
        from scientist_core.research.execution import ExecutionError

        finding = {"issue_id": "budget", "field": "resource_budget.max_wall_seconds",
                   "reason": "预算待确认", "action": "确定秒数"}

        def reviewer(messages):
            data = json.loads(messages[-1]["content"])
            if "submission" in data:
                return self._human_answer("experiment", [("budget", "/resource_budget/max_wall_seconds", 60)])
            if "candidates" in data:
                return {"order": ["H1"], "reason": "唯一待审候选"}
            if (data["protocol_review_kind"] == "experiment" and data["draft"]["hypothesis_id"] == "H1"
                    and data["draft"]["experiment_kind"] == "PILOT" and "human_review" not in data["context"]):
                return {**APPROVE, "verdict": "HUMAN_REVIEW_REQUIRED", "issues": [finding]}
            return APPROVE

        execute = self.supervisor.execute

        def run_branch(research_id, spec, directory, pilot_directory=None):
            if spec["hypothesis_id"] == "H2":
                raise ExecutionError("FAILED_CONDITIONS", "其他候选已预留，但资源不可用")
            return execute(research_id, spec, directory, pilot_directory)

        planner = FakePlanner()
        with patch.object(self.supervisor, "execute", side_effect=run_branch):
            tree = self.manager(planner, reviewer).run()
            self.assertEqual(tree["status"], "WAITING_HUMAN")
            self.assertTrue(any(node.get("spec", {}).get("hypothesis_id") == "H2" for node in tree["nodes"]))
            self._submit_human_answers({"budget": "60 秒"})
            tree = self.manager(planner, reviewer).run()
        pilot = next(node for node in tree["nodes"] if node.get("spec", {}).get("hypothesis_id") == "H1")
        self.assertEqual(pilot["node_id"], pilot["spec"]["experiment_id"])
        self.assertTrue(pilot["run_id"].endswith(f"-{pilot['node_id']}-R01"))

    def test_evaluation_patch_resumes_and_is_final_before_first_experiment_design(self):
        """评价阶段直接改 Hypothesis，临时调用失败后从已提交表单恢复。"""
        self._generated_first_candidate()
        rounds, translations = [], []
        finding = {"issue_id": "data-limit", "field": "generated_plan.dataset.max_rows",
                   "reason": "需要明确数据上限", "action": "登记本次数据上限"}

        def reviewer(messages):
            data = json.loads(messages[-1]["content"])
            if "candidates" in data:
                return {"order": ["H1"], "reason": "优先明确上限的候选"}
            if "submission" in data:
                translations.append(data)
                if len(translations) == 1:
                    raise CallRetryExhausted("simulated temporary model outage")
                return self._human_answer("hypothesis", [
                    ("data-limit", "/generated_plan/dataset/max_rows", 120),
                ])
            if data["protocol_review_kind"] == "evaluation":
                rounds.append(data)
                if "human_review" not in data["context"]:
                    return {**APPROVE, "verdict": "HUMAN_REVIEW_REQUIRED",
                            "issues": [finding]}
                self.assertEqual(data["draft"]["generated_plan"]["dataset"]["max_rows"], 120)
            return APPROVE

        class FirstExperimentPlanner(FakePlanner):
            def design_pilot(self, *args, **kwargs):
                """在生成阶段确认收到的评价定义已通过人工修订。"""
                selected = args[1]
                if selected["generated_plan"]["dataset"]["max_rows"] != 120:
                    raise AssertionError("Planner received stale GeneratedPlan")
                raise RuntimeError("first experiment generation after evaluation approval")

        planner = FirstExperimentPlanner()
        self.assertEqual(self.manager(planner, reviewer).run()["status"], "WAITING_HUMAN")
        self._submit_human_answers({"data-limit": "最多 120 条"})
        paused = self.manager(planner, reviewer).run()
        self.assertEqual(paused["status"], "COMPONENT_PAUSED")
        self.assertNotIn("max_rows", paused["hypotheses"][0]["generated_plan"]["dataset"])
        with self.assertRaisesRegex(RuntimeError, "after evaluation approval"):
            self.manager(planner, reviewer).run()
        tree = read_json(self.root / "research/tree.json")
        self.assertEqual(tree["hypotheses"][0]["generated_plan"]["dataset"]["max_rows"], 120)
        self.assertEqual(len(translations), 2)
        self.assertEqual(len(rounds), 3)  # 两条候选的首审和 H1 的独立复审
        final = read_json(self.root / tree["hypotheses"][0]["evaluation_review"]["path"])
        self.assertEqual(final["resolved_issue_ids"], ["data-limit"])

    def test_clarification_reuses_unambiguous_answers_then_reports_platform_gap(self):
        """真正歧义仅重问该字段，固定 Worker 无法执行的补丁不得通过。"""
        from scientist_core.research.human_review import load_review_form

        findings = [
            {"issue_id": "parameter", "field": "experimental_procedure.candidate", "reason": "设置待定",
             "action": "选择网格"},
            {"issue_id": "budget", "field": "resource_budget.max_wall_seconds", "reason": "预算待定",
             "action": "设定秒数"},
        ]
        translations = []
        procedure = self._parameterized_procedure()["candidate"]

        def reviewer(messages):
            data = json.loads(messages[-1]["content"])
            if "candidates" in data:
                return {"order": ["H1"], "reason": "优先明确的候选"}
            if "submission" in data:
                translations.append(data)
                budget = self._human_answer("experiment", [("budget", "/resource_budget/max_wall_seconds", 60)])
                if len(translations) == 1:
                    budget["unresolved"] = [{"issue_id": "parameter", "reason": "需要具体网格"}]
                else:
                    self.assertEqual(data["submission"]["answers"]["budget"]["value"], "60 秒")
                    budget["updates"].append({"issue_id": "parameter", "path": "/experimental_procedure/candidate",
                                              "value": procedure, "reason": "指定候选步骤"})
                return budget
            if data["protocol_review_kind"] == "experiment":
                return {**APPROVE, "verdict": "HUMAN_REVIEW_REQUIRED", "issues": findings}
            return APPROVE

        class StudyPlanner(FakePlanner):
            def design_pilot(self, *args, **kwargs):
                """为固定 Worker 提供可比较的描述性步骤草案。"""
                draft = super().design_pilot(*args, **kwargs)
                draft["experimental_procedure"] = self.steps
                return draft

        planner = StudyPlanner()
        planner.steps = self._parameterized_procedure()
        planner.steps["candidate"]["steps"][0]["parameters"] = {"folds": 2}
        self.assertEqual(self.manager(planner, reviewer).run()["status"], "WAITING_HUMAN")
        self._submit_human_answers({"parameter": "用原来那种", "budget": "60 秒"})
        self.assertEqual(self.manager(planner, reviewer).run()["status"], "WAITING_HUMAN")
        _, clarification = load_review_form(self.root)
        self.assertEqual(set(clarification["answers"]["H1"]["fields"]), {"budget"})
        self.assertIn("需要具体网格", clarification["candidates"][0]["questions"][0]["reason"])
        self._submit_human_answers({"parameter": "使用五折网格", "budget": "60 秒"})
        failed = self.manager(planner, reviewer).run()
        self.assertEqual(failed["status"], "PROTOCOL_BLOCKED")
        self.assertEqual(failed["hypotheses"][0]["protocol_review"]["failure_category"], "platform_capability")
        self.assertEqual(failed["budget"]["cells_used"], 0)
        self.assertFalse(any(node.get("spec") for node in failed["nodes"]))

    def test_invalid_schema_and_stale_form_block_before_reservation(self):
        """补丁格式有限次修复，旧表单摘要不一致时拒绝解释或运行。"""
        finding = {"issue_id": "seed", "field": "seeds", "reason": "种子未确认", "action": "指定种子"}
        translations = []

        def reviewer(messages):
            data = json.loads(messages[1]["content"])
            if "submission" in data:
                translations.append(data)
                return self._human_answer("experiment", [("seed", "/seeds/0", "wrong type")])
            if data["protocol_review_kind"] == "experiment":
                return {**APPROVE, "verdict": "HUMAN_REVIEW_REQUIRED", "issues": [finding]}
            return APPROVE

        manager = self.manager(FakePlanner(), reviewer)
        self.assertEqual(manager.run()["status"], "WAITING_HUMAN")
        submitted = self._submit_human_answers({"seed": "17"})
        original = submitted["hypotheses"][0]["protocol_review"]["human_submission"]["candidate"]
        tree = self.manager(FakePlanner(), reviewer).run()
        self.assertEqual(len(translations), 3)
        self.assertEqual(tree["hypotheses"][0]["protocol_review"]["failure_category"], "schema")
        self.assertIn("/seeds/0", tree["hypotheses"][0]["failure_reason"])
        self.assertEqual(digest(read_json(self.root / original["review_path"])["draft"]), original["draft_sha256"])
        self.assertEqual(tree["budget"]["cells_used"], 0)

        original["draft_sha256"] = "0" * 64
        write_json_atomic(manager.path, submitted)
        stale = self.manager(FakePlanner(), reviewer).run()
        self.assertEqual(len(translations), 3)
        self.assertEqual(stale["hypotheses"][0]["protocol_review"]["failure_category"], "draft_binding")
        self.assertEqual(stale["budget"]["cells_used"], 0)

    def test_terminal_field_review_pause_resume_and_stop(self):
        """同批表单逐字段续填，终止的候选不进入解释、排序或实验。"""
        from contextlib import redirect_stdout
        from io import StringIO
        from scientist_core.study_cli import _protocol_form_dialog
        from scientist_core.research.human_review import load_review_form, validate_review_answers
        manager = self.manager(FakePlanner(), lambda _: APPROVE)
        tree = manager._initialize(self.plan)
        for h in tree["hypotheses"]:
            h.update(status="BLOCKED_PROTOCOL", protocol_review={"return_status": "QUEUED",
                     "kind": "experiment", "reason": "需要选择", "issues": [
                         {"issue_id": "metric", "field": "primary_metric", "reason": "需选择目标",
                          "action": "选择主指标", "revision_example": "总体准确率"},
                         {"issue_id": "fold", "field": "experimental_procedure", "reason": "折数待定",
                          "action": "确定折数", "human_input": {"question": "使用几折？", "description": "控制重采样",
                          "required": False, "recommended_value": "5 折"}}]})
        tree.update(status="WAITING_HUMAN", pending_protocol_review={"hypothesis_ids": ["H1", "H2"], "reason": "待复核"})
        write_json_atomic(manager.path, tree)
        with patch("sys.stdin.isatty", return_value=True), redirect_stdout(StringIO()) as output:
            with patch("builtins.input", side_effect=["c", "", "以召回率为主", "/pause"]):
                self.assertFalse(_protocol_form_dialog(self.root))
            self.assertIn("此项需要研究者明确作答", output.getvalue())
            _, form = load_review_form(self.root)
            self.assertEqual(form["answers"]["H1"]["fields"]["metric"]["source"], "user")
            with self.assertRaises(ContractError):
                validate_review_answers(form)
            with patch("builtins.input", side_effect=["", "x", "y"]):
                self.assertTrue(_protocol_form_dialog(self.root))
        resumed = read_json(manager.path)
        first, stopped = resumed["hypotheses"]
        self.assertEqual(stopped["status"], "USER_TERMINATED")
        self.assertEqual(first["protocol_review"]["human_submission"]["answers"]["fold"]["source"], "recommended")
        self.assertEqual(first["protocol_review"]["human_submission"]["answers"]["metric"]["value"], "以召回率为主")
        self.assertNotIn("human_submission", stopped["protocol_review"])

    def test_legacy_exhausted_evaluation_waits_for_its_own_review(self):
        """旧名单的确认仅影响已列候选；耗尽的评价候选在后续调度时单列。"""
        from scientist_core.research.manager import apply_user_research_decision
        manager = self.manager(FakePlanner(), lambda _: APPROVE)
        tree = manager._initialize(self.plan)
        first, second = tree["hypotheses"][:2]
        first.update(status="BLOCKED_PROTOCOL", protocol_review={"needs_manual_resolution": True,
                     "return_status": "QUEUED", "reason": "草案待修订"})
        second.update(status="BLOCKED_PROTOCOL", protocol_review={"needs_manual_resolution": False,
                      "return_status": "QUEUED", "exhausted_issue_ids": ["label"],
                      "path": f"{second['hypothesis_id']}/protocols/evaluation-v003.json",
                      "reason": "正类未确定"})
        tree.update(status="WAITING_HUMAN", current_hypothesis_id=None,
                    pending_protocol_review={"hypothesis_ids": [first["hypothesis_id"]], "reason": "旧名单"})
        write_json_atomic(manager.path, tree)
        resumed = apply_user_research_decision(self.root, "protocol-reviewed")
        a, b = resumed["hypotheses"][:2]
        self.assertEqual(a["status"], "QUEUED")
        self.assertEqual(b["status"], "BLOCKED_PROTOCOL")
        self.assertNotIn("resume_requested", b["protocol_review"])
        a.update(status="BLOCKED_PROTOCOL", protocol_review={})
        manager._advance(resumed)
        self.assertEqual(resumed["status"], "WAITING_HUMAN")
        self.assertEqual(resumed["pending_protocol_review"]["hypothesis_ids"], [b["hypothesis_id"]])
        self.assertEqual(resumed["budget"]["cells_used"], 0)

    def test_exhausted_charter_model_request_records_conditions_limit(self):
        """任务边界审查的模型请求耗尽重试后留下服务条件。"""
        class FailingCharter:
            def charter(self):
                raise CallRetryExhausted("最后失败条件：HTTP 503")

        manager = ExperimentManager(self.root, self.state, self.task, FakePlanner(), self.supervisor,
                                    protocol=FailingCharter())
        tree = manager.run()
        self.assertEqual(tree["status"], "CONDITIONS_LIMITED")
        self.assertIn("HTTP 503", tree["termination_reason"])
        self.assertTrue(all(item["status"] == "FAILED_CONDITIONS" for item in tree["hypotheses"]))

    def test_worker_can_request_revision_without_submitting_code(self):
        """Worker 按运行绑定提出请求，当前执行不提交预测或模型。"""
        import time

        (self.root / "code").mkdir()
        spec = {"generated_plan": {}, "baseline_ref": "baseline", "method_ref": "candidate",
                "task_type": "regression", "research_question": "Compare two regression methods.",
                "protocol_binding": {"version": 1}}

        def worker(messages, *, timeout):
            """确认 Worker 收到目前版本并给出变更请求。"""
            self.assertEqual(json.loads(messages[-1]["content"])["protocol_version"], 1)
            return {"protocol_change": {"reason": "Data fields absent",
                                        "field_path": "generated_plan.dataset.source",
                                        "proposed_value": "builtin:sklearn.iris"}}

        with self.assertRaises(ProtocolChangeRequested) as caught:
            train(self.root, spec, {}, {}, worker, time.monotonic() + 10, None, 1, None)
        self.assertEqual(caught.exception.request["arm"], "baseline")
        self.assertFalse((self.root / "worker_implementation.json").exists())

    def test_worker_request_creates_new_version_and_never_mutates_old_run(self):
        """记录 Worker 请求，Planner 修订后重新审稿并绑定新版本。"""
        supervisor = self.supervisor
        original = supervisor.execute
        invocations = []

        def execute(research_id, spec, directory, **kwargs):
            """首次运行请求改变可执行条件，后续模拟正常评估。"""
            invocations.append(spec)
            if len(invocations) == 1:
                raise ProtocolChangeRequested({"reason": "Paired code needs more time.",
                                               "field_path": "resource_budget.max_wall_seconds",
                                               "proposed_value": 150, "requested_by": "worker"})
            return original(research_id, spec, directory, **kwargs)

        supervisor.execute = execute

        class AmendmentPlanner(FakePlanner):
            """根据 Worker 报告修订预算内的运行时限。"""

            def design_pilot(self, *args, **kwargs):
                """为后续预实验生成调整后的独立草案。"""
                draft = super().design_pilot(*args, **kwargs)
                feedback = kwargs.get("protocol_feedback", {})
                if feedback.get("change_request"):
                    draft["resource_budget"]["max_wall_seconds"] = 150
                    draft["protocol_binding"] = args[6]["protocol_binding"]
                return draft

        manager = self.manager(AmendmentPlanner(), lambda _: APPROVE)
        tree = manager.run()
        nodes = [node for node in tree["nodes"] if node.get("spec")]
        self.assertEqual([node["status"] for node in nodes], ["AMENDMENT_REQUESTED", "VERIFIED", "VERIFIED"])
        self.assertEqual(tree["status"], "FEASIBILITY_COMPLETE")
        registered = read_json(self.root / invocations[0]["protocol_binding"]["path"])
        amended = read_json(self.root / invocations[1]["protocol_binding"]["path"])
        self.assertEqual(registered["draft"]["resource_budget"]["max_wall_seconds"], 120)
        self.assertEqual(amended["draft"]["resource_budget"]["max_wall_seconds"], 150)
        self.assertNotIn("protocol_binding", amended["draft"])
        self.assertEqual(amended["context"]["amendment"]["base_version"], 1)
        self.assertEqual(amended["context"]["amendment"]["requested_by"], "worker")

    def test_planner_can_request_a_reviewed_protocol_amendment(self):
        """Planner 的字段请求经 Validator 批准后才绑定到后续运行。"""
        class AmendmentPlanner(FakePlanner):
            def __init__(self):
                super().__init__()
                self.assessments = 0

            def design_pilot(self, *args, **kwargs):
                spec = super().design_pilot(*args, **kwargs)
                request = kwargs.get("protocol_feedback", {}).get("change_request")
                if request:
                    spec["resource_budget"]["max_wall_seconds"] = request["proposed_value"]
                return spec

            def analyze_experiment(self, *args, **kwargs):
                assessment = super().analyze_experiment(*args, **kwargs)
                self.assessments += 1
                if self.assessments == 1:
                    assessment.update(
                        recommended_action="REVISE_EXPERIMENT", scientific_status="INCONCLUSIVE",
                        supporting_evidence_ids=[],
                        protocol_change_request={
                            "field_path": "resource_budget.max_wall_seconds",
                            "reason": "下一轮配对实验需要更长执行时间。",
                            "proposed_value": 150,
                        },
                    )
                return assessment

        manager = self.manager(AmendmentPlanner(), lambda _: APPROVE)
        tree = manager.run()
        nodes = [node for node in tree["nodes"] if node.get("spec")]
        self.assertEqual(tree["status"], "FEASIBILITY_COMPLETE")
        self.assertEqual([node["spec"]["experiment_kind"] for node in nodes],
                         ["PILOT", "PILOT", "CONFIRMATION"])
        amendment = read_json(self.root / nodes[1]["spec"]["protocol_binding"]["path"])
        self.assertEqual(amendment["context"]["amendment"]["requested_by"], "planner")
        self.assertEqual(amendment["context"]["amendment"]["request"]["proposed_value"], 150)
        self.assertEqual(amendment["draft"]["resource_budget"]["max_wall_seconds"], 150)

    def test_same_amendment_is_rejected_after_two_requests(self):
        """相同字段从同一旧值改成同一新值最多能申请两次。"""
        manager = self.manager(FakePlanner(), lambda _: APPROVE)
        tree = manager._initialize(self.plan)
        candidate = tree["hypotheses"][0]
        base = experiment("PILOT", [42])
        request = {"requested_by": "planner", "field_path": "resource_budget.max_wall_seconds",
                   "reason": "为配对实验延长执行时间。", "proposed_value": 150}
        first = manager._record_amendment(tree, candidate, request, base, 0)
        second = manager._record_amendment(tree, candidate, request, base, 0)
        self.assertEqual((first["request_count"], second["request_count"]), (1, 2))
        with self.assertRaisesRegex(ContractError, "超过两次上限"):
            manager._record_amendment(tree, candidate, request, base, 0)

    def test_protocol_generation_revisions_are_counted_per_issue(self):
        """同一问题沿用额度，同字段的新问题和其他候选独立计数。"""
        from scientist_core.research.manager import _hypothesis_for_planner

        manager = self.manager(FakePlanner(), lambda _: APPROVE)
        tree = manager._initialize(self.plan)
        candidate = tree["hypotheses"][0]
        candidate["protocol_revision_attempts"] = {"experiment:seeds": 1}
        manager._load_protocol_revision_state(tree)
        self.assertNotIn("protocol_revision_attempts", candidate)
        self.assertEqual(manager.protocol_revision_state["H1"]["experiment:seeds"], 1)
        review = {"kind": "experiment", "issues": [
            {"issue_id": "unpaired-split", "field": "controls", "reason": "缺少配对说明", "action": "补充说明"},
        ]}
        for _ in range(4):
            self.assertIsNotNone(manager._revision_feedback(tree, candidate, review))
        moved = {**review, "issues": [{**review["issues"][0], "field": "experimental_procedure",
                                       "reason": "两臂使用的划分不一致"}]}
        self.assertIsNone(manager._revision_feedback(tree, candidate, moved))
        other = {"kind": "experiment", "issues": [
            {"issue_id": "unshared-mask", "field": "controls", "reason": "缺失掩码不同", "action": "共享掩码"},
        ]}
        self.assertEqual(manager._revision_feedback(tree, candidate, other)["issues"][0]["attempts"], 1)
        second_hypothesis = tree["hypotheses"][1]
        self.assertIsNotNone(manager._revision_feedback(tree, second_hypothesis, other))
        self.assertEqual(manager.protocol_revision_state["H1"]["experiment:unpaired-split"], 4)
        self.assertEqual(manager.protocol_revision_state["H1"]["experiment:unshared-mask"], 1)
        self.assertEqual(manager.protocol_revision_state["H2"]["experiment:unshared-mask"], 1)
        self.assertNotIn("protocol_revision_attempts", candidate)
        planner_hypothesis = _hypothesis_for_planner(candidate)
        self.assertNotIn("node_type", planner_hypothesis)
        self.assertNotIn("status", planner_hypothesis)
        self.assertEqual(tree["protocol_revision_state"], manager.protocol_revision_state)

    def test_identical_pilot_draft_gets_targeted_feedback_then_simplification(self):
        """连续复用同份审核时保留问题，草案变更或人工恢复后重新审核。"""
        manager = self.manager(FakePlanner(), lambda _: APPROVE)
        tree = manager._initialize(self.plan)
        candidate = tree["hypotheses"][0]
        review = {"kind": "experiment", "draft": {"experiment_kind": "PILOT"},
                  "path": "H1/protocols/experiment-v001.json", "version": 1, "input_sha256": "a" * 64,
                  "issues": [{"issue_id": "threshold", "field": "experimental_procedure.candidate",
                              "reason": "阈值不明", "action": "给出公式"}]}
        first = manager._revision_feedback(tree, candidate, review)
        self.assertNotIn("unchanged_fields", first)
        second = manager._revision_feedback(tree, candidate, review)
        self.assertEqual(second["unchanged_fields"], ["experimental_procedure.candidate"])
        self.assertTrue(tree["events"][-1]["unchanged_draft"])
        self.assertIsNone(manager._revision_feedback(tree, candidate, review))
        self.assertEqual(manager.protocol_revision_state["H1"]["experiment:PILOT:threshold"], 2)
        updated = {**review, "path": "H1/protocols/experiment-v002.json", "input_sha256": "b" * 64}
        self.assertNotIn("unchanged_fields", manager._revision_feedback(tree, candidate, updated))
        manager._save(tree, "USER_PROTOCOL_REVIEW_RECORDED", tree["research_id"])
        self.assertNotIn("unchanged_fields", manager._revision_feedback(tree, candidate, updated))

    def test_revision_claim_without_draft_change_is_repaired_then_escalated(self):
        """声称已采纳但字段未变时先定向修复一次，再次不改动就交人工裁定。"""
        manager = self.manager(FakePlanner(), lambda _: APPROVE)
        tree = manager._initialize(self.plan)
        candidate = tree["hypotheses"][0]
        review = {"kind": "experiment",
                  "draft": {"experiment_kind": "PILOT", "controls": {"same_mask": False},
                            "experimental_procedure": {"baseline": {}, "candidate": {}}},
                  "issues": [{"issue_id": "unshared-mask", "field": "controls",
                              "reason": "两臂使用不同缺失掩码", "action": "复用同一份掩码"}]}
        unchanged_spec = {**review["draft"], "experiment_id": "EXP999"}
        replies = [{"issue_id": "unshared-mask", "decision": "adopt", "reason": "已增加共享掩码"}]
        first = manager._revision_claim_dispute(tree, candidate, review, unchanged_spec, replies)
        self.assertFalse(first["escalate"])
        self.assertEqual(first["fields"], ["controls"])
        self.assertEqual(tree["events"][-1]["event"], "PROTOCOL_CLAIM_UNVERIFIED")
        second = manager._revision_claim_dispute(tree, candidate, review, unchanged_spec, replies)
        self.assertTrue(second["escalate"])
        self.assertIn("未变化", second["reason"])
        changed_spec = {**unchanged_spec, "controls": {"same_mask": True}}
        self.assertIsNone(manager._revision_claim_dispute(tree, candidate, review, changed_spec, replies))

        refusal = [{"issue_id": "unshared-mask", "decision": "reject", "reason": "执行器只支持两组"}]
        disputed = manager._revision_claim_dispute(tree, candidate, review, unchanged_spec, refusal)
        self.assertTrue(disputed["escalate"])
        self.assertIn("拒绝阻断性审稿意见", disputed["reason"])
        self.assertEqual(tree["events"][-1]["event"], "PROTOCOL_CLAIM_DISPUTED")
        # 拒绝但实际改动了相关字段时交给审稿判断，不触发人工升级。
        self.assertIsNone(manager._revision_claim_dispute(tree, candidate, review, changed_spec, refusal))

    def test_legacy_internal_state_is_filtered_from_planner_input(self):
        """旧版保存的内部字段不会进入严格的 Hypothesis Schema。"""
        from scientist_core.research.manager import _hypothesis_for_planner

        original = self.plan["hypotheses"][0]
        candidate = {**original, "status": "BLOCKED_PROTOCOL", "protocol_review": {"human_submission": {}},
                     "human_field_constraints": [{"path": "primary_endpoint"}], "resource_return_status": "QUEUED"}
        for key in ("status", "protocol_review", "human_field_constraints", "resource_return_status"):
            self.assertNotIn(key, _hypothesis_for_planner(candidate))
        self.assertEqual(_hypothesis_for_planner(candidate)["scientific_claims"], original["scientific_claims"])

    def test_reviewer_rechecks_previous_issue_on_revised_draft(self):
        """新草案交由独立审稿复核，解决后的问题保留在审查履历中。"""
        problem = {"issue_id": "unshared-mask", "category": "controls", "field": "controls",
                   "reason": "两臂使用不同缺失掩码", "action": "复用同一份掩码",
                   "severity": "blocking", "blocking_scope": ["PILOT", "CONFIRMATION"]}
        reviews = []

        def reviewer(messages):
            args = json.loads(messages[-1]["content"])
            if args["protocol_review_kind"] == "charter":
                return APPROVE
            reviews.append(args)
            if not args["draft"]["controls"]["same_mask"]:
                return {"verdict": "NEEDS_REVISION", "reason": problem["reason"], "issues": [problem]}
            self.assertEqual(args["context"]["previous_issues"], [problem])
            return {**APPROVE, "resolutions": [{"issue_id": "unshared-mask", "reason": "两臂使用同一份掩码"}]}

        protocol = ProtocolManagement(self.root, self.state, self.task, reviewer, "review-fixture")
        candidate = self.plan["hypotheses"][0]
        draft = {"experiment_kind": "PILOT", "controls": {"same_mask": False}}
        first = protocol.experiment(draft, candidate, {}, [], [], None, [])
        self.assertEqual(first["issues"], [problem])
        revised = {**draft, "controls": {"same_mask": True}}
        second = protocol.experiment(revised, candidate, {}, [], [], None, [])
        self.assertEqual(second["resolved_issue_ids"], ["unshared-mask"])
        self.assertEqual(second, protocol.experiment(revised, candidate, {}, [], [], None, []))
        self.assertEqual(len(reviews), 2)

    def test_review_example_and_planner_reply_are_checked_against_real_draft(self):
        """原样草案仍被退回；替代方案可凭实际改动与理由通过。"""
        finding = {"issue_id": "split", "category": "controls", "field": "controls",
                   "reason": "校准子集来源不清楚", "action": "隔离模型拟合和校准样本",
                   "revision_example": "留出开发集的 20% 作校准子集", "severity": "blocking",
                   "blocking_scope": ["PILOT"]}
        def reviewer(messages):
            request = json.loads(messages[-1]["content"])
            if request["protocol_review_kind"] == "charter":
                return APPROVE
            self.assertEqual(request["charter"]["question"], self.task["question"])
            ctx = request["context"]
            if ctx.get("planner_reply"):
                self.assertEqual(ctx["previous_issues"][0]["revision_example"], finding["revision_example"])
                if ctx["changed_draft_fields"]:
                    self.assertEqual(ctx["changed_draft_fields"], ["controls"])
                    self.assertEqual(ctx["planner_reply"][0]["decision"], "reject")
                    return {**APPROVE, "resolutions": [{"issue_id": "split", "reason": "折外预测已隔离校准"}]}
            return {**APPROVE, "verdict": "NEEDS_REVISION", "issues": [finding]}
        protocol = ProtocolManagement(self.root, self.state, self.task, reviewer, "review-fixture")
        draft = {"experiment_kind": "PILOT", "controls": {}}
        args = (self.plan["hypotheses"][0], {}, [], [], None, [])
        first = protocol.experiment(draft, *args)
        self.assertEqual(first["issues"][0]["revision_example"], finding["revision_example"])
        reply = {"issue_id": "split", "decision": "adopt", "reason": "使用固定校准子集"}
        unchanged = protocol.experiment(draft, *args, planner_reply=[reply])
        self.assertEqual(unchanged["verdict"], "NEEDS_REVISION")
        reply = {**reply, "decision": "reject", "reason": "样本少，改用训练折内的折外预测"}
        repaired = protocol.experiment({**draft, "controls": {"calibration": "out_of_fold"}},
                                       *args, planner_reply=[reply])
        self.assertEqual(repaired["verdict"], "APPROVED")
        self.assertEqual(repaired["resolved_issue_ids"], ["split"])

    def test_omitted_review_issue_stays_open_until_explicitly_resolved(self):
        """审稿人遗漏问题时保留阻断，明确复核后才关闭。"""
        finding = {"issue_id": "training-only", "field": "controls", "reason": "拟合范围不清楚",
                   "action": "仅使用训练折拟合"}
        responses = iter([
            {**APPROVE, "verdict": "NEEDS_REVISION", "issues": [finding]},
            APPROVE,
            APPROVE,
            {**APPROVE, "resolutions": [{"issue_id": "training-only", "reason": "已锁定训练折拟合"}]},
        ])

        def reviewer(messages):
            request = json.loads(messages[-1]["content"])
            return APPROVE if request["protocol_review_kind"] == "charter" else next(responses)

        protocol = ProtocolManagement(self.root, self.state, self.task, reviewer, "review-fixture")
        hypothesis = self.plan["hypotheses"][0]
        for revision in (1, 2, 3):
            draft = {"experiment_kind": "PILOT", "controls": {"revision": revision}}
            result = protocol.experiment(draft, hypothesis, {}, [], [], None, [])
            if revision == 2:
                self.assertEqual(result["verdict"], "NEEDS_REVISION")
                self.assertEqual(result["unaddressed_issue_ids"], ["training-only"])
                self.assertEqual(result["resolved_issue_ids"], [])
        self.assertEqual(result["verdict"], "APPROVED")
        self.assertEqual(result["resolved_issue_ids"], ["training-only"])

    def test_omitted_issue_is_confirmed_by_targeted_follow_up(self):
        """审稿人漏写 resolutions 时定向补问，而不是把同一问题再丢给用户。"""
        finding = {"issue_id": "training-only", "field": "controls", "reason": "拟合范围不清楚",
                   "action": "仅使用训练折拟合", "severity": "blocking",
                   "blocking_scope": ["PILOT"], "category": "protocol"}
        responses = iter([
            {**APPROVE, "verdict": "NEEDS_REVISION", "issues": [finding]},
            APPROVE,
            {**APPROVE, "resolutions": [{"issue_id": "training-only", "reason": "当前草案已限定训练折拟合"}]},
        ])

        def reviewer(messages):
            request = json.loads(messages[-1]["content"])
            return APPROVE if request["protocol_review_kind"] == "charter" else next(responses)

        protocol = ProtocolManagement(self.root, self.state, self.task, reviewer, "review-fixture")
        hypothesis = self.plan["hypotheses"][0]
        first = protocol.experiment({"experiment_kind": "PILOT", "controls": {"revision": 1}},
                                    hypothesis, {}, [], [], None, [])
        self.assertEqual(first["verdict"], "NEEDS_REVISION")
        second = protocol.experiment({"experiment_kind": "PILOT", "controls": {"revision": 2}},
                                     hypothesis, {}, [], [], None, [])
        self.assertEqual(second["verdict"], "APPROVED")
        self.assertIn("training-only", second["resolved_issue_ids"])

    def test_unapplied_human_value_is_a_rule_issue_even_if_reviewer_would_approve(self):
        """补丁记录与实物不一致时，必须定位字段并阻止批准。"""
        protocol = ProtocolManagement(self.root, self.state, self.task, lambda _: APPROVE, "review-fixture")
        hypothesis = self.plan["hypotheses"][0]
        patch = self._human_answer("experiment", [("budget", "/stop_conditions/0", "Approved limit.")])
        normalized = protocol._normalize_human_updates(patch, {"budget"}, "experiment")
        problems = []
        context = {"human_review": {"kind": "experiment", "patch": normalized}}
        draft = experiment("PILOT", [42])
        protocol._check_human_updates(hypothesis, draft, context, problems)
        review = protocol._review("experiment", draft, {}, [], problems, context)
        self.assertEqual(review["verdict"], "NEEDS_REVISION")
        self.assertEqual(context["implemented_human_issue_ids"], [])
        self.assertEqual(review["issues"][0]["field"], "/stop_conditions/0")

    def test_corrected_rule_issue_is_rechecked_by_code(self):
        """已修复的确定性问题留在历史中，避免审稿人沿用旧草案的错误。"""
        def reviewer(messages):
            args = json.loads(messages[-1]["content"])
            self.assertNotIn("previous_issues", args["context"])
            return APPROVE

        protocol = ProtocolManagement(self.root, self.state, self.task, reviewer, "review-fixture")
        candidate = self.plan["hypotheses"][0]
        draft = {"experiment_kind": "PILOT", "controls": {"same_mask": False}}
        problem = {"field": "controls", "reason": "未共享掩码", "action": "复用同一份掩码"}
        first = protocol.experiment(draft, candidate, {}, [], [problem], None, [])
        revised = {**draft, "controls": {"same_mask": True}}
        second = protocol.experiment(revised, candidate, {}, [], [], None, [])
        self.assertEqual(second["verdict"], "APPROVED")
        self.assertEqual(second["resolved_rule_issue_ids"], [first["issues"][0]["issue_id"]])

    def test_rule_failure_preserves_previous_semantic_findings(self):
        """程序退修夹在两次审稿之间时，仍保留上次审稿的未结问题。"""
        finding = {"issue_id": "unclear-control", "field": "controls", "reason": "未说明对照",
                   "action": "说明对照"}
        calls = []

        def reviewer(messages):
            request = json.loads(messages[-1]["content"])
            if request["protocol_review_kind"] == "charter":
                return APPROVE
            calls.append(request)
            if len(calls) == 1:
                return {**APPROVE, "verdict": "NEEDS_REVISION", "issues": [finding]}
            self.assertEqual(request["context"]["previous_review_version"], 1)
            self.assertEqual(request["context"]["previous_issues"][0]["issue_id"], "unclear-control")
            return {**APPROVE, "resolutions": [{"issue_id": "unclear-control", "reason": "已补充对照说明"}]}

        protocol = ProtocolManagement(self.root, self.state, self.task, reviewer, "review-fixture")
        hypothesis = self.plan["hypotheses"][0]
        for version in (1, 2, 3):
            draft = {"experiment_kind": "PILOT", "controls": {"revision": version}}
            issues = [{"field": "seeds", "reason": "无效种子", "action": "修正种子"}] if version == 2 else []
            result = protocol.experiment(draft, hypothesis, {}, [], issues, None, [])
        self.assertEqual(len(calls), 2)
        self.assertEqual(result["resolved_issue_ids"], ["unclear-control"])

    def test_controller_intervention_proof_does_not_block_valid_procedure(self):
        """控制器已有的注入与核验无需重复写在任一实验臂中。"""
        def reviewer(messages):
            args = json.loads(messages[-1]["content"])
            if args["protocol_review_kind"] == "charter":
                return APPROVE
            contract = args["context"]["controller_intervention_contract"]
            self.assertEqual(contract["mode"], "separate")
            self.assertIn("实际比例", contract["missingness"]["diagnostics"])
            return {**APPROVE, "verdict": "NEEDS_REVISION", "issues": [
                {"issue_id": "duplicate-mask-check", "category": "controller_intervention_proof",
                 "field": "experimental_procedure", "reason": "要求再检查控制器生成的掩码",
                 "action": "重写缺失注入核验"},
            ]}

        protocol = ProtocolManagement(self.root, self.state, self.task, reviewer, "review-fixture")
        draft = {"experiment_kind": "PILOT", "generated_plan": {
            "data_intervention_mode": "separate",
            "data_interventions": [{"type": "missingness", "mechanism": "MAR", "rate": .3, "scope": "both_folds"}],
        }}
        review = protocol.experiment(draft, self.plan["hypotheses"][0], {}, [], [], None, [])
        self.assertEqual(review["verdict"], "APPROVED")
        self.assertEqual(review["suggestions"][0]["issue_id"], "duplicate-mask-check")

    def test_missing_injection_check_is_deferred_to_controller_audit(self):
        """审稿意见只要求重复控制器已有的机制诊断时记为建议。"""
        def reviewer(messages):
            args = json.loads(messages[-1]["content"])
            if args["protocol_review_kind"] == "charter":
                return APPROVE
            return {"verdict": "NEEDS_REVISION", "reason": "请增加缺失机制诊断", "issues": [
                {"issue_id": "injection-diagnostic", "category": "protocol",
                 "field": "experimental_procedure", "reason": "缺失注入没有机制诊断步骤",
                 "action": "新增注入机制诊断"},
            ]}

        protocol = ProtocolManagement(self.root, self.state, self.task, reviewer, "review-fixture")
        draft = {"experiment_kind": "PILOT", "generated_plan": {
            "data_interventions": [{"type": "missingness", "mechanism": "MCAR", "rate": .2,
                                    "scope": "both_folds"}],
        }}
        review = protocol.experiment(draft, self.plan["hypotheses"][0], {}, [], [], None, [])
        self.assertEqual(review["verdict"], "APPROVED")
        self.assertEqual(review["issues"], [])
        self.assertEqual(review["suggestions"][0]["issue_id"], "injection-diagnostic")

    def test_arm_injection_request_needs_preflight_to_be_deferred(self):
        """有两折掩码试算时降级重复注入，同时保留候选方法的真实阻塞。"""
        duplicate = {
            "issue_id": "missing_injection_steps", "category": "experimental_procedure",
            "field": "experimental_procedure", "reason": "No injection step in the arms.",
            "action": "Add explicit steps for missingness injection at the beginning of each arm's procedure.",
        }
        undefined = {
            "issue_id": "candidate_method_undefined", "category": "method_definition",
            "field": "experimental_procedure.candidate", "reason": "The fitted model is underspecified.",
            "action": "Define how trees route rows with missing features.",
        }

        def reviewer(messages):
            if json.loads(messages[-1]["content"])["protocol_review_kind"] == "charter":
                return APPROVE
            return {**APPROVE, "verdict": "NEEDS_REVISION", "issues": [duplicate, undefined]}

        protocol = ProtocolManagement(self.root, self.state, self.task, reviewer, "review-fixture")
        hypothesis = self.plan["hypotheses"][0]
        condition = {"type": "missingness", "mechanism": "MCAR", "rate": .2, "scope": "both_folds"}
        draft = {"experiment_kind": "PILOT", "generated_plan": {"data_interventions": [condition]}}
        stats = {"feature_0": {"eligible": 10, "masked": 2, "observed_rate": .2}}
        preflight = [{"condition_index": 1, "seed": 42, "diagnostics": [
            {"condition": condition, "training_diagnostics": stats, "evaluation_diagnostics": stats},
        ]}]
        without = protocol.experiment(draft, hypothesis, {}, [], [], None, [])
        self.assertEqual(len(without["issues"]), 2)
        with_preflight = protocol.experiment(draft, hypothesis, {}, [], [], None, [], intervention_check=preflight)
        self.assertEqual(with_preflight["verdict"], "NEEDS_REVISION")
        self.assertEqual([item["issue_id"] for item in with_preflight["issues"]], [undefined["issue_id"]])
        self.assertEqual([item["issue_id"] for item in with_preflight["suggestions"]], [duplicate["issue_id"]])

    def test_evaluator_budget_distinguishes_cell_and_total(self):
        """多个干预条件各自占用训练单元，评分上限仍按单元计算。"""
        def reviewer(messages):
            args = json.loads(messages[-1]["content"])
            if args["protocol_review_kind"] == "charter":
                return APPROVE
            self.assertEqual(args["context"]["controller_evaluator_budget"],
                             {"calls_per_cell": 2, "cells": 4, "total_scoring_calls": 8})
            return {**APPROVE, "verdict": "NEEDS_REVISION", "issues": [{
                "issue_id": "cell-budget", "category": "per_cell_evaluator_budget",
                "field": "resource_budget.max_evaluator_calls",
                "reason": "把 8 次总调用写入每个单元的上限", "action": "增加到 8",
            }]}

        protocol = ProtocolManagement(self.root, self.state, self.task, reviewer, "review-fixture")
        draft = {**experiment("PILOT", [42]), "executor_id": GENERATED, "generated_plan": {
            "data_intervention_mode": "separate",
            "data_interventions": [{"type": "missingness", "mechanism": "MCAR", "rate": rate,
                                    "scope": "both_folds"} for rate in (.15, .30)],
        }}
        review = protocol.experiment(draft, self.plan["hypotheses"][0], {}, [], [], None, [])
        self.assertEqual(review["verdict"], "APPROVED")
        self.assertEqual(review["suggestions"][0]["issue_id"], "cell-budget")

    def test_review_of_scoring_total_preserves_other_resource_and_algorithm_issues(self):
        """真实复测中的整轮次数误报可以降级，混合资源问题与算法缺陷仍待修。"""
        finding = {"issue_id": "calls", "category": "resource_budget", "field": "resource_budget",
                   "reason": "max_evaluator_calls 为 2，但每种条件需要评估三个方法，至少需要 18 次评估调用。",
                   "action": "增加 max_evaluator_calls 或减少实验条件。"}
        mixed = {**finding, "issue_id": "time", "reason": finding["reason"] + " 运行时间也可能不足。"}
        cells = {**finding, "issue_id": "cells", "action": "追加单元以覆盖整轮训练"}
        imputer = {**finding, "issue_id": "imputer", "field": "experimental_procedure.control.steps",
                   "reason": "留出折填补未引用训练折拟合的插补器", "action": "传递拟合产物"}
        def reviewer(messages):
            if json.loads(messages[-1]["content"])["protocol_review_kind"] == "charter":
                return APPROVE
            return {**APPROVE, "verdict": "NEEDS_REVISION", "issues": [finding, mixed, cells, imputer]}

        protocol = ProtocolManagement(self.root, self.state, self.task, reviewer, "review-fixture")
        draft = {**experiment("PILOT", [42]), "executor_id": GENERATED, "control_ref": "indicator",
                 "generated_plan": {"data_intervention_mode": "separate", "data_interventions": [
                     {"type": "missingness", "mechanism": mechanism, "rate": rate, "scope": "both_folds"}
                     for mechanism in ("MCAR", "MAR", "MNAR") for rate in (.15, .30)
                 ]}}
        review = protocol.experiment(draft, self.plan["hypotheses"][0], {}, [], [], None, [])
        self.assertEqual(review["context"]["controller_evaluator_budget"],
                         {"calls_per_cell": 2, "cells": 18, "total_scoring_calls": 36})
        self.assertEqual(review["verdict"], "NEEDS_REVISION")
        self.assertEqual([item["issue_id"] for item in review["suggestions"]], ["calls"])
        self.assertEqual([item["issue_id"] for item in review["issues"]], ["time", "cells", "imputer"])

    def test_omitted_controller_suggestion_stays_nonblocking_in_same_stage(self):
        """复审漏答控制器已负责的项目时，保留建议及其准入状态。"""
        finding = {"issue_id": "repeat-mask-check", "category": "controller_intervention_proof",
                   "field": "experimental_procedure", "reason": "希望在步骤中重复核验掩码",
                   "action": "重复核验"}
        responses = iter([{**APPROVE, "verdict": "NEEDS_REVISION", "issues": [finding]}, APPROVE])

        def reviewer(messages):
            request = json.loads(messages[-1]["content"])
            return APPROVE if request["protocol_review_kind"] == "charter" else next(responses)

        protocol = ProtocolManagement(self.root, self.state, self.task, reviewer, "review-fixture")
        hypothesis = self.plan["hypotheses"][0]
        draft = {"experiment_kind": "PILOT", "generated_plan": {"data_interventions": [
            {"type": "missingness", "mechanism": "MCAR", "rate": .2, "scope": "both_folds"},
        ]}}
        first = protocol.experiment(draft, hypothesis, {}, [], [], None, [])
        second = protocol.experiment({**draft, "controls": {"same_data_split": True}},
                                     hypothesis, {}, [], [], None, [])
        self.assertEqual(second["verdict"], "APPROVED")
        self.assertEqual(second["issues"], [])
        self.assertEqual(second["suggestions"], first["suggestions"])
        self.assertEqual(second["unaddressed_issue_ids"], ["repeat-mask-check"])

    def test_confirmation_issue_does_not_block_pilot(self):
        """同一个功效问题在 Pilot 存为建议，到确认阶段仍需解决。"""
        problem = {"issue_id": "stability-power", "category": "statistics", "field": "promotion_conditions",
                   "reason": "需要多种子评估稳定性", "action": "在确认实验使用重复评估",
                   "severity": "blocking", "blocking_scope": ["CONFIRMATION"]}

        def reviewer(messages):
            args = json.loads(messages[-1]["content"])
            if args["protocol_review_kind"] == "charter":
                return APPROVE
            if args["draft"]["experiment_kind"] == "CONFIRMATION":
                self.assertEqual(args["context"]["previous_issues"], [problem])
            return {"verdict": "NEEDS_REVISION", "reason": problem["reason"], "issues": [problem]}

        protocol = ProtocolManagement(self.root, self.state, self.task, reviewer, "review-fixture")
        candidate = self.plan["hypotheses"][0]
        pilot = protocol.experiment({"experiment_kind": "PILOT"}, candidate, {}, [], [], None, [])
        self.assertEqual(pilot["verdict"], "APPROVED")
        self.assertEqual(pilot["issues"], [])
        self.assertEqual(pilot["suggestions"], [problem])
        confirmation_spec = {"experiment_kind": "CONFIRMATION",
                             "statistical_plan": {"analysis_unit": "paired_seed", "test": "paired_t_test",
                                                  "alternative": "two-sided", "alpha": 0.05,
                                                  "confidence_level": 0.95, "effect_size": "cohen_dz",
                                                  "multiplicity_correction": "none"}}
        confirmation = protocol.experiment(confirmation_spec, candidate, {}, [], [], None, [])
        self.assertEqual(confirmation["verdict"], "NEEDS_REVISION")
        self.assertEqual(confirmation["issues"], [problem])
        self.assertEqual(confirmation["resolved_issue_ids"], [])

    def test_ambiguous_warning_is_clarified_without_losing_other_findings(self):
        """只澄清冲突的意见，保留其他问题，失败时进入人工复核。"""
        warning = {"issue_id": "sample-size", "field": "seeds", "reason": "确认时核对样本数",
                   "action": "复核确认结果", "severity": "warning", "blocking_scope": ["CONFIRMATION"]}
        leak = {"issue_id": "leak", "field": "experimental_procedure", "reason": "使用留出标签",
                "action": "移除训练中的留出标签"}
        for correction, expected in (({"severity": "blocking", "blocking_scope": ["CONFIRMATION"]},
                                      "NEEDS_REVISION"), ({"severity": "warning", "blocking_scope": ["PILOT"]},
                                                          "HUMAN_REVIEW_REQUIRED")):
            with self.subTest(expected=expected):
                def reviewer(messages):
                    args = json.loads(messages[-1]["content"])
                    if "protocol_review_kind" in args:
                        return {"verdict": "NEEDS_REVISION", "reason": "需要退修", "issues": [warning, leak]}
                    self.assertEqual([item["issue_id"] for item in args["issues"]], ["sample-size"])
                    return {"scopes": {"sample-size": correction}}

                protocol = ProtocolManagement(self.root, self.state, self.task, reviewer, "review-fixture")
                record = protocol._review("experiment", {"experiment_kind": "PILOT"}, {}, [], [], {})
                self.assertEqual(record["verdict"], expected)
                self.assertIn("leak", [item["issue_id"] for item in record["issues"]])
                self.assertEqual([item["issue_id"] for item in record["suggestions"]],
                                 ["sample-size"] if expected == "NEEDS_REVISION" else [])

    def test_reviewer_cannot_change_criterion_without_grounds(self):
        """审稿人反向修改同一问题的标准时保留最初要求及冲突证据。"""
        old = {"issue_id": "pilot-effect", "field": "promotion_conditions",
               "criterion": "Pilot 仅检查能否执行", "reason": "需要去除效果阈值", "action": "去除效果阈值"}
        responses = iter((old, {**old, "criterion": "Pilot 必须达到效果阈值", "action": "提高效果阈值"}))

        def reviewer(messages):
            args = json.loads(messages[-1]["content"])
            if args["protocol_review_kind"] == "charter":
                return APPROVE
            return {**APPROVE, "verdict": "NEEDS_REVISION", "issues": [next(responses)]}

        protocol = ProtocolManagement(self.root, self.state, self.task, reviewer, "review-fixture")
        candidate = self.plan["hypotheses"][0]
        draft = {"experiment_kind": "PILOT", "promotion_conditions": ["分数不低于对照"]}
        first = protocol.experiment(draft, candidate, {}, [], [], None, [])
        revised = {**draft, "promotion_conditions": ["程序正常结束"]}
        second = protocol.experiment(revised, candidate, {}, [], [], None, [])
        self.assertEqual(second["review_policy_version"], second["prompt_version"])
        self.assertEqual(second["criterion_conflicts"][0]["issue_id"], "pilot-effect")
        self.assertEqual(second["issues"], first["issues"])

    def test_reviewer_can_revise_criterion_when_addressed_step_changes(self):
        """数组中的步骤变化可作为审稿准则调整的依据。"""
        from scientist_core.research.protocol_management import field_value

        before = {"experimental_procedure": {"baseline": {"steps": [{"method": "mean"}]}}}
        after = {"experimental_procedure": {"baseline": {"steps": [{"method": "median"}]}}}
        self.assertEqual(field_value(before, "experimental_procedure.baseline.steps[0].method"), "mean")
        self.assertEqual(field_value(after, "experimental_procedure.baseline.steps.0.method"), "median")
        self.assertIsNone(field_value(after, "experimental_procedure.baseline.steps[-1].method"))

    def test_legacy_saved_revision_assessment_remains_readable(self):
        """旧版运行记录中的 REVISE_EXPERIMENT 无请求字段时仍可恢复。"""
        from scientist_core.contracts.loader import validate_artifact

        assessment = {
            "schema_version": 1, "assessment_id": "run-0001-assessment", "run_id": "run-0001",
            "experiment_id": "EXP0001-H1", "verification_status": "VERIFIED",
            "scientific_status": "INCONCLUSIVE", "metrics": {"delta_accuracy": 0.0},
            "supporting_evidence_ids": [], "contradicting_evidence_ids": [], "limitations": [],
            "recommended_action": "REVISE_EXPERIMENT", "reasoning_summary": "需要调整实验条件。",
        }
        validate_artifact("run_assessment", assessment)

    def test_exhausted_protocol_runs_one_simplification_then_awaits_review(self):
        """修订用尽时保留最小实验草案和剩余问题，且不预扣训练单元。"""
        from scientist_core.research.manager import apply_user_research_decision

        attempts = []

        class StuckPlanner(FakePlanner):
            def design_pilot(self, *args, **kwargs):
                spec = super().design_pilot(*args, **kwargs)
                feedback = kwargs.get("protocol_feedback", {})
                simplified = bool(feedback.get("simplification"))
                attempts.append(simplified)
                spec["experimental_procedure"] = {
                    "baseline": "Fit baseline on training data and predict.",
                    "candidate": f"Fit proposed model on training data, attempt {len(attempts)}.",
                }
                if simplified:
                    spec["min_effect"] = 0.0
                return spec

        def reviewer(messages):
            args = json.loads(messages[-1]["content"])
            if args["protocol_review_kind"] != "experiment":
                return APPROVE
            self.assertEqual(args["draft"]["min_effect"], 0.02)
            return {"verdict": "NEEDS_REVISION", "reason": "缺少复现步骤",
                    "issues": [{"issue_id": "mechanism-unspecified", "field": "experimental_procedure.candidate",
                                "reason": "缺少复现步骤", "action": "补明确公式"}]}

        manager = self.manager(StuckPlanner(), reviewer)
        tree = manager.run()
        self.assertEqual(attempts.count(True), 2)
        self.assertEqual(tree["status"], "WAITING_HUMAN")
        self.assertEqual(tree["budget"]["cells_used"], 0)
        self.assertEqual(tree["pending_protocol_review"]["hypothesis_ids"], ["H1", "H2"])
        self.assertEqual(tree["hypotheses"][0]["protocol_review"]["issues"][0]["issue_id"],
                         "mechanism-unspecified")
        revision = next(event for event in tree["events"] if event["event"] == "PROTOCOL_REVISION_REQUESTED")
        self.assertEqual(revision["review_stage"], "PILOT")
        self.assertEqual(revision["attempts_by_issue"], {"mechanism-unspecified": 1})
        self.assertIn("mechanism-unspecified 第 1 次", (self.root / "总览.md").read_text(encoding="utf-8"))
        resumed = apply_user_research_decision(self.root, "protocol-reviewed")
        self.assertEqual(resumed["status"], "RESEARCHING")
        self.assertEqual(resumed["hypotheses"][0]["status"], "QUEUED")
        self.assertEqual(resumed["events"][-1]["previous_attempts"]["H1"]["simplification:PILOT"], 1)
        feedback = manager._resume_experiment_feedback(resumed["hypotheses"][0], "PILOT")
        self.assertEqual(feedback["draft"]["hypothesis_id"], "H1")
        self.assertEqual(feedback["issues"][0]["issue_id"], "mechanism-unspecified")
        self.assertIsNone(manager._resume_experiment_feedback(resumed["hypotheses"][0], "CONFIRMATION"))

    def test_after_result_metrics_require_human_review_even_if_latest_run_failed(self):
        """任何已开放的结果都会约束后续改指标，包括已有失败试验时。"""
        candidate = self.plan["hypotheses"][0]
        protocol = ProtocolManagement(self.root, self.state, self.task, lambda _: APPROVE, "review-fixture")
        old = {"primary_metric": "accuracy"}
        record = protocol.experiment({"primary_metric": "macro_f1"}, candidate, {}, [], [],
                                     {"run_id": "failed", "spec": {"primary_metric": "accuracy"}},
                                     [{"run_id": "observed", "spec": old}])
        self.assertEqual(record["verdict"], "HUMAN_REVIEW_REQUIRED")
        self.assertEqual(record["context"]["amendment"]["affected_run_ids"], ["observed"])
