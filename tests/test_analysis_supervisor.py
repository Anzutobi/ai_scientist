from __future__ import annotations

from base64 import b64encode
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scientist_core.contracts.loader import sha256_file, write_json_atomic
from scientist_core.research.analysis_bridge import _save_outputs
from scientist_core.research.analysis_runner import ARTIFACT_MARKER
from scientist_core.supervisor.analysis_gateway import AnalysisToolGateway


def policy_fixture(workspace: Path, *, max_actions: int = 1) -> tuple[dict, dict]:
    data_dir = workspace / "data"
    supervisor_dir = workspace / "supervisor"
    data_dir.mkdir(parents=True)
    supervisor_dir.mkdir()
    dataset = data_dir / "data.csv"
    dataset.write_text("x,y\n1,2\n", encoding="utf-8")
    task = {"task_id": "audit-001", "research_id": "research-001", "hypothesis_id": None,
            "analysis_type": "dataset_audit", "parameters": {}, "dataset_ref": "dataset:v1"}
    task_path = workspace / "analysis_task.json"
    write_json_atomic(task_path, task)
    dataset_hash = sha256_file(dataset)
    review_path = supervisor_dir / "analysis_review.json"
    review = {"verdict": "APPROVED", "draft": {"task": task, "dataset_sha256": dataset_hash}}
    write_json_atomic(review_path, review)
    policy = {
        "schema_version": 1,
        "task_id": task["task_id"],
        "analysis_type": task["analysis_type"],
        "task_spec_sha256": sha256_file(task_path),
        "source_sha256": dataset_hash,
        "dataset_relpath": "data/data.csv",
        "dataset_sha256": dataset_hash,
        "verification_status": "NOT_REQUIRED",
        "review_verdict": "APPROVED",
        "analysis_review_sha256": sha256_file(review_path),
        "verified_source_relpath": None,
        "verified_source_file_sha256": None,
        "allowed_skill_tools": ["summarize_csv"],
        "max_actions": max_actions,
        "max_wall_seconds": 300,
        "max_code_bytes": 100_000,
        "max_output_chars": 10_000,
        "max_artifact_bytes": 1_000_000,
        "timeout_seconds": 30,
        "created_at_epoch": time.time(),
    }
    write_json_atomic(supervisor_dir / "analysis_protocol.json", policy)
    return task, policy


class AnalysisGatewayTests(unittest.TestCase):
    def test_approved_python_action_runs_through_gateway_and_respects_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            policy_fixture(workspace)
            calls = []

            def executor(action, action_workspace, policy):
                calls.append((action, action_workspace, policy))
                return {"ok": True, "exit_code": 0, "stdout": "rows=1", "stderr": "",
                        "timed_out": False, "artifact_dir": str(action_workspace / "executions")}

            gateway = AnalysisToolGateway(workspace, executor)
            response = gateway.execute_analysis_action(
                {"action": "run_python", "plan": "summarize the dataset", "code": "print('rows=1')"},
                workspace=workspace,
            )
            self.assertTrue(response["ok"])
            self.assertEqual(len(calls), 1)
            denied = gateway.execute_analysis_action(
                {"action": "run_python", "plan": "try again", "code": "print('again')"},
                workspace=workspace,
            )
            self.assertFalse(denied["ok"])
            self.assertEqual(len(calls), 1)

    def test_unregistered_skill_and_tampered_dataset_are_denied_before_execution(self):
        for tamper in (False, True):
            with self.subTest(tamper=tamper), tempfile.TemporaryDirectory() as tmp:
                workspace = Path(tmp)
                policy_fixture(workspace)
                calls = []
                def executor(action, action_workspace, policy):
                    calls.append(action)
                    return {"ok": True, "exit_code": 0, "stdout": "", "stderr": "",
                            "timed_out": False, "artifact_dir": str(action_workspace / "executions")}

                gateway = AnalysisToolGateway(workspace, executor)
                if tamper:
                    (workspace / "data" / "data.csv").write_text("changed\n", encoding="utf-8")
                action = ({"action": "run_python", "plan": "read data", "code": "print(1)"} if tamper else
                          {"action": "run_skill", "plan": "use an unregistered skill", "tool": "escape",
                           "arguments": {}})
                response = gateway.execute_analysis_action(action, workspace=workspace)
                self.assertFalse(response["ok"])
                self.assertEqual(calls, [])

    def test_container_artifacts_are_extracted_before_the_mount_is_gone(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            destination = root / "output"
            destination.mkdir()
            log = root / "execution.log"
            inventory = {"tables/summary.csv": b64encode(b"n,mean\n2,3\n").decode("ascii")}
            log.write_bytes(b"script output\n" + ARTIFACT_MARKER + json.dumps(inventory).encode("ascii"))
            self.assertEqual(_save_outputs(log, destination, 100, 100), "script output")
            self.assertEqual((destination / "tables/summary.csv").read_bytes(), b"n,mean\n2,3\n")

    def test_artifact_gate_quarantines_a_changed_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            task, policy = policy_fixture(workspace)
            output = workspace / "answer.md"
            output.write_text("approved answer\n", encoding="utf-8")
            record = {
                "task_id": task["task_id"], "research_id": task["research_id"],
                "hypothesis_id": None, "analysis_type": task["analysis_type"], "experiment_run_id": None,
                "source_sha256": policy["source_sha256"],
                "verification_status": "NOT_REQUIRED",
                "output_files": {"analysis_task.json": sha256_file(workspace / "analysis_task.json"),
                                 "answer.md": sha256_file(output)},
            }
            record_path = workspace / "analysis_record.json"
            write_json_atomic(record_path, record)

            gateway = AnalysisToolGateway(workspace, lambda *_: {
                "ok": True, "exit_code": 0, "stdout": "done", "stderr": "",
                "timed_out": False, "artifact_dir": str(workspace / "executions"),
            })
            gateway.execute_analysis_action(
                {"action": "run_python", "plan": "summarize the data", "code": "print('done')"},
                workspace=workspace,
            )
            output.write_text("changed after record creation\n", encoding="utf-8")
            receipt = gateway.validate_analysis_artifacts(record, workspace)
            self.assertEqual(receipt["artifact_state"], "QUARANTINED")
            self.assertIn("ANALYSIS_OUTPUT_INVENTORY", [row["rule_id"] for row in receipt["violations"]])


if __name__ == "__main__":
    unittest.main()
