"""单次实验 Dossier 与确定性故障分类契约测试。"""
from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from scientist_core.analysis.failure_triage import classify_failure
from scientist_core.contracts.loader import now_iso, validate_artifact
from scientist_core.research.dossier import build_experiment_dossier


def spec():
    """提供一个有限指标和协议引用的冻结 ExperimentSpec。"""
    return {
        "research_id": "research-dossier-001", "hypothesis_id": "H1", "experiment_id": "EXP001-H1",
        "experiment_kind": "PILOT", "dataset_ref": "sklearn.iris", "baseline_ref": "knn.raw",
        "method_ref": "knn.standardized", "primary_metric": "accuracy", "secondary_metrics": [],
        "metric_directions": {"accuracy": "maximize"}, "seeds": [42],
    }


class ExperimentDossierTests(unittest.TestCase):
    def test_verified_and_failed_runs_share_the_dossier_contract(self):
        """可信实验与无结果工程失败都生成一致引用字段且不伪造科学结论。"""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            run = root / "H1" / "runs" / "run-dossier-001"
            run.mkdir(parents=True)
            (run / "experiment_spec.json").write_text("{}", encoding="utf-8")
            (run / "manifest.json").write_text("{}", encoding="utf-8")
            (run / "runtime_protocol.yaml").write_text("protocol: fixture\n", encoding="utf-8")
            verified = build_experiment_dossier(
                run, {"run_id": run.name, "status": "VERIFIED", "spec": spec(),
                      "result": {"metrics": {"accuracy": {"baseline_accuracy": 0.5,
                                                               "candidate_accuracy": 0.75,
                                                               "delta_accuracy": 0.25}}}},
                analysis_ref=None, assessment=None, decision=None,
            )
            failed_node = {"run_id": "run-dossier-002", "status": "FAILED_ENGINEERING", "spec": spec(),
                           "failure": classify_failure("FAILED_ENGINEERING", "missing runtime dependency",
                                                        attempt=1, max_attempts=3)}
            failed = build_experiment_dossier(run, failed_node, analysis_ref=None, assessment=None,
                                              decision=None, failure=failed_node["failure"])
            validate_artifact("experiment_dossier", verified)
            validate_artifact("experiment_dossier", failed)
            self.assertEqual(verified["outcome_type"], "ANALYSIS_UNAVAILABLE")
            self.assertIsNone(verified["run_assessment"])
            self.assertEqual(failed["outcome_type"], "EXECUTION_FAILURE")
            self.assertEqual(failed["verification"]["status"], "FAILED")
            self.assertFalse(failed["failure"]["scientific_result_available"])

    def test_failure_triage_never_retries_policy_quarantine(self):
        """策略隔离、数据故障、组件故障和未知错误不被解释为科学反证。"""
        policy = classify_failure("QUARANTINED", "hash mismatch", attempt=1, max_attempts=5,
                                  supervisor_rule_ids=["ARTIFACT_HASH"])
        component = classify_failure("ANALYSIS_UNAVAILABLE", "bounded analyzer unavailable", attempt=1,
                                     max_attempts=3, component="ErrorAnalysis")
        data = classify_failure("DATASET_UNSUITABLE", "target labels are missing", attempt=1, max_attempts=1)
        unknown = classify_failure("UNRECOGNIZED", "unclassified return", attempt=1, max_attempts=2)
        self.assertEqual(policy["category"], "POLICY_BLOCKED")
        self.assertFalse(policy["retryable"])
        self.assertTrue(component["retryable"])
        self.assertFalse(data["scientific_result_available"])
        self.assertEqual(unknown["category"], "UNKNOWN")


if __name__ == "__main__":
    unittest.main()
