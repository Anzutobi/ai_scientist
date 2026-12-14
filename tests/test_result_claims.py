"""确定性结果 Claim 的生成、状态映射与证据绑定测试。"""
from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from scientist_core.contracts.loader import now_iso, sha256_file, write_json_atomic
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


if __name__ == "__main__":
    unittest.main()
