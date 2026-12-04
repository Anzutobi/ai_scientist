"""Tests for the da-worker to Supervisor analysis adapter."""
from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import da_worker
from scientist_core.analysis.models import AnalysisTaskSpec
from scientist_core.analysis.service import DataAnalysisError, DataAnalysisService
from scientist_core.contracts.loader import sha256_file


class ScriptedGenerator:
    def __init__(self):
        self.actions = iter([
            da_worker.RunPythonAction(plan="Count the rows", code="print('rows=2')"),
            da_worker.AnswerAction(plan="Summarize the result", answer="The data has two rows."),
        ])

    def next_action(self, **_):
        return next(self.actions)


class FakeSupervisorGateway:
    def execute_analysis_action(self, action, *, workspace):
        self.action = action
        artifact_dir = workspace / "executions" / "fake"
        artifact_dir.mkdir()
        (artifact_dir / "code.py").write_text(action["code"], encoding="utf-8")
        return {"ok": True, "exit_code": 0, "stdout": "rows=2", "stderr": "",
                "timed_out": False, "artifact_dir": str(artifact_dir)}

    def validate_analysis_artifacts(self, record, workspace):
        for relative, digest in record["output_files"].items():
            if sha256_file(workspace / relative) != digest:
                return {"artifact_state": "QUARANTINED"}
        return {"artifact_state": "APPROVED", "analysis_id": record["task_id"]}


class DataAnalysisServiceTests(unittest.TestCase):
    def test_dataset_audit_requires_protocol_approval(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            dataset = root / "data.csv"
            dataset.write_text("x,y\n1,2\n", encoding="utf-8")
            run_directory = root / "runs" / "run-001"
            run_directory.mkdir(parents=True)
            task = AnalysisTaskSpec("audit-001", "research-001", "dataset_audit", {}, dataset_ref="dataset:v1")
            service = DataAnalysisService(lambda **_: FakeSupervisorGateway(), generator=ScriptedGenerator())

            with self.assertRaisesRegex(DataAnalysisError, "ProtocolManagement approval"):
                service.run(task, dataset_path=dataset, experiment_directory=run_directory)
            self.assertFalse((run_directory / "analysis").exists())

    def test_task_runs_actions_through_gateway_and_gates_outputs(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            dataset = root / "data.csv"
            dataset.write_text("x,y\n1,2\n", encoding="utf-8")
            run_directory = root / "runs" / "run-001"
            run_directory.mkdir(parents=True)
            gateway = FakeSupervisorGateway()
            service = DataAnalysisService(lambda **_: gateway, generator=ScriptedGenerator())
            task = AnalysisTaskSpec("audit-001", "research-001", "dataset_audit", {}, dataset_ref="dataset:v1")
            protocol_record = {
                "verdict": "APPROVED",
                "draft": {"task": task.to_dict(), "dataset_sha256": sha256_file(dataset)},
            }

            result = service.run(task, dataset_path=dataset, experiment_directory=run_directory,
                                 protocol_record=protocol_record)

            workspace = run_directory / "analysis" / "dataset_audit" / "audit-001"
            self.assertEqual(result["receipt"]["artifact_state"], "APPROVED")
            self.assertEqual(result["record"]["verification_status"], "NOT_REQUIRED")
            self.assertEqual((workspace / "answer.md").read_text(encoding="utf-8").strip(), "The data has two rows.")
            self.assertEqual(gateway.action["action"], "run_python")

    def test_error_diagnostic_requires_verified_source_before_preparing_worker(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            dataset = root / "predictions.csv"
            dataset.write_text("target,prediction\n0,1\n", encoding="utf-8")
            run_directory = root / "runs" / "run-001"
            run_directory.mkdir(parents=True)
            task = AnalysisTaskSpec("error-001", "research-001", "error_diagnostic",
                                    {"experiment_run_id": "run-001"})
            service = DataAnalysisService(lambda **_: FakeSupervisorGateway(), generator=ScriptedGenerator())

            with self.assertRaisesRegex(DataAnalysisError, "Supervisor-verified"):
                service.run(task, dataset_path=dataset, experiment_directory=run_directory)
            self.assertFalse((run_directory / "analysis").exists())

    def test_error_diagnostic_uses_only_verified_candidate_samples(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            supplied_dataset = root / "user_predictions.csv"
            supplied_dataset.write_text("target,prediction\n1,0\n", encoding="utf-8")
            run_directory = root / "runs" / "run-001"
            run_directory.mkdir(parents=True)
            gateway = FakeSupervisorGateway()
            service = DataAnalysisService(lambda **_: gateway, generator=ScriptedGenerator())
            task = AnalysisTaskSpec("error-001", "research-001", "error_diagnostic",
                                    {"experiment_run_id": "run-001"})
            verified_run = {
                "verification_status": "VERIFIED",
                "run_id": "run-001",
                "source_sha256": "a" * 64,
                "manifest_sha256": "b" * 64,
                "result_sha256": "c" * 64,
                "protocol_sha256": "d" * 64,
                "candidate_samples": [{
                    "cell_id": "cell-01-candidate", "seed": 42, "metric_values": {"accuracy": 0.5},
                    "sample_ids": [1], "targets": [0], "predictions": [0],
                }],
            }

            result = service.run(task, dataset_path=supplied_dataset, experiment_directory=run_directory,
                                 verified_run=verified_run)

            workspace = run_directory / "analysis" / "error_diagnostic" / "error-001"
            self.assertEqual(result["record"]["source_sha256"], "a" * 64)
            self.assertEqual(result["record"]["verification_status"], "VERIFIED")
            self.assertNotEqual(sha256_file(workspace / "data" / "verified_predictions.jsonl"),
                                sha256_file(supplied_dataset))
            self.assertIn('"target":0', (workspace / "data" / "verified_predictions.jsonl").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
