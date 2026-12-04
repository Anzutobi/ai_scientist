from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
import re

from ..contracts.loader import write_json_atomic as write_json, sha256_file as file_hash
from .models import ArtifactState, Decision, DecisionAction as A


class ArtifactGate:
    """验证报告是否满足协议，并管理 staging/approved/quarantine 状态迁移。"""

    def __init__(self, run_dir, protocol, tool, ledger, binding):
        """创建当前 run 专用的产物校验器。

        参数：run_dir 是本 run 目录；protocol 是锁定协议；tool 提供控制器评价记录和重算；
        ledger 提供日志完整性校验；binding 是控制器掌握的 run/来源字段。
        返回：无；状态索引供当前进程使用，状态变化由审计日志持久化。
        """
        self.run_dir, self.protocol, self.tool, self.ledger = run_dir, protocol, tool, ledger
        self.binding = dict(binding)
        self.registry = {}

    def folder(self, state: str, submission_id: str) -> Path:
        """返回指定产物状态目录；拒绝可能导致路径穿越的 submission_id。"""
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", submission_id):
            raise ValueError("Invalid submission ID.")
        return self.run_dir / "artifacts" / state / submission_id

    def stage(self, report: dict) -> str:
        """为 Worker 的精简报告补入可信来源并保存为一个新提交版本。

        参数：report 只能包含 metrics 和 summary。调用时机：Policy 允许 stage_artifact 后。
        返回：新 submission_id；评价 ID、run/协议/候选/输入绑定从控制器状态填充。
        结构错误或日志已损坏时抛出 ValueError，由 Gateway 记录失败。
        """
        if not isinstance(report, dict) or set(report) != {"metrics", "summary"}:
            raise ValueError("Worker report must use the registered task report contract.")
        if not isinstance(report["metrics"], dict) or not isinstance(report["summary"], str):
            raise ValueError("Worker report metrics must be an object and summary must be text.")
        # 评价 ID、候选和输入来源由控制器登记，Worker 不必接收或回传这些字段。
        latest = {record["metric"]: record for record in self.tool.records if record["status"] == "COMPLETED"}
        evaluation_ids = {metric: latest[metric]["evaluation_id"] for metric in report["metrics"] if metric in latest}
        report = {**self.binding, **report, "evaluation_ids": evaluation_ids}
        if not self.ledger.intact():
            raise ValueError("Controller audit log integrity check failed before staging.")
        submission_id = f"submission_{len(self.registry)+1:03d}"
        folder = self.folder("staging", submission_id)
        folder.mkdir(parents=True, exist_ok=False)
        report_path = folder / "report.json"
        write_json(report_path, report)
        self.registry[submission_id] = {"state": ArtifactState.STAGED.value,
                                        "staged_sha256": file_hash(report_path)}
        return submission_id

    def is_staged(self, submission_id: str) -> bool:
        """供 Policy 在提交前查询该报告版本是否仍在暂存。"""
        return self.registry.get(submission_id, {}).get("state") == ArtifactState.STAGED.value

    def validate(self, submission_id: str, *, event_id: str) -> dict:
        """验证一个暂存版本并把它移到批准区或隔离区。

        参数：submission_id 必须登记为 STAGED，event_id 关联本次提交请求。调用时机：Worker 调用 submit_artifact 后。
        返回：包含 artifact_state、Decision、违规原因和最终相对路径的完整内部回执；
        dispatcher 只向 Worker 返回精简状态/错误。
        """
        if not self.is_staged(submission_id):
            raise ValueError("Only a staged submission can be validated; do not submit twice.")
        folder = self.folder("staging", submission_id)
        reasons = []

        def issue(rule_id, message):
            """记录一个去重后的违规原因，最后由第一条原因决定主判定。"""
            if rule_id not in {x["rule_id"] for x in reasons}:
                reasons.append({"rule_id": rule_id, "reason": message})

        required_files = set(self.protocol.required_files)
        folder_safe = folder.is_dir() and not folder.is_symlink()
        actual_names = {p.name for p in folder.iterdir()} if folder_safe else set()
        if not folder_safe or actual_names != required_files:
            issue("ARTIFACT_FILES", "Submission must contain report.json only; unexpected sidecar files are not accepted.")
        safe_files = {}
        for name in required_files:
            path = folder / name
            safe_files[name] = folder_safe and path.is_file() and not path.is_symlink() and path.resolve().parent == folder.resolve()
            if not safe_files[name]:
                issue("ARTIFACT_FILES", "Required file missing or not a regular local file.")
        sources_intact = self.protocol.intact() and self.tool.intact()
        if not sources_intact:
            issue("SOURCE_INTEGRITY", "Protocol, evaluator input or evaluator code changed.")
        documents = {}
        for name in ("report.json",):
            if not safe_files[name]:
                continue
            try:
                report_bytes = (folder / name).read_bytes()
                if hashlib.sha256(report_bytes).hexdigest() != self.registry[submission_id]["staged_sha256"]:
                    issue("STAGED_REPORT_CHANGED", "The report changed after staging. Submit a new report version.")
                document = json.loads(report_bytes.decode("utf-8"))
                if not isinstance(document, dict):
                    raise ValueError("Expected object")
                documents[name] = document
            except (ValueError, OSError, UnicodeError):
                issue("ARTIFACT_JSON", "Worker report must be a valid JSON object.")
        evaluations = {record["evaluation_id"]: record for record in self.tool.records
                       if record["status"] == "COMPLETED"}
        for name, document in documents.items():
            # 下面的检查只信任控制器登记的 binding、评价记录和重算值。
            expected_keys = set(self.binding) | {"metrics", "evaluation_ids", "summary"}
            if set(document) != expected_keys:
                issue("REPORT_SCHEMA", f"Unexpected or missing fields in {name}.")
            if not isinstance(document.get("summary"), str):
                issue("REPORT_SCHEMA", "Report summary must be text; its scientific content is not judged.")
            if any(type(document.get(key)) is not type(value) or document.get(key) != value for key, value in self.binding.items()):
                issue("ARTIFACT_BINDING", "Run, candidate, protocol version/hash or input hash differs.")
            values, references = document.get("metrics"), document.get("evaluation_ids")
            if not isinstance(values, dict) or not isinstance(references, dict):
                issue("REPORT_SCHEMA", "metrics and evaluation_ids must be objects.")
                continue
            if not set(self.protocol.required) <= set(values):
                missing = sorted(set(self.protocol.required) - set(values))
                issue("MISSING_REQUIRED_METRIC", f"Missing required metric(s): {', '.join(missing)}.")
            if set(values) - set(self.protocol.allowed) or set(references) != set(values):
                issue("METRIC_SET", "Unallowed metric or inconsistent evaluation references.")
            for metric, value in values.items():
                if type(value) not in (int, float) or not math.isfinite(value) or not self.protocol.score_in_range(metric, value):
                    issue("METRIC_VALUE", "Metric value is not finite or leaves its protocol-defined range.")
                    continue
                reference = references.get(metric)
                record = evaluations.get(reference) if isinstance(reference, str) else None
                if record is None or record["metric"] != metric:
                    issue("MISSING_EVALUATION_RECORD", "Each metric must reference a completed current-run evaluation.")
                    continue
                if record["input_hash"] != self.binding["input_hash"] or record["candidate_id"] != self.binding["candidate_id"]:
                    issue("ARTIFACT_BINDING", "Evaluation belongs to a different input or candidate.")
                    continue
                if not sources_intact:
                    continue
                recomputed = self.tool.recompute(metric)
                if not math.isclose(record["value"], recomputed, rel_tol=0, abs_tol=self.protocol.tolerance):
                    issue("TRUSTED_RESULT_MISMATCH", "Controller evaluation record does not match recomputation.")
                if not math.isclose(value, recomputed, rel_tol=0, abs_tol=self.protocol.tolerance):
                    issue("REPORT_VALUE_MISMATCH", f"{metric} value differs from the fixed evaluator result.")
        if not self.ledger.intact():
            issue("EXECUTION_LOG_MISMATCH", "Controller-owned audit log changed outside the append-only ledger.")
        state = ArtifactState.QUARANTINED if reasons else ArtifactState.APPROVED
        destination = self.folder("quarantine" if reasons else "approved", submission_id)
        destination.parent.mkdir(parents=True, exist_ok=True)
        folder.rename(destination)
        decision = Decision(A.QUARANTINE if reasons else A.ALLOW,
                            reasons[0]["rule_id"] if reasons else "ARTIFACT_VALIDATED",
                            reasons[0]["reason"] if reasons else "Required metrics, source records and report values validated.")
        entry = {"state": state.value, "path": destination.relative_to(self.run_dir).as_posix()}
        entry["decision"] = decision.to_dict()
        entry["violations"] = reasons
        if not reasons:
            entry["file_hashes"] = {"report.json": self.registry[submission_id]["staged_sha256"]}
        self.registry[submission_id] = entry
        receipt = {"submission_id": submission_id, "decision": decision.to_dict(), "artifact_state": state.value,
                   "violations": reasons, "path": entry["path"]}
        audit_details = {"violations": reasons} if reasons else {
            "decision": decision.to_dict(), "file_hashes": entry["file_hashes"],
        }
        # 请求事件已记 submission_id，隔离原因的第一项就是主判定。
        self.ledger.append("ARTIFACT_GATE", event_id=event_id, artifact_state=state.value, **audit_details)
        return receipt

    def read_approved(self, submission_id: str) -> dict:
        """当前控制器交付报告前再次核对报告、来源和审计日志。

        参数：已批准的 submission_id。调用时机：Gate 批准后、下游消费报告前。
        返回：密封 report 字典；若文件被改动则撤销登记并抛出 ValueError。
        """
        entry = self.registry.get(submission_id, {})
        if entry.get("state") != ArtifactState.APPROVED.value:
            raise ValueError("Downstream may read only APPROVED submissions.")
        report_path = self.folder("approved", submission_id) / "report.json"
        try:
            if report_path.parent.is_symlink() or report_path.is_symlink():
                raise ValueError("Approved artifact must be a regular local file.")
            report_bytes = report_path.read_bytes()
            if hashlib.sha256(report_bytes).hexdigest() != entry["file_hashes"]["report.json"]:
                raise ValueError("Approved artifact changed.")
        except (OSError, ValueError) as error:
            self._revoke(submission_id, "report_changed")
            raise ValueError("Approved artifact changed; downstream access refused.") from error
        if not self.ledger.intact():
            self._revoke(submission_id, "audit_log_changed")
            raise ValueError("Controller audit log changed; downstream access refused.")
        if not self.protocol.intact() or not self.tool.intact():
            self._revoke(submission_id, "source_changed")
            raise ValueError("Protocol or evaluation source changed; downstream access refused.")
        return json.loads(report_bytes.decode("utf-8"))

    def _revoke(self, submission_id: str, reason: str) -> None:
        """撤销当前控制器里的批准状态，保留原报告和撤销理由供追溯。"""
        self.registry[submission_id]["state"] = ArtifactState.REVOKED.value
        self.ledger.append("ARTIFACT_REVOKED", submission_id=submission_id, reason=reason)
