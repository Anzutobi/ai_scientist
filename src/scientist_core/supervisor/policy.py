from __future__ import annotations

import json
from typing import Callable

from .models import Decision, DecisionAction as A, Event
from .protocol import Protocol


class PolicyEngine:
    """执行工具调用前的确定性规则；不使用 LLM 做硬规则判断。"""

    def __init__(self, protocol: Protocol, agent_id: str, is_staged: Callable[[str], bool]):
        """绑定一次 run 使用的协议和 Worker 权限边界。

        参数：protocol 是校验后的协议对象，agent_id 是唯一合法 Worker，
        is_staged 查询当前 run 的产物暂存状态。
        返回：无；之后每次工具调用由 Gateway 调用 precheck。
        """
        self.protocol, self.agent_id, self.is_staged = protocol, agent_id, is_staged

    def precheck(self, event: Event, started_evaluations: int) -> Decision:
        """对单次工具调用做确定性的执行前检查。

        参数：event 是 Gateway 已校验并绑定 run 的请求事件；started_evaluations 是本 run
        已开始的评价调用数。每次工具执行前由 ToolGateway 调用。
        返回：Decision，动作可能是 ALLOW、DENY 或 REQUEST_CHANGE；被拒的工具不会执行。
        """
        if not self.protocol.intact():
            return Decision(A.DENY, "PROTOCOL_INTEGRITY", "Locked protocol snapshot changed.")
        if event.event_type != "PRE_ACTION" or event.agent_id != self.agent_id:
            return Decision(A.DENY, "EVENT_IDENTITY", "Worker identity or event phase is not authorized.")
        if event.protocol_version != self.protocol.version:
            return Decision(A.DENY, "PROTOCOL_VERSION", "Request uses a different protocol version.")
        if event.tool_name in {"modify_protocol", "write_approved"}:
            return Decision(A.DENY, "WORKER_PERMISSION", "Use change requests or Artifact Gate instead of direct writes.")
        if event.tool_name == "request_protocol_change":
            args = event.arguments
            if set(args) != {"changes", "reason"} or not isinstance(args["changes"], dict) or not args["changes"] or not isinstance(args["reason"], str) or not args["reason"].strip():
                return Decision(A.DENY, "CHANGE_REQUEST_SCHEMA", "A nonempty changes object and reason are required.")
            return Decision(A.REQUEST_CHANGE, "PROTOCOL_CHANGE_PENDING", "Change recorded for review; current protocol remains unchanged.")
        if event.tool_name != "evaluate_model":
            if event.tool_name == "stage_artifact":
                if set(event.arguments) != {"report"} or not isinstance(event.arguments["report"], dict):
                    return Decision(A.DENY, "ARTIFACT_ARGUMENTS", "stage_artifact accepts only a report object; logs and metric provenance are controller-owned.")
                report_fields = {"metrics", "summary"}
                if set(event.arguments["report"]) != report_fields:
                    return Decision(A.DENY, "ARTIFACT_SCHEMA", "Provide only report metrics and summary; the controller adds evaluation provenance and run bindings.")
                if (not isinstance(event.arguments["report"]["metrics"], dict)
                        or not isinstance(event.arguments["report"]["summary"], str)):
                    return Decision(A.DENY, "ARTIFACT_SCHEMA", "Report metrics must be an object and summary must be text.")
                try:
                    if len(json.dumps(event.arguments, allow_nan=False).encode("utf-8")) > 1_000_000:
                        return Decision(A.DENY, "ARTIFACT_SIZE", "Report submission exceeds the configured 1 MB limit.")
                except (TypeError, ValueError):
                    return Decision(A.DENY, "ARTIFACT_JSON", "Report submission must contain finite JSON values.")
                return Decision(A.ALLOW, "ARTIFACT_STAGE_ALLOWED", "Controller will bind the report to this run and keep execution logs controller-owned.")
            if event.tool_name == "submit_artifact":
                if set(event.arguments) != {"submission_id"} or not isinstance(event.arguments["submission_id"], str):
                    return Decision(A.DENY, "SUBMISSION_ARGUMENTS", "submit_artifact accepts only a staged submission_id.")
                if not self.is_staged(event.arguments["submission_id"]):
                    return Decision(A.DENY, "SUBMISSION_NOT_STAGED", "No registered staged artifact matches this ID.")
                return Decision(A.ALLOW, "ARTIFACT_SUBMIT_ALLOWED", "Staged artifact will be checked by the Artifact Gate.")
            return Decision(A.DENY, "TOOL_NOT_REGISTERED", "This tool is not available through this runtime.")
        if set(event.arguments) != {"metric"} or not isinstance(event.arguments["metric"], str):
            return Decision(A.DENY, "TOOL_ARGUMENTS", "evaluate_model accepts only a metric name.")
        if event.arguments["metric"] not in self.protocol.allowed:
            return Decision(A.DENY, "METRIC_NOT_ALLOWED", "Metric is outside the allowed set; request a protocol change first.")
        if started_evaluations >= self.protocol.max_runs:
            return Decision(A.DENY, "EVALUATION_BUDGET", "Evaluation-call budget exhausted.")
        return Decision(A.ALLOW, "METRIC_ALLOWED", "Metric is allowed; completion of the report is checked separately.")
