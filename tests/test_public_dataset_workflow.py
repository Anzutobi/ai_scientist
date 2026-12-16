"""覆盖公开数据发现、冻结与 DA Worker 可行性门禁。"""
from email.message import Message
from io import BytesIO
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import da_worker
from scientist_core.contracts.loader import now_iso, read_json, sha256_file, write_json_atomic
from scientist_core.supervisor.audit import Ledger
from scientist_core.research.dataset_sources import DISCOVER, discover_sources, validate_public_dataset_url
from scientist_core.research.execution import ExecutionError, SupervisorAdapter
from scientist_core.research.planner import ResearchPlanner
from scientist_core.research.resources import GENERATED, prepare_resources
from scientist_core.stages.research_plan import _verify_public_sources

DATA = ("feature,label\n" + "".join(f"{row},{row % 2}\n" for row in range(18))).encode()
DIGEST = hashlib.sha256(DATA).hexdigest()
URL = "https://huggingface.co/datasets/demo/data/resolve/" + "a" * 40 + "/file.csv"


class Response(BytesIO):
    """模拟有响应头的匿名数据 HTTP 响应。"""

    def __init__(self, body=DATA):
        """提供 HEAD 与 GET 共用的长度和类型。"""
        super().__init__(body)
        self.headers = Message()
        self.headers["Content-Length"] = str(len(body))
        self.headers["Content-Type"] = "text/csv"
        self.status = 200

    def peek(self, size):
        """模拟下载流中不消费字节的预读。"""
        return self.getbuffer()[self.tell():self.tell() + size].tobytes()


def generated(source=DISCOVER):
    """构造可由通用后端执行的分类数据与指标约定。"""
    return {
        "task_type": "classification",
        "dataset": {"ref": "demo/data", "source": source, "format": "csv", "target": "label"},
        "metrics": {"accuracy": {"recipe": "accuracy", "direction": "maximize"}},
    }


class PublicSourceTests(unittest.TestCase):
    """验证 PLAN 仅探测来源，随后资源阶段才冻结数据。"""

    def test_pins_hub_file_and_reuses_source_plan(self):
        """从仓库元数据锁定版本、许可证、哈希和探测大小。"""
        repo = {"sha": "a" * 40, "cardData": {"license": "cc0-1.0"},
                "siblings": [{"rfilename": "file.csv", "size": len(DATA), "lfs": {"sha256": DIGEST}},
                             {"rfilename": "file.zip"}]}
        hypothesis = {"hypothesis_id": "H1", "related_evidence_ids": ["P1"],
                      "candidate_experiment_id": GENERATED, "generated_plan": generated()}
        with TemporaryDirectory() as folder:
            ctx = SimpleNamespace(path=lambda name: Path(folder) / name, state={"created_at": now_iso()},
                                  task={"budget": {"max_wall_minutes": 2}})
            with patch("scientist_core.research.dataset_sources.get_dataset_metadata",
                       return_value=repo), patch(
                "scientist_core.research.dataset_sources.open_public_dataset", return_value=Response()
            ) as opened:
                resolved, sources = _verify_public_sources(ctx, [hypothesis], [], {})
                opened.assert_called_once()
                self.assertEqual(opened.call_args.kwargs["method"], "HEAD")
                frozen = resolved[0]["generated_plan"]["dataset"].copy()
                self.assertEqual(frozen.pop("source_metadata")["provider_dataset_id"], "demo/data")
                self.assertEqual(frozen, {
                    **generated(URL)["dataset"], "revision": "a" * 40, "license": "cc0-1.0",
                    "size_bytes": len(DATA), "sha256": DIGEST,
                })
                self.assertEqual(sources["H1"]["candidates"][0]["status"], "AVAILABLE")
                self.assertEqual(_verify_public_sources(ctx, [hypothesis], [], {}), (resolved, sources))
                opened.assert_called_once()

    def test_rejects_unapproved_origins_and_requires_budget(self):
        """阻止越界来源、授权 URL 与容量超限的数据。"""
        for url in ("http://huggingface.co/x", "https://127.0.0.1/x",
                    "https://huggingface.co:444/x", "https://huggingface.co@localhost/x",
                    "https://huggingface.co/x?token=secret"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                validate_public_dataset_url(url)
        hypothesis = {"related_evidence_ids": ["P1"], "generated_plan": generated(URL)}
        with patch("scientist_core.research.dataset_sources.open_public_dataset", return_value=Response()):
            sources = discover_sources(hypothesis, [], {}, deadline=time.monotonic() + 10, byte_limit=7,
                                       task={"background": f"使用 {URL}"})
        self.assertEqual(sources[0]["status"], "UNAVAILABLE")

    def test_offline_planning_leaves_public_hypothesis_unavailable(self):
        """离线运行保留假设及原因，未发出任何数据请求。"""
        hypothesis = {"hypothesis_id": "H1", "related_evidence_ids": ["P1"],
                      "candidate_experiment_id": GENERATED, "generated_plan": generated()}
        with TemporaryDirectory() as folder, patch(
            "scientist_core.research.dataset_sources.get_dataset_metadata"
        ) as discover:
            ctx = SimpleNamespace(path=lambda name: Path(folder) / name, state={"created_at": now_iso()},
                                  task={"budget": {"max_wall_minutes": 2}, "constraints": {"offline": True}})
            resolved, sources = _verify_public_sources(ctx, [hypothesis], [], {})
            self.assertEqual(resolved[0]["candidate_experiment_id"], "unsupported")
            self.assertEqual(sources["H1"]["candidates"], [])
            discover.assert_not_called()

    def test_download_checks_size_and_hash(self):
        """保护选中的版本并在失败后清理部分数据。"""
        for digest in (DIGEST, "b" * 64):
            with self.subTest(digest=digest), TemporaryDirectory() as folder:
                directory = Path(folder)
                data = generated(URL)
                data["dataset"].update(sha256=digest, revision="a" * 40, size_bytes=len(DATA))
                with patch("scientist_core.research.resources.open_public_dataset", return_value=Response()) as opened:
                    if digest == DIGEST:
                        manifest = prepare_resources(directory, {"generated_plan": data},
                                                     deadline=time.monotonic() + 10, byte_limit=4096,
                                                     offline=False, pilot=None)
                        self.assertEqual(manifest["files"][0]["sha256"], DIGEST)
                        self.assertIn("downloaded_at", manifest["files"][0])
                    else:
                        with self.assertRaisesRegex(ValueError, "校验和不匹配"):
                            prepare_resources(directory, {"generated_plan": data}, deadline=time.monotonic() + 10,
                                              byte_limit=4096, offline=False, pilot=None)
                        self.assertFalse((directory / "resources/dataset").exists())
                    opened.assert_called_once()


class DatasetGate:
    """测试网关运行登记 Skill 并写出可校验回执。"""

    def execute_analysis_action(self, action, *, workspace):
        """只执行自带的统计脚本，模拟隔离环境内的标准输入输出。"""
        assert action["tool"] == "audit_dataset_quality"
        skill = Path(da_worker.__file__).parent / "skills/dataset-quality/scripts/audit_dataset.py"
        result = subprocess.run([sys.executable, str(skill)], cwd=workspace, text=True, encoding="utf-8",
                                input=json.dumps({"arguments": action["arguments"]}),
                                capture_output=True, timeout=5, check=True)
        return {"ok": True, "exit_code": 0, "stdout": result.stdout}

    def validate_analysis_artifacts(self, record, workspace):
        """按真实的回执字段绑定统计输出和数据集。"""
        receipt = {"analysis_id": record["task_id"], "artifact_state": "APPROVED",
                   "analysis_record_sha256": sha256_file(workspace / "analysis_record.json"),
                   "source_sha256": record["source_sha256"], "file_hashes": record["output_files"]}
        artifact_receipt = receipt
        artifact_receipt_path = workspace / "supervisor/artifact_receipt.json"
        artifact_receipt_path.parent.mkdir(parents=True, exist_ok=True)
        ledger = Ledger(artifact_receipt_path.parent)
        ledger.append("ANALYSIS_ARTIFACT_GATE", artifact_state=artifact_receipt["artifact_state"],
                      file_hashes=artifact_receipt["file_hashes"], violations=[])
        artifact_receipt["audit_sha256"] = ledger.digest
        write_json_atomic(artifact_receipt_path, artifact_receipt)
        return receipt


class DatasetAuditTests(unittest.TestCase):
    """验证 Planner 只收到已核验的质量证据。"""

    def test_audit_feasibility_and_confirmation_receipt(self):
        """同一数据快照及 Pilot 审核记录在确认实验中仅复用引用。"""
        with TemporaryDirectory() as folder:
            directory = Path(folder) / "pilot"
            spec = {"dataset_ref": "demo/data", "hypothesis_id": "H1", "task_type": "classification",
                    "research_question": "Can a baseline classify the rows?", "baseline_ref": "baseline",
                    "method_ref": "candidate", "primary_metric": "accuracy", "secondary_metrics": [],
                    "generated_plan": generated(URL)}
            for data, will_pass in ((DATA, True), (b"feature,label\n0,0\n1,1\n", False)):
                with self.subTest(usable=will_pass):
                    directory = directory.parent / ("pilot-good" if will_pass else "pilot-bad")
                    digest = hashlib.sha256(data).hexdigest()
                    with patch("scientist_core.research.resources.open_public_dataset", return_value=Response(data)):
                        manifest = prepare_resources(directory, spec, deadline=time.monotonic() + 10,
                                                     byte_limit=4096, offline=False, pilot=None)
                    adapter = object.__new__(SupervisorAdapter)
                    adapter.create_analysis_gateway = lambda **_: DatasetGate()
                    adapter.analysis_protocol_review = lambda task, sha: {
                        "verdict": "APPROVED", "draft": {"task": task, "dataset_sha256": sha},
                    }
                    received = []

                    def chat(messages):
                        """模拟 Planner，验证模型输入已绑定本次数据及统计。"""
                        payload = json.loads(messages[-1]["content"])
                        received.append(payload["quality_statistics"])
                        self.assertEqual(payload["resource"]["sha256"], digest)
                        return {"verdict": "SUITABLE", "reason": "字段支持两组训练"}

                    adapter.dataset_feasibility_review = ResearchPlanner(chat).assess_dataset
                    deadline = time.monotonic() + 10
                    if will_pass:
                        adapter._audit_dataset("research-1", spec, directory, manifest, deadline)
                        confirmation = directory.parent / "confirmation"
                        reused = prepare_resources(confirmation, spec, deadline=deadline,
                                                   byte_limit=4096, offline=True, pilot=directory)
                        self.assertEqual(reused, manifest)
                        adapter._verify_dataset_audit(confirmation, reused)
                        answer = directory / manifest["dataset_audit"]["directory"] / "answer.md"
                        answer.write_text("changed", encoding="utf-8")
                        with self.assertRaisesRegex(ExecutionError, "changed"):
                            adapter._verify_dataset_audit(confirmation, reused)
                        self.assertEqual(received[0]["target_distinct"], 2)
                        self.assertEqual(received[0]["class_counts_by_encoded_id"], [9, 9])
                    else:
                        with self.assertRaisesRegex(ExecutionError, "无法支持"):
                            adapter._audit_dataset("research-1", spec, directory, manifest, deadline)
                        audit = read_json(directory / "resources/manifest.json")["dataset_audit"]
                        self.assertEqual(audit["feasibility"]["verdict"], "UNSUITABLE")
                        self.assertIn("至少需要 12 条数据记录", received[0]["blockers"])
