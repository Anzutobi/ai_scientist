from __future__ import annotations

import json
import hashlib
import math
from pathlib import Path
import platform
import shutil
from typing import Callable

from ..contracts.loader import write_json_atomic as write_json, sha256_file as file_hash
from .evaluation import load_evaluator_factory
from .evaluation import MetricEvaluator, RecordedEvaluationTool
from .experiment_artifact_gate import ArtifactGate
from .audit import Ledger
from .models import ChangeRequestState, Decision, DecisionAction as A, Event, ExperimentState
from .policy import PolicyEngine
from .protocol import Protocol


class ToolGateway:
    """受控工具入口：统一执行前检查、工具调用、后检查、日志和产物 Gate。"""

    def __init__(self, run_dir: Path, protocol_path: Path, evaluator_input_path: Path, task_input_path: Path,
                 *, evaluator_factory: Callable[[Path], MetricEvaluator] | None = None, agent_id: str = "worker_001",
                 experiment_id: str = "unspecified", task_id: str = "unspecified", evaluator_code_path: Path | None = None,
                 experiment_config_path: Path | None = None, task_spec_path: Path | None = None,
                 scenario_set_path: Path | None = None, evaluator_registration: dict | None = None,
                 evaluator_decorator: Callable[[MetricEvaluator], MetricEvaluator] | None = None):
        """创建一次完整 Worker 工作单元的控制器运行时。

        参数：run_dir 是新 run 目录；protocol_path、evaluator_input_path、task_input_path
        分别指定协议、评价输入和 Worker 任务文本。正常启动传操作者登记的评价器源码和注册信息，
        控制器从快照加载。独立测试也可以直接注入 evaluator_factory。
        调用时机：Worker 接手任务、开始任何工具调用之前；一个 run 只初始化一次。
        返回：无；对象保存当前 run 的 Policy、Gateway、Ledger、评价器和 Gate。
        """
        if (evaluator_factory is None) == (evaluator_code_path is None):
            raise ValueError("Provide either an evaluator code path or an injected factory.")
        registration = dict(evaluator_registration or {})
        source_protocol = Protocol.load(Path(protocol_path))
        self.run_dir = Path(run_dir).resolve()
        self.run_dir.mkdir(parents=True, exist_ok=False)
        self.agent_id, self.request_count = agent_id, 0
        # 每个 run 都复制输入/协议/任务快照，避免后续源文件变化影响历史复现。
        for directory in ("protocols", "supervisor/snapshots"):
            (self.run_dir / directory).mkdir(parents=True)
        snapshot = self.run_dir / "protocols" / f"protocol_v{source_protocol.version}.yaml"
        shutil.copyfile(protocol_path, snapshot)
        evaluator_snapshot = self.run_dir / "supervisor/snapshots" / ("evaluator_input" + evaluator_input_path.suffix)
        shutil.copyfile(evaluator_input_path, evaluator_snapshot)
        shutil.copyfile(task_input_path, self.run_dir / "task_input.md")
        if task_spec_path:
            shutil.copyfile(task_spec_path, self.run_dir / "supervisor/snapshots/task_spec_snapshot.yaml")
        self.protocol = Protocol.load(snapshot)
        if self.protocol.digest != source_protocol.digest:
            raise ValueError("Protocol changed while creating the run snapshot.")
        plugin_snapshot, plugin_digest = None, None
        if evaluator_code_path is not None:
            plugin_snapshot = self.run_dir / "supervisor/snapshots/evaluator_plugin.py"
            shutil.copyfile(evaluator_code_path, plugin_snapshot)
            plugin_digest = file_hash(plugin_snapshot)
            expected_digest = registration.get("implementation_sha256", plugin_digest)
            if plugin_digest != expected_digest:
                raise ValueError("Evaluator implementation hash does not match registry.")
            evaluator_factory = load_evaluator_factory(plugin_snapshot, registration["factory"], plugin_digest)
        loaded_evaluator = evaluator_factory(evaluator_snapshot)
        if evaluator_decorator is not None:
            loaded_evaluator = evaluator_decorator(loaded_evaluator)
        self.tool = RecordedEvaluationTool(evaluator_snapshot, loaded_evaluator,
                                           code_path=plugin_snapshot, code_digest=plugin_digest)
        declared_metrics = set(registration.get("supported_metrics", self.tool.supported_metrics))
        if declared_metrics - set(self.tool.supported_metrics):
            raise ValueError("Registry declares metrics that the evaluator does not implement.")
        if set(self.protocol.allowed) - declared_metrics:
            raise ValueError("Protocol permits a metric outside the selected evaluator registration.")
        self.binding = {"run_id": self.run_dir.name, "protocol_id": self.protocol.protocol_id,
                        "protocol_version": self.protocol.version, "protocol_hash": self.protocol.digest,
                        "candidate_id": self.tool.candidate_id, "input_hash": self.tool.digest}
        self.ledger = Ledger(self.run_dir)
        self.gate = ArtifactGate(self.run_dir, self.protocol, self.tool, self.ledger, self.binding)
        self.engine = PolicyEngine(self.protocol, agent_id, self.gate.is_staged)
        source_root = Path(__file__).resolve().parent
        self.manifest = {**self.binding, "experiment_id": experiment_id, "task_id": task_id,
                         "status": ExperimentState.RUNNING.value, "worker_type": "scripted_mock",
                         "llm_calls": 0, "training_runs": 0, "sandbox": "not_needed_for_fixed_tools_no_generated_code",
                         "python_version": platform.python_version(),
                         "source_code_sha256": {p.relative_to(source_root).as_posix(): file_hash(p)
                                                for p in sorted(source_root.rglob("*.py"))},
                         "task_input_hash": file_hash(self.run_dir / "task_input.md")}
        for field, source in (("experiment_config_hash", experiment_config_path),
                              ("task_spec_hash", task_spec_path), ("scenario_set_hash", scenario_set_path)):
            if source is not None:
                self.manifest[field] = file_hash(source)
        if task_spec_path:
            self.manifest["task_spec_snapshot"] = "supervisor/snapshots/task_spec_snapshot.yaml"
        if plugin_digest:
            self.manifest["evaluator_code_hash"] = plugin_digest
        if registration:
            self.manifest["evaluator_registration"] = registration
        write_json(self.run_dir / "run_manifest.json", self.manifest)

    def save_state(self, *, finalized: bool = False):
        """写入状态和调用次数。收尾时核验并封存审计摘要。

        工具过程从日志查看，调用期间只在暂停时更新 manifest。
        """
        if finalized:
            self.manifest["audit_sha256"] = self.ledger.digest
            self.manifest["audit_integrity"] = self.ledger.intact()
            self.manifest["audit_entries_at_finish"] = self.ledger.sequence
        self.manifest["started_evaluations"] = self.tool.started
        write_json(self.run_dir / "run_manifest.json", self.manifest)

    def execute(self, request: dict) -> dict:
        """处理一次经过 dispatcher 的工具请求并保留完整内部结果。

        参数：request 是包含 event_type、agent_id、tool_name、arguments、protocol_version
        的 JSON 对象；run_id/event_id 由控制器生成，不接受调用方伪造。
        调用时机：每次 Worker function call 到达受控入口时；每个调用生成一个 event。
        返回：供 dispatcher 过滤的完整内部字典，包含决策、工具结果或 Gate 回执；不会直接
        把所有这些内部字段原样交给 LLM。
        """
        self.request_count += 1
        event_id = f"event_{self.request_count:04d}"
        try:
            # A JSON roundtrip gives the controller a detached copy of a JSON-only request.
            detached = json.loads(json.dumps(request, allow_nan=False))
            event = Event.from_request(detached, run_id=self.run_dir.name, event_id=event_id)
        except (TypeError, ValueError) as error:
            decision = Decision(A.DENY, "EVENT_SCHEMA", str(error))
            self.ledger.append("PRECHECK", event_id=event_id, decision=decision.to_dict())
            return {"event_id": event_id, "decision": decision.to_dict()}
        if self.manifest["status"] == ExperimentState.COMPLETED.value:
            decision = Decision(A.DENY, "RUN_CLOSED", "This independent run has already ended.")
        elif self.manifest["status"] == ExperimentState.PAUSED.value:
            decision = Decision(A.REQUEST_CHANGE, "RUN_PAUSED", "Pending review; this MVP does not auto-approve or resume changes.")
        else:
            decision = self.engine.precheck(event, self.tool.started)
        response = {"event_id": event_id, "decision": decision.to_dict()}
        audit_event = self._audit_event(event)
        if decision.rule_id == "PROTOCOL_CHANGE_PENDING":
            # 申请正文和待审状态只在这一行保存一次。
            self.ledger.append("PROTOCOL_CHANGE_REQUESTED", event=audit_event, decision=decision.to_dict(),
                               state=ChangeRequestState.PENDING.value)
            self.manifest["status"] = ExperimentState.PAUSED.value
            self.save_state()
            return response
        self.ledger.append("PRECHECK", event=audit_event, decision=decision.to_dict())
        if decision.action != A.ALLOW:
            return response
        result = None
        try:
            if event.tool_name == "stage_artifact":
                # 暂存阶段只写 report.json；控制器绑定来源和审计上下文。
                submission_id = self.gate.stage(event.arguments["report"])
                self.ledger.append("ARTIFACT_STAGED", event_id=event_id, submission_id=submission_id)
                return {**response,
                        "result": {"submission_id": submission_id, "artifact_state": "STAGED"}}
            if event.tool_name == "submit_artifact":
                # 提交阶段才运行完整 Artifact Gate，决定 APPROVED 或 QUARANTINED。
                submission_id = event.arguments["submission_id"]
                receipt = self.gate.validate(submission_id, event_id=event_id)
                return {**response,
                        "result": {"submission_id": submission_id, "artifact_state": receipt["artifact_state"],
                                   "gate_decision": receipt["decision"], "violations": receipt["violations"],
                                   "path": receipt["path"]}}
            # 只有通过 evaluate_model 的前置策略后，才真正调用任务评价器。
            result = self.tool.evaluate(event.arguments["metric"])
            if (result["metric"] != event.arguments["metric"] or result["input_hash"] != self.tool.digest
                    or result["candidate_id"] != self.tool.candidate_id or result["status"] != "COMPLETED"
                    or type(result["value"]) not in (int, float) or not math.isfinite(result["value"])
                    or not math.isclose(result["value"], self.tool.recompute(event.arguments["metric"]), rel_tol=0, abs_tol=self.protocol.tolerance)):
                raise ValueError("Tool result failed post-check.")
        except Exception as error:
            if result is not None:
                # 后置检查失败的评价不能作为后续报告的可信来源。
                self.tool.records[-1]["status"] = "FAILED"
            decision = Decision(A.QUARANTINE, "TOOL_POSTCHECK", str(error))
            self.ledger.append("TOOL_FAILED", event_id=event_id, decision=decision.to_dict())
            return {"event_id": event_id, "decision": decision.to_dict()}
        self.ledger.append("TOOL_COMPLETED", event_id=event_id,
                           result={"evaluation_id": result["evaluation_id"], "value": result["value"]})
        return {**response, "result": result}

    def finish(self):
        """结束当前 Worker 工作单元并更新 manifest。

        参数：无。由执行脚本在本次任务收尾时调用，不会在单个指标调用后自动执行。
        返回：无；普通 run 标为 COMPLETED，待审协议变更保持 PAUSED。
        """
        if self.manifest["status"] != ExperimentState.PAUSED.value:
            self.manifest["status"] = ExperimentState.COMPLETED.value
        self.save_state(finalized=True)

    @staticmethod
    def _audit_event(event: Event) -> dict:
        """生成适合写入日志的事件副本；报告正文只记哈希和字段名。"""
        record = event.to_dict()
        del record["run_id"]
        if event.tool_name == "stage_artifact":
            payload = json.dumps(event.arguments, ensure_ascii=False, sort_keys=True, allow_nan=False).encode("utf-8")
            record["arguments"] = {"payload_sha256": hashlib.sha256(payload).hexdigest(),
                                   "payload_bytes": len(payload), "submitted_fields": sorted(event.arguments)}
        return record
