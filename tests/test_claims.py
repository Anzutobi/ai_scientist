"""Claim Registry、覆盖检查与确定性证据判定。"""
from __future__ import annotations

import json
import re
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from scientist_core.contracts.loader import ContractError, now_iso, read_json, write_json_atomic
from scientist_core.research import claims as claim_lib
from scientist_core.research.claim_evidence import evaluate_hypothesis, evaluate_tree, write_snapshot
from scientist_core.research.protocol_compiler import compile_protocol

HEX = "a" * 64


def plan(metric: str, *, stage: str = "CONFIRMATION", scope: str = "REGISTERED_SCIENTIFIC_CLAIM",
         tier: str = "CONFIRMATORY", rule: dict | None = None, producer: dict | None = None,
         input_source: str = "metric_value", role: str = "primary") -> dict:
    """构造一条测量方案。"""
    return {
        "metric": metric, "role": role, "required_for_claim": True, "required_stage": stage,
        "analysis_unit": "paired_seed", "input_source": input_source,
        "input_producer": producer or {"operation": "metric_only", "scope": "feature_matrix_only"},
        "aggregation": "paired_improvement",
        "decision_rule": rule or {"type": "confirmation_threshold", "metric": metric,
                                  "direction": "maximize", "minimum_effect": 0.02,
                                  "statistical_plan_ref": "statistical_plan"},
    }


def claim(identifier: str, plans: list[dict], *, scope: str = "REGISTERED_SCIENTIFIC_CLAIM",
          tier: str = "CONFIRMATORY", kind: str = "metric", aggregation: dict | None = None) -> dict:
    """构造一条主张；冻结 Registry 的 claim_id 使用 Hypothesis 命名空间。"""
    namespaced = identifier if re.match(r"^(?:H[1-9]|LEGACY_)", identifier) else f"H1-{identifier}"
    return {
        "claim_id": namespaced, "hypothesis_id": "H1",
        "statement": f"{identifier} 对应的科学主张需要独立证据判定。",
        "kind": kind, "evidence_kind": "metric", "evidence_tier": tier, "decision_scope": scope,
        "provenance": "PLANNER", "evidence_eligibility": "NEW_CONTRACT",
        "measurement_plans": plans,
        "aggregation_rule": aggregation or {"type": "all_required_evidence",
                                            "required_plan_indexes": list(range(len(plans)))},
    }


def hypothesis(claims: list[dict] | None) -> dict:
    payload = {"hypothesis_id": "H1", "status": "ACTIVE",
               "claim_aggregation": {"type": "all_required_claims",
                                     "required_claim_ids": [item["claim_id"] for item in claims or []]},
               "metric_candidates": sorted({plan["metric"] for item in claims or []
                                            for plan in item["measurement_plans"]})}
    if claims is not None:
        payload["claims"] = claims
    return payload


def scientific_hypothesis(claims: list[dict], *, status: str = "ACTIVE") -> dict:
    """构造只声明结构化科学主张、由代码编译注册表的假设。"""
    return {"hypothesis_id": "H1", "status": status, "scientific_claims": claims}


def spec() -> dict:
    return {
        "experiment_kind": "CONFIRMATION", "primary_metric": "balanced_accuracy",
        "secondary_metrics": ["selection_stability_jaccard"], "min_effect": 0.02,
        "metric_directions": {"balanced_accuracy": "maximize", "selection_stability_jaccard": "maximize"},
        "statistical_plan": {"analysis_unit": "paired_seed", "comparator": "baseline",
                             "test": "wilcoxon_signed_rank", "alternative": "greater", "alpha": 0.05,
                             "confidence_level": 0.95, "effect_size": "cohen_dz",
                             "multiplicity_correction": "none"},
        "experimental_procedure": {"candidate": {"steps": [{
            "operation": "custom", "input": ["training_fold", "training_labels"],
            "output": "selection_sets",
            "definition": ("repeated_subsampling inside training_fold; record selection_sets, resample_ids, "
                           "source_fold_id, training_fold_sha256 and selection_method_hash"),
            "diagnostics": ["selection_sets", "resample_ids", "source_fold_id",
                            "training_fold_sha256", "selection_method_hash"],
        }]}},
    }


def pilot_spec() -> dict:
    """Pilot 只做性能可行性检查，不要求 Confirmation 专用的稳定性输入。"""
    value = spec()
    value.update(experiment_kind="PILOT", secondary_metrics=[],
                 metric_directions={"balanced_accuracy": "maximize"})
    value.pop("statistical_plan", None)
    value["experimental_procedure"] = {"candidate": {"steps": [{
        "operation": "fit_estimator", "input": ["training_fold"], "output": "model"}]}}
    return value


def run_directory(root: Path, run_id: str = "EXP001-H1") -> Path:
    """写入 Supervisor 回执与评价器登记，供回执绑定使用。"""
    directory = root / "H1" / "runs" / run_id
    write_json_atomic(directory / "manifest.json", {
        "run_id": run_id, "status": "VERIFIED", "evaluation_ids": ["evaluation_001"],
        "protocol_sha256": HEX,
    })
    write_json_atomic(directory / "evaluator_registration.json", {
        "evaluator_ref": "generated.metrics.v1", "status": "APPROVED",
        "implementation_sha256": HEX,
    })
    write_json_atomic(directory / "resources" / "manifest.json", {"files": []})
    return directory


def node(kind: str, metrics: dict, *, status: str = "VERIFIED", hypothesis_id: str = "H1") -> dict:
    return {
        "node_id": f"EXP-{kind}", "node_type": "EXPERIMENT", "hypothesis_id": hypothesis_id,
        "run_id": f"EXP001-{hypothesis_id}" if kind == "PILOT" else f"EXP002-{hypothesis_id}",
        "status": status,
        "spec": {"experiment_kind": kind, "primary_metric": "balanced_accuracy",
                 "secondary_metrics": ["selection_stability_jaccard"],
                 "metric_directions": {"balanced_accuracy": "maximize",
                                       "selection_stability_jaccard": "maximize"},
                 "protocol_binding": {"status": "ACTIVE", "version": 5, "record_sha256": HEX}},
        "result": {"verification_status": "VERIFIED", "metrics": metrics,
                   "evaluation_ids": ["evaluation_001"]},
        "result_visibility": "OBSERVED",
    }


def confirmation_metrics(improvement: float, *, selection_sets: float | None = None) -> dict:
    metrics = {"baseline_balanced_accuracy": 0.9, "candidate_balanced_accuracy": 0.9 + improvement,
               "improvement_balanced_accuracy": improvement, "delta_balanced_accuracy": improvement}
    if selection_sets is not None:
        metrics.update({"baseline_selection_stability_jaccard": 0.4,
                        "candidate_selection_stability_jaccard": selection_sets,
                        "improvement_selection_stability_jaccard": selection_sets - 0.4})
    return metrics


class ClaimRegistryTests(unittest.TestCase):
    """注册表结构、冻结与版本化。"""

    def test_registry_builds_and_freezes_immutable_versions(self):
        """冻结版本不可覆盖；新版本保留父哈希与结果可见标记。"""
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            first = claim_lib.build_registry("research-001", [hypothesis([claim("C1", [plan("balanced_accuracy")])])])
            path, digest = claim_lib.freeze_registry(root, first)
            self.assertEqual(path, "plan/claims.v1.json")
            self.assertEqual(claim_lib.load_registry(root)["version"], 1)
            second = claim_lib.build_registry("research-001", [hypothesis([claim("C1", [plan("balanced_accuracy")])])],
                                              version=2, parent_sha256=digest, source="HUMAN_MIGRATION",
                                              change_reason="结果可见后调整阈值", results_visible_at_change=True)
            claim_lib.freeze_registry(root, second)
            self.assertEqual(claim_lib.load_registry(root)["version"], 2)
            self.assertTrue(claim_lib.load_registry(root)["results_visible_at_change"])
            with self.assertRaisesRegex(ContractError, "不能覆盖"):
                claim_lib.freeze_registry(root, first)

    def test_legacy_hypothesis_derives_historical_only_claim(self):
        """旧假设派生 LEGACY 主张，不能据此给出正式支持或反驳。"""
        legacy = hypothesis(None)
        registry = claim_lib.build_registry("research-001", [legacy], allow_legacy=True)
        entry = registry["hypotheses"][0]
        derived = entry["claims"][0]
        self.assertTrue(derived["legacy_unstructured"])
        self.assertEqual(derived["evidence_eligibility"], "HISTORICAL_ONLY")
        self.assertEqual(derived["provenance"], "LEGACY_DERIVED")
        self.assertEqual(derived["measurement_plans"][0]["decision_rule"]["type"], "descriptive")

    def test_ensure_frozen_registry_freezes_once_and_reuses_the_version(self):
        """Manager 启动时只冻结一次；恢复运行读取同一份注册表。"""
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            items = [hypothesis([claim("C1", [plan("balanced_accuracy")])])]
            first = claim_lib.ensure_frozen_registry(root, "research-001", items)
            second = claim_lib.ensure_frozen_registry(root, "research-001", items)
            self.assertEqual(first, second)
            self.assertTrue((root / "plan" / "claims.v1.json").is_file())

    def test_scientific_claims_compile_and_report_coverage(self):
        """Planner 声明的主张编译为注册表；覆盖统计区分结构化与 LEGACY 主张。"""
        registry = claim_lib.build_registry("research-001", [scientific_hypothesis([
            {"claim_id": "C1", "statement": "The candidate improves balanced accuracy.",
             "metric": "balanced_accuracy", "direction": "maximize",
             "required_stage": "CONFIRMATION", "minimum_effect": 0.02},
            {"claim_id": "C2", "statement": "Stability degradation stays within tolerance.",
             "metric": "selection_stability_jaccard", "direction": "maximize",
             "required_stage": "CONFIRMATION", "minimum_effect": -0.05, "role": "guardrail"},
        ])])
        self.assertEqual(registry["source"], "PLANNER")
        coverage = claim_lib.registry_coverage(registry)
        self.assertEqual(coverage["structured_claims"], 2)
        self.assertEqual(coverage["legacy_claims"], 0)
        guardrail = registry["hypotheses"][0]["claims"][1]["measurement_plans"][0]
        self.assertEqual(guardrail["decision_rule"]["minimum_effect"], -0.05)

    def test_ensure_frozen_registry_reports_legacy_coverage(self):
        """旧假设冻结时，覆盖统计把派生主张标为 LEGACY。"""
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            claim_lib.ensure_frozen_registry(root, "research-001", [hypothesis(None)], allow_legacy=True)
            summary = read_json(root / "plan" / "claim_registry_summary.json")
            self.assertEqual(summary["source"], "LEGACY_DERIVED")
            self.assertEqual(summary["legacy_ratio"], 1.0)

    def test_duplicate_claim_ids_are_rejected(self):
        """claim_id 在全计划唯一，避免写作与证据引用歧义。"""
        item = hypothesis([claim("C1", [plan("balanced_accuracy")])])
        duplicate = json.loads(json.dumps(item["claims"][0]))
        item["claims"] = [item["claims"][0], duplicate]
        with self.assertRaisesRegex(ContractError, "唯一"):
            claim_lib.build_registry("research-001", [item])

    def test_new_research_without_claims_cannot_fall_back_to_legacy(self):
        """新研究缺结构化主张时直接失败，只有显式允许的旧运行才派生 LEGACY。"""
        with self.assertRaisesRegex(ContractError, "不能自动降级"):
            claim_lib.build_registry("research-001", [hypothesis(None)])
        registry = claim_lib.build_registry("research-001", [hypothesis(None)], allow_legacy=True)
        self.assertEqual(registry["source"], "LEGACY_DERIVED")

    def test_required_for_claim_must_match_required_indexes(self):
        """required_for_claim 与 required_plan_indexes 只能有一种事实来源。"""
        item = claim("C1", [plan("balanced_accuracy"), plan("macro_f1")],
                     aggregation={"type": "all_required_evidence", "required_plan_indexes": [0]})
        with self.assertRaisesRegex(ContractError, "required_for_claim"):
            claim_lib.build_registry("research-001", [hypothesis([item])])

    def test_failure_derived_hypothesis_claim_ids_are_supported(self):
        """衍生假设使用 H1-R1 命名空间，Claim 与实验 Schema 必须接受。"""
        item = claim("H1-R1-C1", [plan("balanced_accuracy")])
        item["hypothesis_id"] = "H1-R1"
        entry = hypothesis([item])
        entry["hypothesis_id"] = "H1-R1"
        entry["claim_aggregation"] = {"type": "all_required_claims", "required_claim_ids": ["H1-R1-C1"]}
        claim_lib.validate_claim(item)
        registry = claim_lib.build_registry("research-001", [entry])
        self.assertEqual(registry["hypotheses"][0]["hypothesis_id"], "H1-R1")


class CoverageTests(unittest.TestCase):
    """协议编译期的测量方案覆盖检查。"""

    def test_selection_sets_require_producer_and_training_scope(self):
        """只写 selection_sets 不等于输入存在，必须核对流程与作用域。"""
        good = claim("C1", [plan("selection_stability_jaccard", input_source="selection_sets", producer={
            "operation": "repeated_subsampling", "scope": "training_fold_only", "minimum_resamples": 10,
            "required_outputs": ["selection_sets", "resample_ids", "source_fold_id"],
            "required_provenance": ["training_fold_sha256", "selection_method_hash"]})])
        self.assertEqual(claim_lib.coverage_issues(hypothesis([good]), spec(),
                                                   {"claims": [good], "claim_aggregation": {}}), [])
        broken = json.loads(json.dumps(good))
        broken["measurement_plans"][0]["input_producer"]["minimum_resamples"] = 1
        problems = claim_lib.coverage_issues(hypothesis([broken]), spec(),
                                             {"claims": [broken], "claim_aggregation": {}})
        self.assertTrue(any("至少需要 2 次重采样" in item["reason"] for item in problems))

    def test_missing_producer_step_is_blocked(self):
        """草案没有产生 selection_sets 的步骤时，协议不能通过。"""
        item = claim("C1", [plan("selection_stability_jaccard", input_source="selection_sets", producer={
            "operation": "repeated_subsampling", "scope": "training_fold_only", "minimum_resamples": 10,
            "required_outputs": ["selection_sets", "resample_ids", "source_fold_id"],
            "required_provenance": ["training_fold_sha256", "selection_method_hash"]})])
        bare = spec()
        bare["experimental_procedure"] = {"candidate": {"steps": [{"operation": "fit_estimator",
                                                                   "input": ["training_fold"],
                                                                   "output": "model"}]}}
        problems = claim_lib.coverage_issues(hypothesis([item]), bare,
                                             {"claims": [item], "claim_aggregation": {}})
        self.assertTrue(any("没有产生 selection_sets" in entry["reason"] for entry in problems))

    def test_confirmatory_claim_cannot_be_decided_in_pilot(self):
        """正式科学主张的测量阶段必须是 Confirmation。"""
        item = claim("C1", [plan("balanced_accuracy", stage="PILOT")])
        problems = claim_lib.coverage_issues(hypothesis([item]), spec(),
                                             {"claims": [item], "claim_aggregation": {}})
        self.assertTrue(any("CONFIRMATION" in entry["reason"] for entry in problems))

    def test_significance_rule_must_match_frozen_statistical_plan(self):
        """显著性规则必须引用与冻结计划一致的检验。"""
        rule = {"type": "significance", "metric": "balanced_accuracy", "direction": "maximize",
                "statistical_requirement": {"test": "paired_t_test", "alternative": "greater", "alpha": 0.05},
                "statistical_plan_ref": "statistical_plan"}
        item = claim("C1", [plan("balanced_accuracy", rule=rule)])
        problems = claim_lib.coverage_issues(hypothesis([item]), spec(),
                                             {"claims": [item], "claim_aggregation": {}})
        self.assertTrue(any("statistical_plan 不一致" in entry["reason"] for entry in problems))

    def test_descriptive_rule_cannot_judge_scientific_claim(self):
        """描述性规则只能登记探索性主张。"""
        rule = {"type": "descriptive", "metric": "balanced_accuracy", "direction": "maximize"}
        item = claim("C1", [plan("balanced_accuracy", rule=rule)])
        problems = claim_lib.coverage_issues(hypothesis([item]), spec(),
                                             {"claims": [item], "claim_aggregation": {}})
        self.assertTrue(any("描述性规则" in entry["reason"] for entry in problems))

    def test_compiler_reports_claim_coverage_check(self):
        """compile_protocol 把覆盖问题纳入确定性检查。"""
        item = claim("C1", [plan("selection_stability_jaccard", input_source="selection_sets", producer={
            "operation": "repeated_subsampling", "scope": "training_fold_only", "minimum_resamples": 10,
            "required_outputs": ["selection_sets", "resample_ids", "source_fold_id"],
            "required_provenance": ["training_fold_sha256", "selection_method_hash"]})])
        bare = spec()
        bare["experimental_procedure"] = {"candidate": {"steps": []}}
        compilation = compile_protocol(bare, hypothesis([item]), bare["metric_directions"],
                                       claim_entry={"claims": [item], "claim_aggregation": {}})
        check = next(row for row in compilation["checks"] if row["check"] == "claim_coverage")
        self.assertEqual(check["status"], "FAIL")
        self.assertNotEqual(check["issues"][0]["field"], "field")
        self.assertIn("claims.H1-C1", check["issues"][0]["field"])

    def test_confirmation_measurement_does_not_block_pilot(self):
        """Confirmation 专用的 selection_sets 不要求 Pilot 流程产生。"""
        item = claim("C1", [plan("selection_stability_jaccard", input_source="selection_sets", producer={
            "operation": "repeated_subsampling", "scope": "training_fold_only", "minimum_resamples": 10,
            "required_outputs": ["selection_sets", "resample_ids", "source_fold_id"],
            "required_provenance": ["training_fold_sha256", "selection_method_hash"]})])
        problems = claim_lib.coverage_issues(hypothesis([item]), pilot_spec(),
                                             {"claims": [item], "claim_aggregation": {}})
        self.assertEqual(problems, [])

    def test_pilot_stage_still_requires_declared_metric_and_producer(self):
        """Pilot 阶段自己的测量仍要指标声明和合法流程。"""
        item = claim("C1", [plan(
            "balanced_accuracy", stage="PILOT", scope="FEASIBILITY_ONLY", tier="PILOT",
            input_source="predictions",
            producer={"operation": "metric_only", "scope": "feature_matrix_only",
                      "required_outputs": ["predictions"]},
            rule={"type": "feasibility_threshold", "metric": "balanced_accuracy",
                  "direction": "maximize", "minimum_value": 0.8})])
        bare = pilot_spec()
        bare["experimental_procedure"] = {"candidate": {"steps": []}}
        problems = claim_lib.coverage_issues(hypothesis([item]), bare,
                                             {"claims": [item], "claim_aggregation": {}})
        self.assertTrue(any("没有产生 predictions" in entry["reason"] for entry in problems))


class EvidenceTests(unittest.TestCase):
    """确定性 Claim 判定与回执。"""

    def setUp(self):
        self.temporary = TemporaryDirectory(prefix="claims-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.state = {"output_layout": "by_hypothesis"}

    def registry(self, claims: list[dict], **kwargs) -> dict:
        return claim_lib.build_registry("research-001", [hypothesis(claims)], **kwargs)

    def test_claim_with_contradiction_and_missing_plan_is_inconclusive(self):
        """C1 被反驳而 C2 未执行时，假设是证据不完整，不是整体被反驳。"""
        c1 = claim("C1", [plan("balanced_accuracy")])
        c2 = claim("C2", [plan("selection_stability_jaccard")])
        registry = self.registry([c1, c2])
        run_directory(self.root, "EXP002-H1")
        tree = {"research_id": "research-001", "hypotheses": [hypothesis([c1, c2])],
                "nodes": [node("CONFIRMATION", confirmation_metrics(-0.03))]}
        evidence = evaluate_hypothesis(self.root, self.state, tree, tree["hypotheses"][0],
                                       registry, claim_lib.registry_sha256(registry))
        statuses = {item["claim_id"]: item["status"] for item in evidence["claims"]}
        self.assertEqual(statuses["H1-C1"], "CONTRADICTED")
        self.assertEqual(statuses["H1-C2"], "UNTESTED")
        self.assertEqual(evidence["hypothesis"]["status"], "INCONCLUSIVE")

    def test_pilot_only_evidence_waits_for_confirmation(self):
        """确认性主张只有 Pilot 证据时保持 PENDING_CONFIRMATION。"""
        c1 = claim("C1", [plan("balanced_accuracy")])
        registry = self.registry([c1])
        run_directory(self.root, "EXP001-H1")
        tree = {"research_id": "research-001", "hypotheses": [hypothesis([c1])],
                "nodes": [node("PILOT", confirmation_metrics(0.05))]}
        evidence = evaluate_hypothesis(self.root, self.state, tree, tree["hypotheses"][0],
                                       registry, claim_lib.registry_sha256(registry))
        self.assertEqual(evidence["claims"][0]["plans"][0]["status"], "PENDING_STAGE")
        self.assertEqual(evidence["claims"][0]["status"], "PENDING_CONFIRMATION")

    def test_guardrail_claim_prevents_supported_hypothesis(self):
        """主指标提升但守护指标超出容忍范围时，整体判定为被反驳。"""
        docs = [
            {"claim_id": "C1", "statement": "The candidate improves balanced accuracy.",
             "metric": "balanced_accuracy", "direction": "maximize",
             "required_stage": "CONFIRMATION", "minimum_effect": 0.02},
            {"claim_id": "C2", "statement": "Stability degradation stays within tolerance.",
             "metric": "selection_stability_jaccard", "direction": "maximize",
             "required_stage": "CONFIRMATION", "minimum_effect": -0.05, "role": "guardrail"},
        ]
        registry = claim_lib.build_registry("research-001", [scientific_hypothesis(docs)])
        run_directory(self.root, "EXP002-H1")
        tree = {"research_id": "research-001", "hypotheses": [scientific_hypothesis(docs)],
                "nodes": [node("CONFIRMATION", confirmation_metrics(0.07, selection_sets=0.30))]}
        evidence = evaluate_tree(self.root, self.state, tree, registry)
        statuses = {item["claim_id"]: item["status"] for item in evidence["claims"]}
        self.assertEqual(statuses["H1-C1"], "SUPPORTED")
        self.assertEqual(statuses["H1-C2"], "CONTRADICTED")
        self.assertEqual(evidence["hypotheses"][0]["status"], "CONTRADICTED")

    def test_pilot_support_does_not_override_confirmation_contradiction(self):
        """Pilot 支持而 Confirmation 反驳时，最终状态必须跟随 Confirmation。"""
        docs = [{"claim_id": "C1", "statement": "The candidate improves balanced accuracy.",
                 "metric": "balanced_accuracy", "direction": "maximize",
                 "required_stage": "CONFIRMATION", "minimum_effect": 0.02}]
        registry = claim_lib.build_registry("research-001", [scientific_hypothesis(docs)])
        run_directory(self.root, "EXP001-H1")
        run_directory(self.root, "EXP002-H1")
        tree = {"research_id": "research-001", "hypotheses": [scientific_hypothesis(docs)],
                "nodes": [node("PILOT", confirmation_metrics(0.09)),
                          node("CONFIRMATION", confirmation_metrics(-0.03))]}
        evidence = evaluate_tree(self.root, self.state, tree, registry)
        self.assertEqual(evidence["claims"][0]["status"], "CONTRADICTED")
        self.assertEqual(evidence["hypotheses"][0]["status"], "CONTRADICTED")

    def test_terminal_hypothesis_without_measurement_is_untested(self):
        """未产生确认测量就终止的假设只能标未检验，不能写成负结果。"""
        docs = [{"claim_id": "C1", "statement": "The candidate improves balanced accuracy.",
                 "metric": "balanced_accuracy", "direction": "maximize",
                 "required_stage": "CONFIRMATION", "minimum_effect": 0.02}]
        registry = claim_lib.build_registry("research-001", [scientific_hypothesis(docs, status="INCONCLUSIVE")])
        tree = {"research_id": "research-001",
                "hypotheses": [scientific_hypothesis(docs, status="INCONCLUSIVE")], "nodes": []}
        evidence = evaluate_tree(self.root, self.state, tree, registry)
        self.assertEqual(evidence["claims"][0]["plans"][0]["status"], "NOT_EXECUTED")
        self.assertEqual(evidence["claims"][0]["status"], "UNTESTED")
        self.assertEqual(evidence["hypotheses"][0]["status"], "INCONCLUSIVE")

    def test_significance_claim_without_statistical_report_is_untested(self):
        """显著性规则缺少确认性统计分析时标为测量无效，不能当作支持或反驳。"""
        docs = [{"claim_id": "C1", "statement": "The candidate improves balanced accuracy.",
                 "metric": "balanced_accuracy", "direction": "maximize",
                 "required_stage": "CONFIRMATION",
                 "statistical_requirement": {"test": "wilcoxon_signed_rank",
                                             "alternative": "greater", "alpha": 0.05}}]
        registry = claim_lib.build_registry("research-001", [scientific_hypothesis(docs)])
        run_directory(self.root, "EXP002-H1")
        tree = {"research_id": "research-001", "hypotheses": [scientific_hypothesis(docs)],
                "nodes": [node("CONFIRMATION", confirmation_metrics(0.05))]}
        evidence = evaluate_tree(self.root, self.state, tree, registry)
        self.assertEqual(evidence["claims"][0]["plans"][0]["status"], "MEASUREMENT_INVALID")
        self.assertEqual(evidence["claims"][0]["status"], "UNTESTED")

    def test_confirmation_without_stability_metric_is_not_contradicted(self):
        """确认实验没有稳定性指标时，只能标未检验，不能当作反驳。"""
        c1 = claim("C1", [plan("balanced_accuracy")])
        c2 = claim("C2", [plan("selection_stability_jaccard")])
        registry = self.registry([c1, c2])
        run_directory(self.root, "EXP002-H1")
        tree = {"research_id": "research-001", "hypotheses": [hypothesis([c1, c2])],
                "nodes": [node("CONFIRMATION", confirmation_metrics(0.05))]}
        evidence = evaluate_hypothesis(self.root, self.state, tree, tree["hypotheses"][0],
                                       registry, claim_lib.registry_sha256(registry))
        statuses = {item["claim_id"]: item["status"] for item in evidence["claims"]}
        self.assertEqual(statuses["H1-C1"], "SUPPORTED")
        self.assertEqual(statuses["H1-C2"], "UNTESTED")
        stability_plan = next(item for item in evidence["claims"] if item["claim_id"] == "H1-C2")["plans"][0]
        self.assertNotEqual(stability_plan["status"], "MEASURED")
        self.assertEqual(evidence["hypothesis"]["status"], "INCONCLUSIVE")

    def test_failed_confirmation_after_successful_pilot_is_not_pending(self):
        """Pilot 成功但 Confirmation 失败时，稳定性测量不能再显示为等待确认。"""
        c2 = claim("C2", [plan("selection_stability_jaccard")])
        registry = self.registry([c2])
        run_directory(self.root, "EXP001-H1")
        failed = node("CONFIRMATION", confirmation_metrics(0.02))
        failed.update(status="FAILED_POLICY", error="监督评分与概率或伪标签审计输入不一致")
        tree = {"research_id": "research-001",
                "hypotheses": [{**hypothesis([c2]), "status": "INCONCLUSIVE"}],
                "nodes": [node("PILOT", confirmation_metrics(0.02)), failed]}
        evidence = evaluate_hypothesis(self.root, self.state, tree, tree["hypotheses"][0],
                                       registry, claim_lib.registry_sha256(registry))
        plan_record = evidence["claims"][0]["plans"][0]
        self.assertEqual(plan_record["status"], "MEASUREMENT_INVALID")
        self.assertEqual(evidence["claims"][0]["status"], "UNTESTED")

    def test_missing_or_non_finite_metric_value_is_invalid(self):
        """缺失、NaN 或布尔值不能当作 0 分测量。"""
        for metrics in ({"baseline_balanced_accuracy": 0.9},
                        {"candidate_balanced_accuracy": float("nan"),
                         "improvement_balanced_accuracy": 0.05},
                        {"candidate_balanced_accuracy": True,
                         "improvement_balanced_accuracy": 0.05}):
            with self.subTest(metrics=metrics):
                c1 = claim("C1", [plan("balanced_accuracy")])
                registry = self.registry([c1])
                run_directory(self.root, "EXP002-H1")
                tree = {"research_id": "research-001", "hypotheses": [hypothesis([c1])],
                        "nodes": [node("CONFIRMATION", metrics)]}
                evidence = evaluate_hypothesis(self.root, self.state, tree, tree["hypotheses"][0],
                                               registry, claim_lib.registry_sha256(registry))
                self.assertEqual(evidence["claims"][0]["plans"][0]["status"], "MEASUREMENT_INVALID")
                self.assertIsNone(evidence["claims"][0]["plans"][0]["receipt"])

    def test_receipt_binds_registry_protocol_and_metric_hashes(self):
        """回执记录 Claim Registry、协议版本、指标实现与监督回执。"""
        c1 = claim("C1", [plan("balanced_accuracy")])
        registry = self.registry([c1])
        run_directory(self.root, "EXP002-H1")
        tree = {"research_id": "research-001", "hypotheses": [hypothesis([c1])],
                "nodes": [node("CONFIRMATION", confirmation_metrics(0.05))]}
        evidence = evaluate_hypothesis(self.root, self.state, tree, tree["hypotheses"][0],
                                       registry, claim_lib.registry_sha256(registry))
        receipt = evidence["claims"][0]["plans"][0]["receipt"]
        self.assertEqual(receipt["claim_registry_version"], 1)
        self.assertEqual(receipt["claim_registry_sha256"], claim_lib.registry_sha256(registry))
        self.assertEqual(receipt["protocol_version"], 5)
        self.assertEqual(receipt["metric_code_hash"], HEX)
        self.assertEqual(receipt["supervisor_receipt_id"], "EXP002-H1")
        self.assertTrue(receipt["evaluation_ids"])

    def test_new_threshold_version_does_not_rewrite_old_receipt(self):
        """结果可见后改阈值必须产生新版本，旧回执保留原版本身份。"""
        c1 = claim("C1", [plan("balanced_accuracy")])
        v1 = self.registry([c1])
        run_directory(self.root, "EXP002-H1")
        tree = {"research_id": "research-001", "hypotheses": [hypothesis([c1])],
                "nodes": [node("CONFIRMATION", confirmation_metrics(0.03))]}
        first = evaluate_tree(self.root, self.state, tree, v1)
        write_snapshot(self.root, first)
        self.assertEqual(first["claims"][0]["status"], "SUPPORTED")
        sha_v1 = claim_lib.registry_sha256(v1)

        changed = claim("C1", [plan("balanced_accuracy", rule={
            "type": "confirmation_threshold", "metric": "balanced_accuracy", "direction": "maximize",
            "minimum_effect": 0.05, "statistical_plan_ref": "statistical_plan"})])
        v2 = claim_lib.build_registry("research-001", [hypothesis([changed])], version=2, parent_sha256=sha_v1,
                                      source="HUMAN_MIGRATION", change_reason="结果可见后提高阈值",
                                      results_visible_at_change=True)
        second = evaluate_tree(self.root, self.state, tree, v2)
        write_snapshot(self.root, second)
        self.assertEqual(second["claims"][0]["status"], "INCONCLUSIVE")
        history = (self.root / "research/claim_evidence_history.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(history), 2)
        old = json.loads(history[0])
        self.assertEqual(old["registry"]["version"], 1)
        self.assertEqual(old["claims"][0]["plans"][0]["receipt"]["claim_registry_sha256"], sha_v1)
        self.assertEqual(old["claims"][0]["status"], "SUPPORTED")
        new = json.loads(history[1])
        self.assertEqual(new["registry"]["version"], 2)
        self.assertEqual(new["claims"][0]["plans"][0]["receipt"]["claim_registry_sha256"],
                         claim_lib.registry_sha256(v2))

    def test_legacy_tree_is_evidence_ineligible(self):
        """旧运行派生的主张不参与新契约判定。"""
        tree = {"research_id": "research-001", "hypotheses": [hypothesis(None)],
                "nodes": [node("CONFIRMATION", confirmation_metrics(0.2))]}
        evidence = evaluate_tree(self.root, self.state, tree, None)
        self.assertEqual(evidence["claims"][0]["status"], "LEGACY_UNSTRUCTURED")
        self.assertEqual(evidence["hypotheses"][0]["status"], "LEGACY_UNSTRUCTURED")


if __name__ == "__main__":
    unittest.main()
