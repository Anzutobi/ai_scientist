"""Claim Registry、覆盖检查与确定性证据判定。"""
from __future__ import annotations

import json
import re
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from scientist_core.contracts.loader import (ContractError, now_iso, read_json, sha256_file,
                                             write_json_atomic)
from scientist_core.research import claims as claim_lib
from scientist_core.research.claim_evidence import evaluate_hypothesis, evaluate_tree, write_snapshot
from scientist_core.research.metric_registry import measurement_contract
from scientist_core.research.protocol_compiler import compile_protocol

HEX = "a" * 64


def plan(metric: str, *, stage: str = "CONFIRMATION", scope: str = "REGISTERED_SCIENTIFIC_CLAIM",
         tier: str = "CONFIRMATORY", rule: dict | None = None, producer: dict | None = None,
         input_source: str | None = None, role: str = "primary") -> dict:
    """构造一条测量方案。"""
    contract = measurement_contract(metric, None)
    if input_source is None:
        input_source = contract["input_source"] if contract else "metric_value"
    if producer is None:
        producer = (json.loads(json.dumps(contract["input_producer"])) if contract
                    else {"operation": "metric_only", "scope": "feature_matrix_only"})
    return {
        "metric": metric, "role": role, "required_for_claim": True, "required_stage": stage,
        "analysis_unit": "paired_seed", "input_source": input_source,
        "input_producer": producer,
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


def run_directory(root: Path, run_id: str = "EXP001-H1", hypothesis_id: str = "H1") -> Path:
    """写入 Supervisor 回执与评价器登记，供回执绑定使用。"""
    directory = root / hypothesis_id / "runs" / run_id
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


def approved_analysis(root: Path, run_id: str = "EXP002-H1", hypothesis_id: str = "H1", *,
                      metric: str = "balanced_accuracy", improvement: float = 0.05,
                      p_adjusted: float = 0.01, test: str = "paired_t_test",
                      alternative: str = "greater", alpha: float = 0.05) -> dict:
    """写入已批准 ErrorAnalysis 统计报告，并返回节点上的错误分析摘要。"""
    directory = root / hypothesis_id / "runs" / run_id
    folder = directory / "analysis" / "error_analysis"
    folder.mkdir(parents=True, exist_ok=True)
    stats = {
        "schema_version": 1, "run_id": run_id, "research_id": "research-001",
        "hypothesis_id": hypothesis_id, "experiment_id": run_id, "experiment_kind": "CONFIRMATION",
        "primary_metric": metric, "seed_count": 3, "sample_level_available": False,
        "features_available": False,
        "analysis_plan": {
            "analysis_unit": "paired_seed", "test": test, "alternative": alternative,
            "alpha": alpha, "confidence_level": 0.95, "effect_size": "cohen_dz",
            "multiplicity_correction": "none", "comparator": "baseline", "preregistered": True,
            "interpretation": "preregistered",
        },
        "metrics": {metric: {
            "direction": "maximize", "paired_delta": {"mean": improvement},
            "paired_improvement": {"mean": improvement},
            "test": {"test": test, "n": 3, "p_value": p_adjusted,
                     "confidence_interval": [0.0, 0.1], "usable": True},
            "p_value": p_adjusted, "p_adjusted": p_adjusted,
            "confidence_interval": [0.0, 0.1], "direction_consistency": 1.0,
            "ci95": [0.0, 0.1], "effect_size": 0.5,
            "sensitivity_leave_one_seed_out": {"available": True},
        }},
        "limitations": [], "generated_at": now_iso(), "exploration_questions": [],
    }
    report = {
        "schema_version": 1, "analysis_id": f"AN-{run_id}", "research_id": "research-001",
        "hypothesis_id": hypothesis_id, "experiment_id": run_id, "run_id": run_id,
        "status": "COMPLETED",
        "source": {"verification_status": "VERIFIED"}, "scope": {
            "experiment_kind": "CONFIRMATION", "primary_metric": metric, "seed_count": 3,
        },
        "metric_diagnostics": stats, "findings": [], "exploration_candidates": [],
        "limitations": [],
    }
    write_json_atomic(folder / "stats.json", stats)
    write_json_atomic(folder / "analysis.json", report)
    outputs = {name: sha256_file(folder / name) for name in ("stats.json", "analysis.json")}
    record = {
        "schema_version": 1, "task_id": f"error-analysis-{run_id}",
        "research_id": "research-001", "hypothesis_id": hypothesis_id,
        "experiment_run_id": run_id, "analysis_type": "error_diagnostic",
        "status": "COMPLETED", "verification_status": "VERIFIED", "source_sha256": HEX,
        "source_manifest_sha256": sha256_file(directory / "manifest.json"),
        "source_result_sha256": "c" * 64, "experiment_protocol_sha256": "d" * 64,
        "output_files": outputs, "generated_at": now_iso(), "limitations": [],
    }
    write_json_atomic(folder / "analysis_record.json", record)
    (folder / "supervisor").mkdir(parents=True, exist_ok=True)
    audit = folder / "supervisor" / "audit.jsonl"
    audit.write_text('{"kind":"ANALYSIS_ARTIFACT_APPROVED"}\n', encoding="utf-8")
    receipt = {
        "artifact_state": "APPROVED", "analysis_id": record["task_id"],
        "source_sha256": record["source_sha256"],
        "analysis_record_sha256": sha256_file(folder / "analysis_record.json"),
        "audit_sha256": sha256_file(audit), "file_hashes": outputs,
    }
    write_json_atomic(folder / "supervisor" / "artifact_receipt.json", receipt)
    return {
        "status": record["status"], "directory": "analysis/error_analysis",
        "record_sha256": sha256_file(folder / "analysis_record.json"),
        "source_sha256": record["source_sha256"],
        "artifact_receipt": "analysis/error_analysis/supervisor/artifact_receipt.json",
    }


def claim_binding(root: Path, registry: dict, hypothesis_id: str = "H1") -> dict:
    """构造与当前首次注册版本一致的 ACTIVE 协议 Claim Binding。"""
    registration = claim_lib.hypothesis_registration(root, registry, hypothesis_id)
    return {"status": "ACTIVE", "version": 5, "record_sha256": HEX,
            "claim_registry_version": registration["version"],
            "claim_registry_sha256": registration["registry_sha256"],
            "claim_contract_sha256": registration["claim_contract_sha256"]}


def node(kind: str, metrics: dict, *, status: str = "VERIFIED", hypothesis_id: str = "H1",
         binding: dict | None = None) -> dict:
    return {
        "node_id": f"EXP-{kind}", "node_type": "EXPERIMENT", "hypothesis_id": hypothesis_id,
        "run_id": f"EXP001-{hypothesis_id}" if kind == "PILOT" else f"EXP002-{hypothesis_id}",
        "status": status,
        "spec": {"experiment_kind": kind, "primary_metric": "balanced_accuracy",
                 "secondary_metrics": ["selection_stability_jaccard"],
                 "metric_directions": {"balanced_accuracy": "maximize",
                                       "selection_stability_jaccard": "maximize"},
                 "protocol_binding": binding or {"status": "ACTIVE", "version": 5,
                                                 "record_sha256": HEX}},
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
            claim_lib.ensure_frozen_registry(
                root, "research-001", [hypothesis(None)], allow_legacy=True, mode="LEGACY")
            summary = read_json(root / "plan" / "claim_registry_summary.json")
            self.assertEqual(summary["source"], "LEGACY_DERIVED")
            self.assertEqual(summary["legacy_ratio"], 1.0)

    def test_required_registry_missing_hypothesis_entry_is_rejected(self):
        """REQUIRED 下已存在 Registry 缺少计划中的 Hypothesis 条目时必须阻断。"""
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            h1 = scientific_hypothesis([scientific_claim()])
            h2 = {**hypothesis([claim("C1", [plan("balanced_accuracy")])])}
            h2["hypothesis_id"] = "H2"
            h2["scientific_claims"] = [{"claim_id": "C1", "statement": "The candidate improves balanced accuracy.",
                                         "metric": "balanced_accuracy", "direction": "maximize",
                                         "required_stage": "CONFIRMATION", "minimum_effect": 0.02}]
            registry = claim_lib.build_registry("research-001", [h1])
            claim_lib.freeze_registry(root, registry)
            with self.assertRaisesRegex(ContractError, "H2.*存在必需条目"):
                claim_lib.ensure_frozen_registry(
                    root, "research-001", [h1, h2], mode="REQUIRED")

    def test_legacy_migration_is_explicit_digest_bound_and_idempotent(self):
        """只有显式迁移入口能让旧计划进入 LEGACY，并绑定原计划摘要。"""
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            plan = {"schema_version": 1, "research_id": "research-001"}
            write_json_atomic(root / "plan" / "research_plan.v1.json", plan)
            original = (root / "plan" / "research_plan.v1.json").read_bytes()
            with self.assertRaisesRegex(ContractError, "缺少 claim_contract"):
                claim_lib.load_research_plan_contract(root)
            record = claim_lib.migrate_legacy_research_plan(root, reason="旧版本只读恢复")
            self.assertEqual(record["migration_source"], "EXPLICIT_HISTORICAL_MIGRATION")
            self.assertEqual(record["result"], "LEGACY")
            self.assertEqual(record["plan_sha256"], claim_lib.sha256_file(
                root / "plan" / "research_plan.v1.json"))
            self.assertEqual((root / "plan" / "research_plan.v1.json").read_bytes(), original)
            self.assertEqual(claim_lib.load_research_plan_contract(root), "LEGACY")
            self.assertEqual(claim_lib.migrate_legacy_research_plan(root), record)
            write_json_atomic(root / "plan" / "research_plan.v1.json",
                              {**plan, "claim_contract": "REQUIRED"})
            with self.assertRaisesRegex(ContractError, "不一致"):
                claim_lib.load_research_plan_contract(root)

    def test_legacy_field_without_migration_record_is_rejected(self):
        """仅写入 claim_contract=LEGACY 不能绕过显式历史迁移入口。"""
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            write_json_atomic(root / "plan" / "research_plan.v1.json", {
                "schema_version": 1, "research_id": "research-001",
                "claim_contract": "LEGACY",
            })
            with self.assertRaisesRegex(ContractError, "只能通过显式历史迁移记录"):
                claim_lib.load_research_plan_contract(root)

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


def scientific_claim(identifier: str = "C1", metric: str = "balanced_accuracy") -> dict:
    """Registry 生命周期测试使用的最小结构化科学主张。"""
    return {"claim_id": identifier, "statement": "The candidate improves balanced accuracy.",
            "metric": metric, "direction": "maximize", "required_stage": "CONFIRMATION",
            "role": "primary", "minimum_effect": 0.02}


class ClaimContractAndLifecycleTests(unittest.TestCase):
    """Claim Contract 校验、动态 Registry 扩展与历史版本绑定。"""

    def test_compiled_claims_inherit_actual_metric_raw_inputs(self):
        """编译后的测量来源必须区分预测、概率、特征、审计与稳定性集合。"""
        metrics = {
            "accuracy": {"recipe": "accuracy", "direction": "maximize"},
            "ece": {"recipe": "ece", "direction": "minimize"},
            "silhouette": {"recipe": "silhouette", "direction": "maximize"},
            "ari": {"recipe": "ari", "direction": "maximize"},
            "nmi": {"recipe": "nmi", "direction": "maximize"},
            "selection_stability_jaccard": {"recipe": "selection_stability_jaccard", "direction": "maximize"},
            "pseudo_label_accuracy": {"recipe": "pseudo_label_accuracy", "direction": "maximize"},
        }
        hypothesis = {
            "hypothesis_id": "H1", "metric_candidates": list(metrics),
            "generated_plan": {"metrics": metrics},
            "scientific_claims": [
                {"claim_id": f"C{index}", "statement": f"Metric {name} improves the target outcome.",
                 "metric": name, "direction": definition["direction"],
                 "required_stage": "CONFIRMATION", "minimum_effect": 0.01}
                for index, (name, definition) in enumerate(metrics.items(), 1)
            ],
        }
        compiled = {claim["measurement_plans"][0]["metric"]: claim["measurement_plans"][0]
                    for claim in claim_lib.compile_scientific_claims(hypothesis)}
        self.assertEqual(compiled["accuracy"]["input_source"], "predictions")
        self.assertEqual(compiled["ece"]["input_source"], "probabilities")
        self.assertTrue({"predictions", "probabilities"} <=
                        set(compiled["ece"]["input_producer"]["required_outputs"]))
        self.assertEqual(compiled["silhouette"]["input_source"], "features")
        self.assertTrue({"features", "predictions"} <=
                        set(compiled["silhouette"]["input_producer"]["required_outputs"]))
        self.assertEqual(compiled["ari"]["input_source"], "predictions")
        self.assertEqual(compiled["nmi"]["input_source"], "predictions")
        self.assertEqual(compiled["pseudo_label_accuracy"]["input_source"], "pseudo_label_audit")
        self.assertEqual(compiled["selection_stability_jaccard"]["input_source"], "selection_sets")
        self.assertNotIn("metric_value", {plan["input_source"] for plan in compiled.values()})

    def test_unknown_metric_has_no_default_measurement_contract(self):
        """未知指标不能自动套用 metric_value / metric_only。"""
        with self.assertRaisesRegex(ContractError, "没有可核验的测量输入契约"):
            claim_lib.compile_scientific_claims({
                "hypothesis_id": "H1",
                "scientific_claims": [{
                    "claim_id": "C1", "statement": "Unknown metric improves the outcome.",
                    "metric": "unknown_metric", "direction": "maximize",
                    "required_stage": "PILOT", "minimum_effect": 0.01,
                }],
            })

    def test_required_contract_rejects_missing_claim_for_new_research(self):
        """REQUIRED 下新假设缺少 scientific_claims 或判定规则必须失败。"""
        with self.assertRaisesRegex(ContractError, "scientific_claims"):
            claim_lib.validate_hypothesis_claim_contract(
                {"hypothesis_id": "H2", "scientific_claims": []})
        with self.assertRaisesRegex(ContractError, "未被实验指标定义覆盖"):
            claim_lib.validate_hypothesis_claim_contract({
                "hypothesis_id": "H2", "metric_candidates": ["macro_f1"],
                "scientific_claims": [scientific_claim()],
            })
        draft = scientific_claim()
        draft.pop("minimum_effect")
        with self.assertRaisesRegex(ContractError, "最小效应量或统计要求"):
            claim_lib.validate_hypothesis_claim_contract({
                "hypothesis_id": "H2", "metric_candidates": ["balanced_accuracy"],
                "scientific_claims": [draft],
            })

    def test_ensure_frozen_registry_rejects_missing_claims_in_required_mode(self):
        """REQUIRED 模式不能忽略未登记且缺少主张的假设。"""
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            h1 = scientific_hypothesis([scientific_claim()])
            claim_lib.ensure_frozen_registry(root, "research-001", [h1])
            with self.assertRaisesRegex(ContractError, "REQUIRED Claim Contract"):
                claim_lib.ensure_frozen_registry(
                    root, "research-001", [h1, {"hypothesis_id": "H2"}])

    def test_not_applicable_mode_does_not_create_registry(self):
        """明确不适用的研究不创建 Claim Registry。"""
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.assertIsNone(claim_lib.ensure_frozen_registry(
                root, "research-001", [{"hypothesis_id": "H1"}], mode="NOT_APPLICABLE"))
            self.assertFalse((root / "plan" / "claims.v1.json").exists())

    def test_required_mode_rejects_existing_legacy_entry(self):
        """声明 REQUIRED 的计划不能继续使用历史 LEGACY 派生条目录入实验。"""
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            legacy = claim_lib.build_registry(
                "research-001", [{"hypothesis_id": "H1", "status": "ACTIVE"}], allow_legacy=True)
            claim_lib.freeze_registry(root, legacy)
            with self.assertRaisesRegex(ContractError, "LEGACY"):
                claim_lib.ensure_frozen_registry(
                    root, "research-001", [{"hypothesis_id": "H1", "status": "ACTIVE"}],
                    mode="REQUIRED")

    def test_extend_registry_adds_new_hypothesis_without_changing_old_claims(self):
        """批准衍生假设后生成 v2，保留 v1 全部条目和原始主张定义。"""
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            h1 = scientific_hypothesis([scientific_claim()])
            v1 = claim_lib.build_registry("research-001", [h1])
            claim_lib.freeze_registry(root, v1)
            v1_file = (root / "plan" / "claims.v1.json").read_bytes()
            derived = {"hypothesis_id": "H1-R1", "status": "ACTIVE",
                       "scientific_claims": [scientific_claim()]}
            v2 = claim_lib.extend_registry(
                root, "research-001", [h1, derived], change_reason="批准失败诊断衍生的 H1-R1")
            self.assertEqual(v2["version"], 2)
            self.assertEqual(v2["parent_sha256"], claim_lib.registry_sha256(v1))
            self.assertTrue(v2["results_visible_at_change"])
            self.assertEqual([item["hypothesis_id"] for item in v2["hypotheses"]], ["H1", "H1-R1"])
            self.assertEqual(v2["hypotheses"][0]["claims"], v1["hypotheses"][0]["claims"])
            self.assertEqual(v2["hypotheses"][0]["registered_version"], 1)
            self.assertEqual(v2["hypotheses"][1]["registered_version"], 2)
            self.assertEqual(v2["hypotheses"][1]["claims"][0]["claim_id"], "H1-R1-C1")
            self.assertEqual(v2["hypotheses"][1]["claim_aggregation"]["type"], "all_required_claims")
            self.assertEqual((root / "plan" / "claims.v1.json").read_bytes(), v1_file)
            with self.assertRaisesRegex(ContractError, "版本已冻结"):
                claim_lib.freeze_registry(root, v1)
            self.assertEqual(claim_lib.extend_registry(root, "research-001", [h1, derived]), v2)
            self.assertFalse((root / "plan" / "claims.v3.json").exists())

    def test_extend_registry_rejects_conflict_and_missing_claims(self):
        """同 ID 不同内容必须冲突；动态新假设缺少结构化主张不能注册。"""
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            h1 = scientific_hypothesis([scientific_claim()])
            claim_lib.freeze_registry(root, claim_lib.build_registry("research-001", [h1]))
            conflict = scientific_hypothesis([scientific_claim()])
            conflict["scientific_claims"][0]["statement"] = "A different scientific claim about accuracy."
            with self.assertRaisesRegex(ContractError, "内容不一致"):
                claim_lib.extend_registry(root, "research-001", [h1, conflict])
            with self.assertRaisesRegex(ContractError, "缺少结构化科学主张"):
                claim_lib.extend_registry(root, "research-001", [
                    h1, {"hypothesis_id": "H1-R2", "status": "CANDIDATE"}])
            self.assertEqual(claim_lib.load_registry(root)["version"], 1)

    def test_unapproved_candidate_is_not_registered(self):
        """未获批准的衍生候选不传入 Registry 同步时不产生新条目。"""
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            h1 = scientific_hypothesis([scientific_claim()])
            claim_lib.freeze_registry(root, claim_lib.build_registry("research-001", [h1]))
            self.assertEqual(claim_lib.extend_registry(root, "research-001", [h1])["version"], 1)
            self.assertEqual([item["hypothesis_id"] for item in
                              claim_lib.load_registry(root)["hypotheses"]], ["H1"])

    def test_receipts_bind_to_first_registration_version(self):
        """v2 扩展后 H1 旧回执仍绑定 v1，H1-R1 从 v2 开始。"""
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            h1 = scientific_hypothesis([scientific_claim()])
            v1 = claim_lib.build_registry("research-001", [h1])
            claim_lib.freeze_registry(root, v1)
            derived = {"hypothesis_id": "H1-R1", "status": "ACTIVE",
                       "scientific_claims": [scientific_claim()]}
            v2 = claim_lib.extend_registry(
                root, "research-001", [h1, derived], change_reason="批准失败诊断衍生的 H1-R1")
            run_directory(root, "EXP002-H1")
            run_directory(root, "EXP002-H1-R1", "H1-R1")
            tree = {"research_id": "research-001",
                    "hypotheses": [{"hypothesis_id": "H1", "status": "ACTIVE"},
                                   {"hypothesis_id": "H1-R1", "status": "ACTIVE"}],
                    "nodes": [node("CONFIRMATION", confirmation_metrics(0.05),
                                   binding=claim_binding(root, v2)),
                              node("CONFIRMATION", confirmation_metrics(0.04),
                                   hypothesis_id="H1-R1", binding=claim_binding(root, v2, "H1-R1"))]}
            snapshot = evaluate_tree(root, {"output_layout": "by_hypothesis"}, tree, v2)
            claims = {item["claim_id"]: item for item in snapshot["claims"]}
            h1_receipt = claims["H1-C1"]["plans"][0]["receipt"]
            derived_receipt = claims["H1-R1-C1"]["plans"][0]["receipt"]
            self.assertEqual(h1_receipt["claim_registry_version"], 1)
            self.assertEqual(h1_receipt["claim_registry_sha256"], claim_lib.registry_sha256(v1))
            self.assertEqual(derived_receipt["claim_registry_version"], 2)
            self.assertEqual(derived_receipt["claim_registry_sha256"], claim_lib.registry_sha256(v2))
            self.assertEqual(h1_receipt["claim_contract_sha256"],
                             claim_lib.contract_sha256(v2["hypotheses"][0]))
            self.assertEqual(derived_receipt["claim_contract_sha256"],
                             claim_lib.contract_sha256(v2["hypotheses"][1]))

    def test_registry_extension_keeps_snapshot_history_and_old_receipt(self):
        """写快照追加历史，扩展 Registry 不重写旧快照中的回执身份。"""
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            h1 = scientific_hypothesis([scientific_claim()])
            v1 = claim_lib.build_registry("research-001", [h1])
            claim_lib.freeze_registry(root, v1)
            run_directory(root, "EXP002-H1")
            tree1 = {"research_id": "research-001",
                     "hypotheses": [{"hypothesis_id": "H1", "status": "ACTIVE"}],
                     "nodes": [node("CONFIRMATION", confirmation_metrics(0.05),
                                    binding=claim_binding(root, v1))]}
            first = evaluate_tree(root, {"output_layout": "by_hypothesis"}, tree1, v1)
            write_snapshot(root, first)
            derived = {"hypothesis_id": "H1-R1", "status": "ACTIVE",
                       "scientific_claims": [scientific_claim()]}
            v2 = claim_lib.extend_registry(
                root, "research-001", [h1, derived], change_reason="批准失败诊断衍生的 H1-R1")
            run_directory(root, "EXP002-H1-R1", "H1-R1")
            tree2 = {"research_id": "research-001",
                     "hypotheses": [{"hypothesis_id": "H1", "status": "ACTIVE"},
                                    {"hypothesis_id": "H1-R1", "status": "ACTIVE"}],
                     "nodes": [node("CONFIRMATION", confirmation_metrics(0.05),
                                    binding=claim_binding(root, v2)),
                               node("CONFIRMATION", confirmation_metrics(0.04),
                                    hypothesis_id="H1-R1", binding=claim_binding(root, v2, "H1-R1"))]}
            second = evaluate_tree(root, {"output_layout": "by_hypothesis"}, tree2, v2)
            write_snapshot(root, second)
            history = [json.loads(line) for line in
                       (root / "research" / "claim_evidence_history.jsonl").read_text(
                           encoding="utf-8").splitlines()]
            self.assertEqual(len(history), 2)
            self.assertEqual(history[0]["claims"][0]["plans"][0]["receipt"]["claim_registry_version"], 1)
            self.assertEqual(history[0]["claims"][0]["plans"][0]["receipt"]["claim_registry_sha256"],
                             claim_lib.registry_sha256(v1))
            second_h1 = next(item for item in second["claims"] if item["claim_id"] == "H1-C1")
            self.assertEqual(second_h1["plans"][0]["receipt"]["claim_registry_version"], 1)

    def test_protocol_binding_records_first_claim_registration_and_stays_stable(self):
        """协议绑定记录首次 Claim 注册版本；Registry 扩展后旧假设绑定不变。"""
        from scientist_core.research.protocol_management import ProtocolManagement

        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            h1 = scientific_hypothesis([scientific_claim()])
            v1 = claim_lib.build_registry("research-001", [h1])
            claim_lib.freeze_registry(root, v1)
            write_json_atomic(root / "plan" / "research_plan.v1.json", {
                "schema_version": 1, "research_id": "research-001",
                "claim_contract": claim_lib.CLAIM_MODE_REQUIRED,
            })
            derived = {"hypothesis_id": "H1-R1", "status": "ACTIVE",
                       "scientific_claims": [scientific_claim()]}
            v2 = claim_lib.extend_registry(
                root, "research-001", [h1, derived], change_reason="批准 H1-R1 后扩展 Registry")
            protocol = ProtocolManagement(
                root, {"output_layout": "by_hypothesis"},
                {"question": "Does the candidate improve accuracy?", "domain": "machine-learning"},
                lambda _messages: {}, "fixture")
            record = {"kind": "experiment", "version": 1,
                      "path": "H1/protocols/experiment-v001.json",
                      "draft_sha256": "a" * 64, "draft": {"hypothesis_id": "H1"},
                      "evaluation_path": "H1/protocols/evaluation-v001.json",
                      "verdict": "APPROVED"}
            charter = {"verdict": "APPROVED"}
            evaluation = {"verdict": "APPROVED", "path": "H1/protocols/evaluation-v001.json"}
            binding = protocol.bind(charter, evaluation, record)
            self.assertEqual(binding["claim_registry_version"], 1)
            self.assertEqual(binding["claim_registry_sha256"], claim_lib.registry_sha256(v1))
            self.assertEqual(binding["claim_contract_sha256"], claim_lib.contract_sha256(v1["hypotheses"][0]))
            derived_record = {**record, "path": "H1-R1/protocols/experiment-v001.json",
                              "evaluation_path": "H1-R1/protocols/evaluation-v001.json",
                              "draft": {"hypothesis_id": "H1-R1"}}
            derived_binding = protocol.bind(
                charter, {"verdict": "APPROVED", "path": "H1-R1/protocols/evaluation-v001.json"},
                derived_record)
            self.assertEqual(derived_binding["claim_registry_version"], 2)
            self.assertEqual(derived_binding["claim_registry_sha256"], claim_lib.registry_sha256(v2))
            self.assertEqual(derived_binding["claim_contract_sha256"],
                             claim_lib.contract_sha256(v2["hypotheses"][1]))
            with self.assertRaisesRegex(ContractError, "必须包含 Claim Binding"):
                protocol.bind(charter, evaluation, record, include_claim=False)

    def test_required_protocol_binding_cannot_activate_without_registry(self):
        """REQUIRED 下缺失 Registry 时不能生成 ACTIVE 协议绑定。"""
        from scientist_core.research.protocol_management import ProtocolManagement

        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            write_json_atomic(root / "plan" / "research_plan.v1.json", {
                "schema_version": 1, "research_id": "research-001",
                "claim_contract": claim_lib.CLAIM_MODE_REQUIRED,
            })
            record = {"kind": "experiment", "version": 1,
                      "path": "H1/protocols/experiment-v001.json",
                      "draft_sha256": "a" * 64, "draft": {"hypothesis_id": "H1"},
                      "evaluation_path": "H1/protocols/evaluation-v001.json",
                      "verdict": "APPROVED"}
            protocol = ProtocolManagement(
                root, {"output_layout": "by_hypothesis"},
                {"question": "Does the candidate improve accuracy?", "domain": "machine-learning"},
                lambda _messages: {}, "fixture")
            with self.assertRaisesRegex(ContractError, "缺少冻结 Claim Registry"):
                protocol.bind({"verdict": "APPROVED"},
                              {"verdict": "APPROVED", "path": "H1/protocols/evaluation-v001.json"},
                              record)

    def test_evidence_snapshot_reports_missing_registry_entry_explicitly(self):
        """Research Tree 有假设但 Registry 缺失时，不能静默生成不完整证据。"""
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            v1 = claim_lib.build_registry("research-001", [
                scientific_hypothesis([scientific_claim()])])
            claim_lib.freeze_registry(root, v1)
            tree = {"research_id": "research-001",
                    "hypotheses": [{"hypothesis_id": "H1", "status": "ACTIVE"},
                                   {"hypothesis_id": "H1-R1", "status": "ACTIVE"}],
                    "nodes": []}
            with self.assertRaisesRegex(ContractError, "缺少假设 H1-R1"):
                evaluate_tree(root, {"output_layout": "by_hypothesis"}, tree, v1)


class CoverageTests(unittest.TestCase):
    """协议编译期的测量方案覆盖检查。"""

    def test_selection_sets_require_producer_and_training_scope(self):
        """只写 selection_sets 不等于输入存在，必须核对流程与作用域。"""
        good = claim("C1", [plan(
            "selection_stability_jaccard", scope="EXPLORATORY_ONLY", tier="EXPLORATORY",
            input_source="selection_sets", role="secondary",
            producer={"operation": "repeated_subsampling", "scope": "training_fold_only",
                      "minimum_resamples": 10, "required_outputs": ["selection_sets"]})],
            scope="EXPLORATORY_ONLY", tier="EXPLORATORY")
        self.assertEqual(claim_lib.coverage_issues(hypothesis([good]), spec(),
                                                   {"claims": [good], "claim_aggregation": {}}), [])
        broken = json.loads(json.dumps(good))
        broken["measurement_plans"][0]["input_producer"]["minimum_resamples"] = 1
        problems = claim_lib.coverage_issues(hypothesis([broken]), spec(),
                                             {"claims": [broken], "claim_aggregation": {}})
        self.assertTrue(any("至少需要 2 次重采样" in item["reason"] for item in problems))

    def test_missing_producer_step_is_blocked(self):
        """草案没有产生 selection_sets 的步骤时，协议不能通过。"""
        item = claim("C1", [plan(
            "selection_stability_jaccard", scope="EXPLORATORY_ONLY", tier="EXPLORATORY",
            input_source="selection_sets",
            producer={"operation": "repeated_subsampling", "scope": "training_fold_only",
                      "minimum_resamples": 10, "required_outputs": ["selection_sets"]})],
            scope="EXPLORATORY_ONLY", tier="EXPLORATORY")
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
        item = claim("C1", [plan(
            "selection_stability_jaccard", scope="EXPLORATORY_ONLY", tier="EXPLORATORY",
            input_source="selection_sets",
            producer={"operation": "repeated_subsampling", "scope": "training_fold_only",
                      "minimum_resamples": 10, "required_outputs": ["selection_sets"]})],
            scope="EXPLORATORY_ONLY", tier="EXPLORATORY")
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
        item = claim("C1", [plan(
            "selection_stability_jaccard", input_source="selection_sets",
            producer={"operation": "repeated_subsampling", "scope": "training_fold_only",
                      "minimum_resamples": 10, "required_outputs": ["selection_sets"]})])
        problems = claim_lib.coverage_issues(hypothesis([item]), pilot_spec(),
                                             {"claims": [item], "claim_aggregation": {}})
        self.assertEqual(problems, [])

    def test_prediction_metric_does_not_require_a_fake_procedure_step(self):
        """普通预测指标由 Worker/Evaluator 契约提供 predictions，不要求伪造协议步骤。"""
        item = claim("C1", [plan(
            "balanced_accuracy", stage="PILOT", scope="FEASIBILITY_ONLY", tier="PILOT",
            input_source="predictions",
            producer={"operation": "metric_only", "scope": "feature_matrix_only",
                      "required_outputs": ["predictions"]},
            rule={"type": "feasibility_threshold", "metric": "balanced_accuracy",
                  "direction": "maximize", "minimum_value": 0.8})],
            scope="FEASIBILITY_ONLY", tier="PILOT")
        bare = pilot_spec()
        bare["experimental_procedure"] = {"candidate": {"steps": []}}
        problems = claim_lib.coverage_issues(hypothesis([item]), bare,
                                             {"claims": [item], "claim_aggregation": {}})
        self.assertEqual(problems, [])

    def test_pilot_selection_sets_still_requires_declared_metric_and_producer(self):
        """Pilot 中存在 selection_sets 主张时，仍要声明指标与产生步骤。"""
        item = claim("C1", [plan(
            "selection_stability_jaccard", stage="PILOT", scope="FEASIBILITY_ONLY",
            tier="PILOT", input_source="selection_sets",
            producer={"operation": "repeated_subsampling", "scope": "training_fold_only",
                      "minimum_resamples": 2, "required_outputs": ["selection_sets"]},
            rule={"type": "feasibility_threshold", "metric": "selection_stability_jaccard",
                  "direction": "maximize", "minimum_value": 0.8})],
            scope="FEASIBILITY_ONLY", tier="PILOT")
        bare = pilot_spec()
        bare["secondary_metrics"] = ["selection_stability_jaccard"]
        bare["metric_directions"]["selection_stability_jaccard"] = "maximize"
        bare["experimental_procedure"] = {"candidate": {"steps": []}}
        problems = claim_lib.coverage_issues(hypothesis([item]), bare,
                                             {"claims": [item], "claim_aggregation": {}})
        self.assertTrue(any("没有产生 selection_sets" in entry["reason"] for entry in problems))

    def test_jaccard_formal_confirmation_requires_verifiable_source(self):
        """Jaccard 的 Worker 自报 selection_sets 不能作为正式确认性结论的来源证据。"""
        item = claim("C1", [plan(
            "selection_stability_jaccard", input_source="selection_sets",
            producer={"operation": "repeated_subsampling", "scope": "training_fold_only",
                      "minimum_resamples": 2, "required_outputs": ["selection_sets"]})])
        problems = claim_lib.coverage_issues(hypothesis([item]), spec(),
                                             {"claims": [item], "claim_aggregation": {}})
        self.assertTrue(any("不能用于 Confirmation 正式科学结论" in entry["reason"]
                            for entry in problems))

    def test_probability_and_clustering_contracts_are_checked_against_raw_inputs(self):
        """概率与聚类指标分别使用自身原始输入，不套用 metric_value 或预测输入。"""
        for metric, direction, source in (
            ("ece", "minimize", "probabilities"),
            ("silhouette", "maximize", "features"),
        ):
            with self.subTest(metric=metric):
                generated = {"metrics": {metric: {"recipe": metric, "direction": direction}}}
                candidate = {
                    "hypothesis_id": "H1", "metric_candidates": [metric],
                    "generated_plan": generated,
                    "scientific_claims": [{
                        "claim_id": "C1", "statement": f"{metric} measures the target outcome.",
                        "metric": metric, "direction": direction, "required_stage": "CONFIRMATION",
                        "minimum_effect": 0.01,
                    }],
                }
                claims = claim_lib.validate_hypothesis_claim_contract(candidate)
                self.assertEqual(claims[0]["measurement_plans"][0]["input_source"], source)
                spec = {"experiment_kind": "CONFIRMATION", "primary_metric": metric,
                        "secondary_metrics": [], "metric_directions": {metric: direction},
                        "generated_plan": generated}
                self.assertEqual(claim_lib.coverage_issues(
                    candidate, spec, {"claims": claims, "claim_aggregation": {}}), [])

    def test_claim_roles_must_align_with_experiment_primary_metric(self):
        """primary 主张必须对应实验主指标，guardrail 不能冒充主指标。"""
        primary_mismatch = spec()
        primary_mismatch["primary_metric"] = "accuracy"
        primary_mismatch["secondary_metrics"] = ["balanced_accuracy", "selection_stability_jaccard"]
        primary_mismatch["metric_directions"]["accuracy"] = "maximize"
        item = claim("C1", [plan("balanced_accuracy")])
        problems = claim_lib.coverage_issues(
            hypothesis([item]), primary_mismatch, {"claims": [item], "claim_aggregation": {}})
        self.assertTrue(any("primary 科学主张必须" in entry["reason"] for entry in problems))
        guardrail = claim("C1", [plan("balanced_accuracy", role="guardrail")])
        problems = claim_lib.coverage_issues(
            hypothesis([guardrail]), spec(), {"claims": [guardrail], "claim_aggregation": {}})
        self.assertTrue(any("guardrail 主张不能" in entry["reason"] for entry in problems))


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
                "nodes": [node("CONFIRMATION", confirmation_metrics(-0.03),
                               binding=claim_binding(self.root, registry))]}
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
                "nodes": [node("PILOT", confirmation_metrics(0.05),
                               binding=claim_binding(self.root, registry))]}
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
                "nodes": [node("CONFIRMATION", confirmation_metrics(0.07, selection_sets=0.30),
                               binding=claim_binding(self.root, registry))]}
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
                "nodes": [node("PILOT", confirmation_metrics(0.09),
                               binding=claim_binding(self.root, registry)),
                          node("CONFIRMATION", confirmation_metrics(-0.03),
                               binding=claim_binding(self.root, registry))]}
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
                "nodes": [node("CONFIRMATION", confirmation_metrics(0.05),
                               binding=claim_binding(self.root, registry))]}
        evidence = evaluate_tree(self.root, self.state, tree, registry)
        self.assertEqual(evidence["claims"][0]["plans"][0]["status"], "MEASUREMENT_INVALID")
        self.assertEqual(evidence["claims"][0]["status"], "UNTESTED")

    def test_significance_claim_uses_approved_statistical_analysis(self):
        """显著性主张必须读取已批准统计分析，而不是只看数值改善。"""
        docs = [{
            "claim_id": "C1", "statement": "The candidate improves balanced accuracy significantly.",
            "metric": "balanced_accuracy", "direction": "maximize",
            "required_stage": "CONFIRMATION",
            "statistical_requirement": {"test": "paired_t_test", "alternative": "greater", "alpha": 0.05},
        }]
        registry = claim_lib.build_registry("research-001", [scientific_hypothesis(docs)])
        run_directory(self.root, "EXP002-H1")
        node_item = node("CONFIRMATION", confirmation_metrics(0.05),
                         binding=claim_binding(self.root, registry))
        node_item["error_analysis"] = approved_analysis(self.root)
        tree = {"research_id": "research-001", "hypotheses": [scientific_hypothesis(docs)],
                "nodes": [node_item]}
        evidence = evaluate_tree(self.root, self.state, tree, registry)
        plan = evidence["claims"][0]["plans"][0]
        self.assertEqual(plan["status"], "MEASURED")
        self.assertEqual(evidence["claims"][0]["status"], "SUPPORTED")
        self.assertTrue(plan["receipt"]["statistical_report_id"])
        self.assertRegex(plan["receipt"]["statistical_report_sha256"], r"^[0-9a-f]{64}$")

    def test_non_significant_positive_effect_is_not_supported(self):
        """统计检验不显著时，正向改善只能判为证据不足。"""
        docs = [{
            "claim_id": "C1", "statement": "The candidate improves balanced accuracy significantly.",
            "metric": "balanced_accuracy", "direction": "maximize",
            "required_stage": "CONFIRMATION",
            "statistical_requirement": {"test": "paired_t_test", "alternative": "greater", "alpha": 0.05},
        }]
        registry = claim_lib.build_registry("research-001", [scientific_hypothesis(docs)])
        run_directory(self.root, "EXP002-H1")
        node_item = node("CONFIRMATION", confirmation_metrics(0.05),
                         binding=claim_binding(self.root, registry))
        node_item["error_analysis"] = approved_analysis(self.root, p_adjusted=0.2)
        tree = {"research_id": "research-001", "hypotheses": [scientific_hypothesis(docs)],
                "nodes": [node_item]}
        evidence = evaluate_tree(self.root, self.state, tree, registry)
        self.assertEqual(evidence["claims"][0]["plans"][0]["outcome"], "INCONCLUSIVE")
        self.assertEqual(evidence["claims"][0]["status"], "INCONCLUSIVE")

    def test_invalid_pilot_measurement_is_not_reported_as_pending(self):
        """Pilot 回执无效时必须显示未检验，不能伪装成仍在等待测量。"""
        item = claim("C1", [plan(
            "balanced_accuracy", stage="PILOT", scope="FEASIBILITY_ONLY", tier="PILOT",
            rule={"type": "feasibility_threshold", "metric": "balanced_accuracy",
                  "direction": "maximize", "minimum_value": 0.8})],
            scope="FEASIBILITY_ONLY", tier="PILOT")
        registry = self.registry([item])
        run_directory(self.root, "EXP001-H1")
        tree = {"research_id": "research-001", "hypotheses": [hypothesis([item])],
                "nodes": [node("PILOT", confirmation_metrics(0.05))]}
        evidence = evaluate_hypothesis(self.root, self.state, tree, tree["hypotheses"][0],
                                       registry, claim_lib.registry_sha256(registry))
        self.assertEqual(evidence["claims"][0]["plans"][0]["status"], "MEASUREMENT_INVALID")
        self.assertEqual(evidence["claims"][0]["status"], "UNTESTED")

    def test_confirmation_without_stability_metric_is_not_contradicted(self):
        """确认实验没有稳定性指标时，只能标未检验，不能当作反驳。"""
        c1 = claim("C1", [plan("balanced_accuracy")])
        c2 = claim("C2", [plan("selection_stability_jaccard")])
        registry = self.registry([c1, c2])
        run_directory(self.root, "EXP002-H1")
        tree = {"research_id": "research-001", "hypotheses": [hypothesis([c1, c2])],
                "nodes": [node("CONFIRMATION", confirmation_metrics(0.05),
                               binding=claim_binding(self.root, registry))]}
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
        binding = claim_binding(self.root, registry)
        failed = node("CONFIRMATION", confirmation_metrics(0.02), binding=binding)
        failed.update(status="FAILED_POLICY", error="监督评分与概率或伪标签审计输入不一致")
        tree = {"research_id": "research-001",
                "hypotheses": [{**hypothesis([c2]), "status": "INCONCLUSIVE"}],
                "nodes": [node("PILOT", confirmation_metrics(0.02), binding=binding), failed]}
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
                        "nodes": [node("CONFIRMATION", metrics,
                                       binding=claim_binding(self.root, registry))]}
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
                "nodes": [node("CONFIRMATION", confirmation_metrics(0.05),
                               binding=claim_binding(self.root, registry))]}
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
        tree1 = {"research_id": "research-001", "hypotheses": [hypothesis([c1])],
                 "nodes": [node("CONFIRMATION", confirmation_metrics(0.03),
                                binding=claim_binding(self.root, v1))]}
        first = evaluate_tree(self.root, self.state, tree1, v1)
        write_snapshot(self.root, first)
        self.assertEqual(first["claims"][0]["status"], "SUPPORTED")
        sha_v1 = claim_lib.registry_sha256(v1)

        changed = claim("C1", [plan("balanced_accuracy", rule={
            "type": "confirmation_threshold", "metric": "balanced_accuracy", "direction": "maximize",
            "minimum_effect": 0.05, "statistical_plan_ref": "statistical_plan"})])
        v2 = claim_lib.build_registry("research-001", [hypothesis([changed])], version=2, parent_sha256=sha_v1,
                                      source="HUMAN_MIGRATION", change_reason="结果可见后提高阈值",
                                      results_visible_at_change=True)
        tree2 = {"research_id": "research-001", "hypotheses": [hypothesis([changed])],
                 "nodes": [node("CONFIRMATION", confirmation_metrics(0.03),
                                binding=claim_binding(self.root, v2))]}
        second = evaluate_tree(self.root, self.state, tree2, v2)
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
        evidence = evaluate_tree(self.root, self.state, tree, None, mode="LEGACY")
        self.assertEqual(evidence["claims"][0]["status"], "LEGACY_UNSTRUCTURED")
        self.assertEqual(evidence["hypotheses"][0]["status"], "LEGACY_UNSTRUCTURED")

    def test_required_receipt_without_claim_binding_is_invalid(self):
        """REQUIRED 下缺少 Claim Binding 的协议不能产生有效测量回执。"""
        c1 = claim("C1", [plan("balanced_accuracy")])
        registry = self.registry([c1])
        run_directory(self.root, "EXP002-H1")
        tree = {"research_id": "research-001", "hypotheses": [hypothesis([c1])],
                "nodes": [node("CONFIRMATION", confirmation_metrics(0.05))]}
        evidence = evaluate_hypothesis(self.root, self.state, tree, tree["hypotheses"][0],
                                       registry, claim_lib.registry_sha256(registry))
        record = evidence["claims"][0]["plans"][0]
        self.assertEqual(record["status"], "MEASUREMENT_INVALID")
        self.assertIsNone(record["receipt"])
        self.assertIn("缺少完整 Claim Contract 绑定", record["status_reason"])

    def test_derived_hypothesis_does_not_inherit_parent_claim_evidence(self):
        """v2 新登记的 H1-R1 不能复用 H1 的旧测量回执。"""
        h1 = scientific_hypothesis([scientific_claim()])
        derived = {**h1, "hypothesis_id": "H1-R1",
                   "scientific_claims": [scientific_claim()]}
        v1 = claim_lib.build_registry("research-001", [h1])
        claim_lib.freeze_registry(self.root, v1)
        v2 = claim_lib.extend_registry(
            self.root, "research-001", [h1, derived],
            change_reason="批准 H1-R1 后扩展 Registry")
        run_directory(self.root, "EXP002-H1")
        tree = {
            "research_id": "research-001",
            "hypotheses": [{"hypothesis_id": "H1", "status": "ACTIVE"},
                           {"hypothesis_id": "H1-R1", "status": "ACTIVE"}],
            "nodes": [node("CONFIRMATION", confirmation_metrics(0.05),
                           binding=claim_binding(self.root, v2))],
        }
        evidence = evaluate_tree(self.root, self.state, tree, v2)
        hypotheses = {item["hypothesis_id"]: item for item in evidence["hypotheses"]}
        self.assertEqual(hypotheses["H1"]["status"], "SUPPORTED")
        self.assertNotEqual(hypotheses["H1-R1"]["status"], "SUPPORTED")
        derived_claims = [claim for claim in evidence["claims"] if claim["hypothesis_id"] == "H1-R1"]
        self.assertTrue(derived_claims)
        self.assertTrue(all(plan["receipt"] is None
                            for claim in derived_claims for plan in claim["plans"]))

    def test_not_applicable_does_not_generate_claim_evidence(self):
        """NOT_APPLICABLE 不生成 Claim Evidence，也不隐式构建 Registry。"""
        tree = {"research_id": "research-001", "hypotheses": [], "nodes": []}
        self.assertIsNone(evaluate_tree(self.root, self.state, tree, None, mode="NOT_APPLICABLE"))

    def test_required_evaluate_tree_requires_frozen_registry(self):
        """REQUIRED 下 Registry 为 None 时不能隐式派生 LEGACY 证据。"""
        tree = {"research_id": "research-001", "hypotheses": [hypothesis(None)], "nodes": []}
        with self.assertRaisesRegex(ContractError, "REQUIRED 研究缺少冻结 Claim Registry"):
            evaluate_tree(self.root, self.state, tree, None)

    def test_legacy_claim_cannot_receive_new_contract_status(self):
        """旧 Claim 在 LEGACY 模式下只作历史展示，在 REQUIRED 模式下直接拒绝。"""
        legacy = claim_lib.build_registry(
            "research-001", [hypothesis(None)], source="LEGACY_DERIVED", allow_legacy=True)
        tree = {"research_id": "research-001", "hypotheses": [hypothesis(None)],
                "nodes": [node("CONFIRMATION", confirmation_metrics(0.2))]}
        evidence = evaluate_tree(self.root, self.state, tree, legacy, mode="LEGACY")
        self.assertEqual(evidence["claims"][0]["status"], "LEGACY_UNSTRUCTURED")
        with self.assertRaisesRegex(ContractError, "不能使用 H1 的 LEGACY Claim"):
            evaluate_tree(self.root, self.state, tree, legacy, mode="REQUIRED")


if __name__ == "__main__":
    unittest.main()
