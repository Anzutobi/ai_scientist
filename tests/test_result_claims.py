"""确定性结果 Claim 的生成、状态映射与证据绑定测试。"""
from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from scientist_core.contracts.loader import now_iso, read_json, sha256_file, write_json_atomic
from scientist_core.research import claims as claim_lib
from scientist_core.research.result_claims import build_result_claims


def scientific_registry() -> dict:
    """构造一条带阈值的确认性科学主张注册表。"""
    hypothesis = {
        "hypothesis_id": "H1", "status": "ACTIVE",
        "scientific_claims": [{
            "claim_id": "C1", "statement": "The candidate improves balanced accuracy.",
            "metric": "balanced_accuracy", "direction": "maximize",
            "required_stage": "CONFIRMATION", "minimum_effect": 0.02,
        }],
    }
    return claim_lib.build_registry("research-001", [hypothesis])


def evidence_snapshot(registry: dict, *, status: str = "SUPPORTED") -> dict:
    return {
        "schema_version": 1, "research_id": "research-001", "generated_at": now_iso(),
        "registry": {"version": 1, "sha256": claim_lib.registry_sha256(registry)},
        "claims": [{
            "claim_id": "H1-C1", "hypothesis_id": "H1", "status": status,
            "status_reason": "按预登记规则判定", "plans": [{
                "plan_index": 0, "metric": "balanced_accuracy", "required_stage": "CONFIRMATION",
                "evidence_tier": "CONFIRMATORY", "decision_scope": "REGISTERED_SCIENTIFIC_CLAIM",
                "status": "MEASURED", "status_reason": "测量完成", "outcome": "SUPPORT",
                "receipt": {"run_id": "EXP002-H1", "baseline_value": 0.9, "candidate_value": 0.97,
                            "improvement": 0.07},
            }],
        }],
        "hypotheses": [{"hypothesis_id": "H1", "status": status, "claim_statuses": {"H1-C1": status}}],
    }


class ResultClaimTests(unittest.TestCase):
    """结果 Claim 只能由冻结注册表与已批准统计生成。"""

    def _package(self, root: Path) -> tuple[dict, dict]:
        registry = scientific_registry()
        claim_lib.freeze_registry(root, registry)
        write_json_atomic(root / "research" / "claim_evidence.json", evidence_snapshot(registry))
        analysis_path = "H1/runs/EXP002-H1/analysis/error_analysis/analysis.json"
        analysis = {"metric_diagnostics": {"metrics": {"balanced_accuracy": {
            "paired_delta": {"mean": 0.07}, "test": {"ci95": [0.02, 0.12]}, "p_adjusted": 0.018,
        }}}}
        write_json_atomic(root / analysis_path, analysis)
        dossier_path = "H1/runs/EXP002-H1/analysis/dossier.json"
        write_json_atomic(root / dossier_path, {"run_id": "EXP002-H1"})
        package = {
            "claim_registry": {"path": "plan/claims.v1.json",
                               "sha256": sha256_file(root / "plan" / "claims.v1.json")},
            "claim_evidence": {"path": "research/claim_evidence.json",
                               "sha256": sha256_file(root / "research" / "claim_evidence.json")},
            "experiment_dossiers": [{"run_id": "EXP002-H1", "dossier_path": dossier_path,
                                     "analysis_path": analysis_path}],
        }
        return package, {analysis_path: analysis}

    def test_result_claim_uses_frozen_status_and_approved_interval(self):
        """结果 Claim 写回预登记主张 ID、状态、区间与 p 值。"""
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            package, sources = self._package(root)
            claims = build_result_claims(root, package, sources)
            self.assertEqual(len(claims), 1)
            claim = claims[0]
            self.assertEqual(claim["claim_id"], "claim-001")
            self.assertEqual(claim["scientific_claim_id"], "H1-C1")
            self.assertEqual(claim["evidence_status"], "SUPPORTED")
            self.assertEqual(claim["claim_type"], "confirmatory")
            self.assertIn("0.9700", claim["text"])
            self.assertIn("0.9000", claim["text"])
            self.assertIn("[0.0200, 0.1200]", claim["text"])
            self.assertIn("0.0180", claim["text"])
            self.assertIn("H1-C1 was SUPPORTED", claim["text"])
            self.assertEqual(claim["supports"], ["H1"])

    def test_inconclusive_hypothesis_keeps_supported_claim_descriptive(self):
        """总体假设不确定时，单项支持 Claim 不能写成确认性结论。"""
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            package, sources = self._package(root)
            evidence_path = root / "research/claim_evidence.json"
            evidence = read_json(evidence_path)
            evidence["hypotheses"][0]["status"] = "INCONCLUSIVE"
            write_json_atomic(evidence_path, evidence)
            package["claim_evidence"]["sha256"] = sha256_file(evidence_path)
            claim = build_result_claims(root, package, sources)[0]
            self.assertEqual(claim["claim_type"], "descriptive")
            self.assertEqual(claim["evidence_status"], "SUPPORTED")

    def test_contradiction_becomes_negative_result_claim(self):
        """被反驳的确定性结果映射为负结果 Claim。"""
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            registry = scientific_registry()
            claim_lib.freeze_registry(root, registry)
            write_json_atomic(root / "research" / "claim_evidence.json",
                              evidence_snapshot(registry, status="CONTRADICTED"))
            package = {
                "claim_registry": {"path": "plan/claims.v1.json",
                                   "sha256": sha256_file(root / "plan" / "claims.v1.json")},
                "claim_evidence": {"path": "research/claim_evidence.json",
                                   "sha256": sha256_file(root / "research" / "claim_evidence.json")},
                "experiment_dossiers": [{"run_id": "EXP002-H1",
                                         "dossier_path": "H1/runs/EXP002-H1/analysis/dossier.json"}],
            }
            claims = build_result_claims(root, package, {})
            self.assertEqual(claims[0]["claim_type"], "negative_result")
            self.assertEqual(claims[0]["evidence_status"], "CONTRADICTED")

    def test_legacy_evidence_does_not_generate_result_claims(self):
        """LEGACY 证据不能生成确定性定量结论。"""
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            registry = claim_lib.build_registry(
                "research-001", [{"hypothesis_id": "H1", "status": "ACTIVE"}], allow_legacy=True)
            claim_lib.freeze_registry(root, registry)
            write_json_atomic(root / "research" / "claim_evidence.json", {
                "schema_version": 1, "research_id": "research-001", "generated_at": now_iso(),
                "registry": {"version": 1, "sha256": claim_lib.registry_sha256(registry)},
                "claims": [], "hypotheses": [{"hypothesis_id": "H1", "status": "LEGACY_UNSTRUCTURED",
                                              "claim_statuses": {}}],
            })
            package = {
                "claim_registry": {"path": "plan/claims.v1.json",
                                   "sha256": sha256_file(root / "plan" / "claims.v1.json")},
                "claim_evidence": {"path": "research/claim_evidence.json",
                                   "sha256": sha256_file(root / "research" / "claim_evidence.json")},
                "experiment_dossiers": [],
            }
            self.assertEqual(build_result_claims(root, package, {}), [])

    def test_dynamic_registry_v2_keeps_h1_and_derived_claims_separate(self):
        """Writer 读取 v2 Registry 时 H1 与 H1-R1 的 Claim/状态/支持对象不能混淆。"""
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            h1 = {"hypothesis_id": "H1", "status": "ACTIVE",
                  "scientific_claims": [{
                      "claim_id": "C1", "statement": "The candidate improves balanced accuracy.",
                      "metric": "balanced_accuracy", "direction": "maximize",
                      "required_stage": "CONFIRMATION", "minimum_effect": 0.02,
                  }]}
            derived = {"hypothesis_id": "H1-R1", "status": "ACTIVE",
                       "scientific_claims": [{
                           "claim_id": "C1", "statement": "The derived candidate improves balanced accuracy.",
                           "metric": "balanced_accuracy", "direction": "maximize",
                           "required_stage": "CONFIRMATION", "minimum_effect": 0.02,
                       }]}
            v1 = claim_lib.build_registry("research-001", [h1])
            claim_lib.freeze_registry(root, v1)
            v2 = claim_lib.extend_registry(
                root, "research-001", [h1, derived], change_reason="批准 H1-R1 后扩展 Registry")
            snapshot = {
                "schema_version": 1, "research_id": "research-001", "generated_at": now_iso(),
                "registry": {"version": 2, "sha256": claim_lib.registry_sha256(v2)},
                "claims": [
                    {"claim_id": "H1-C1", "hypothesis_id": "H1", "status": "SUPPORTED",
                     "status_reason": "按预登记规则判断", "plans": [{
                         "plan_index": 0, "metric": "balanced_accuracy", "required_stage": "CONFIRMATION",
                         "evidence_tier": "CONFIRMATORY", "decision_scope": "REGISTERED_SCIENTIFIC_CLAIM",
                         "status": "MEASURED", "status_reason": "测量有效", "outcome": "SUPPORT",
                         "receipt": {"run_id": "EXP002-H1", "baseline_value": 0.9,
                                     "candidate_value": 0.97, "improvement": 0.07}}]},
                    {"claim_id": "H1-R1-C1", "hypothesis_id": "H1-R1", "status": "CONTRADICTED",
                     "status_reason": "确认性证据反驳", "plans": [{
                         "plan_index": 0, "metric": "balanced_accuracy", "required_stage": "CONFIRMATION",
                         "evidence_tier": "CONFIRMATORY", "decision_scope": "REGISTERED_SCIENTIFIC_CLAIM",
                         "status": "MEASURED", "status_reason": "测量有效", "outcome": "CONTRADICTION",
                         "receipt": {"run_id": "EXP006-H1-R1", "baseline_value": 0.9,
                                     "candidate_value": 0.88, "improvement": -0.02}}]},
                ],
                "hypotheses": [
                    {"hypothesis_id": "H1", "status": "SUPPORTED", "claim_statuses": {"H1-C1": "SUPPORTED"}},
                    {"hypothesis_id": "H1-R1", "status": "CONTRADICTED",
                     "claim_statuses": {"H1-R1-C1": "CONTRADICTED"}},
                ],
            }
            write_json_atomic(root / "research" / "claim_evidence.json", snapshot)
            write_json_atomic(root / "H1" / "runs" / "EXP002-H1" / "analysis" / "dossier.json",
                              {"run_id": "EXP002-H1"})
            write_json_atomic(root / "H1-R1" / "runs" / "EXP006-H1-R1" / "analysis" / "dossier.json",
                              {"run_id": "EXP006-H1-R1"})
            package = {
                "claim_registry": {"path": "plan/claims.v2.json",
                                   "sha256": sha256_file(root / "plan" / "claims.v2.json")},
                "claim_evidence": {"path": "research/claim_evidence.json",
                                   "sha256": sha256_file(root / "research" / "claim_evidence.json")},
                "experiment_dossiers": [
                    {"run_id": "EXP002-H1", "dossier_path": "H1/runs/EXP002-H1/analysis/dossier.json"},
                    {"run_id": "EXP006-H1-R1", "dossier_path": "H1-R1/runs/EXP006-H1-R1/analysis/dossier.json"},
                ],
            }
            claims = build_result_claims(root, package, {})
            self.assertEqual(len(claims), 2)
            by_claim = {item["scientific_claim_id"]: item for item in claims}
            self.assertEqual(by_claim["H1-C1"]["supports"], ["H1"])
            self.assertEqual(by_claim["H1-R1-C1"]["supports"], ["H1-R1"])
            self.assertEqual(by_claim["H1-C1"]["claim_type"], "confirmatory")
            self.assertEqual(by_claim["H1-R1-C1"]["claim_type"], "negative_result")


if __name__ == "__main__":
    unittest.main()
