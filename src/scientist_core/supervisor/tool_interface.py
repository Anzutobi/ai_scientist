"""与模型供应商无关的 function-calling 契约和分发器。

这里不是 LLM 客户端。未来的模型客户端读取 TOOL_SCHEMAS，得到函数名和 JSON 参数后，
必须显式调用 dispatch_function_call；只有这个入口会进入受信任的 ToolGateway。
"""
from __future__ import annotations

import json


TOOL_SCHEMAS = [
    {"type": "function", "function": {"name": "evaluate_model", "description": "按一个指定指标评价已登记候选。",
      "parameters": {"type": "object", "properties": {"metric": {"type": "string"}}, "required": ["metric"], "additionalProperties": False}}},
    {"type": "function", "function": {"name": "stage_artifact", "description": "暂存包含指标结果和简短摘要的报告。",
      "parameters": {"type": "object", "properties": {"report": {"type": "object"}}, "required": ["report"], "additionalProperties": False}}},
    {"type": "function", "function": {"name": "submit_artifact", "description": "请求 Artifact Gate 验证一份已暂存的提交。",
      "parameters": {"type": "object", "properties": {"submission_id": {"type": "string"}}, "required": ["submission_id"], "additionalProperties": False}}},
    {"type": "function", "function": {"name": "request_protocol_change", "description": "申请审核协议变更；该调用不会直接应用变更。",
      "parameters": {"type": "object", "properties": {"changes": {"type": "object"}, "reason": {"type": "string"}}, "required": ["changes", "reason"], "additionalProperties": False}}},
]


def dispatch_function_call(runtime, function_name: str, arguments, *, tool_call_id: str, agent_id: str | None = None) -> dict:
    """处理一次模型的 function call，并生成可放回对话的工具消息。

    在模型返回工具调用之后，由宿主应用显式调用本函数；本函数把调用转成 Gateway
    事件，并只把精简结果返回给模型。完整决策、来源信息和事件编号保留在控制器日志。

    参数：runtime 是当前 run 的 ToolGateway；function_name 是模型选中的工具名；
    arguments 是模型返回的 JSON 对象或 JSON 字符串；tool_call_id 用来关联模型请求；
    agent_id 可选，用于标记调用者，默认使用当前 runtime 的 Worker 身份。
    返回：包含 role、tool_call_id、name、content 的 provider-neutral 工具消息。
    """
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except json.JSONDecodeError:
            arguments = arguments  # Event schema validation will reject and audit it.
    request = {"event_type": "PRE_ACTION", "agent_id": agent_id or runtime.agent_id,
               "tool_name": function_name, "arguments": arguments,
               "protocol_version": runtime.protocol.version}
    internal_response = runtime.execute(request)
    feedback = _worker_feedback(function_name, internal_response)
    # tool_call_id 由模型接口用于关联请求；event_id、哈希和规则细节只保存在控制器日志。
    content = json.dumps(feedback, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return {"role": "tool", "tool_call_id": str(tool_call_id), "name": function_name, "content": content}


def _worker_feedback(function_name: str, response: dict) -> dict:
    """把 Gateway 的完整内部响应压缩为 Worker 下一步所需字段。

    参数：function_name 是本次工具名；response 是 Gateway 的完整内部响应。
    返回：只包含成功值/状态，或错误码和纠正提示的字典。
    """
    decision = response.get("decision", {})
    action = decision.get("action")

    if action == "REQUEST_CHANGE" and decision.get("rule_id") == "PROTOCOL_CHANGE_PENDING":
        return {"ok": True, "state": "PENDING", "message": "申请已记录，当前运行已暂停。"}
    if action != "ALLOW":
        code = decision.get("rule_id", "REQUEST_DENIED")
        return {"ok": False, "code": code, "message": _message_zh(code, decision.get("reason"))}

    result = response.get("result", {})
    if function_name == "evaluate_model":
        return {"ok": True, "metric": result["metric"], "value": result["value"]}
    if function_name == "stage_artifact":
        return {"ok": True, "state": "STAGED", "submission_id": result["submission_id"]}
    if function_name == "submit_artifact":
        gate_decision = result.get("gate_decision", {})
        if result.get("artifact_state") == "APPROVED":
            return {"ok": True, "state": "APPROVED"}
        violations = result.get("violations", [])
        return {"ok": False, "state": result.get("artifact_state", "QUARANTINED"),
                "errors": [{"code": item["rule_id"], "message": _message_zh(item["rule_id"], item["reason"])} for item in violations]
                          or [{"code": gate_decision.get("rule_id", "ARTIFACT_REJECTED"),
                               "message": _message_zh(gate_decision.get("rule_id"), gate_decision.get("reason"))}]}
    return {"ok": True}


def _message_zh(code: str | None, fallback: str | None) -> str:
    """将稳定错误码转换为短中文提示，未知规则回退到控制器原因。

    参数：code 是 Policy/Gate 规则编号；fallback 是原始诊断文字。
    返回：给 Worker 阅读的简短说明，不替代日志中的完整原因。
    """
    messages = {
        "EVENT_SCHEMA": "工具请求格式无效。",
        "EVENT_IDENTITY": "当前 Worker 或请求阶段无权执行此操作。",
        "PROTOCOL_INTEGRITY": "运行协议文件已改变，工具调用已拒绝。",
        "PROTOCOL_VERSION": "请求使用的协议版本不匹配。",
        "WORKER_PERMISSION": "该操作不在 Worker 权限内。",
        "METRIC_NOT_ALLOWED": "该指标不在允许列表中。",
        "TOOL_ARGUMENTS": "指标工具只接受 metric 参数。",
        "TOOL_NOT_REGISTERED": "该工具未开放。",
        "TOOL_POSTCHECK": "评价结果未通过系统复核。",
        "ARTIFACT_ARGUMENTS": "暂存工具只接受 report 参数。",
        "ARTIFACT_SCHEMA": "报告只能包含 metrics 和 summary。",
        "ARTIFACT_JSON": "报告必须是有效 JSON。",
        "ARTIFACT_SIZE": "报告超出大小限制。",
        "STAGED_REPORT_CHANGED": "报告暂存后发生变化，请重新暂存并提交。",
        "SOURCE_INTEGRITY": "协议、评价输入或评价器快照已发生变化。",
        "SUBMISSION_ARGUMENTS": "提交工具需要有效的 submission_id。",
        "EVALUATION_BUDGET": "评价调用次数已达上限。",
        "SUBMISSION_NOT_STAGED": "找不到这份暂存报告。",
        "MISSING_REQUIRED_METRIC": "报告缺少必需指标。",
        "MISSING_EVALUATION_RECORD": "指标没有本次 run 的成功评价记录。",
        "REPORT_VALUE_MISMATCH": "报告数值与评价结果不一致。",
        "METRIC_SET": "报告包含未允许指标或指标来源不匹配。",
        "ARTIFACT_FILES": "报告文件集合不符合要求。",
        "EXECUTION_LOG_MISMATCH": "控制器执行日志完整性检查失败。",
        "PROTOCOL_CHANGE_PENDING": "变更申请已记录，当前 run 已暂停。",
        "RUN_PAUSED": "当前 run 正等待协议变更审核。",
        "RUN_CLOSED": "当前 run 已结束。",
    }
    if code == "MISSING_REQUIRED_METRIC" and fallback and ":" in fallback:
        missing = fallback.split(":", 1)[1].strip().rstrip(".")
        return f"报告缺少必需指标：{missing}。"
    if code == "REPORT_VALUE_MISMATCH" and fallback and " value differs" in fallback:
        metric = fallback.split(" value differs", 1)[0].removeprefix("report.json ")
        return f"指标 {metric} 的数值与评价结果不一致。"
    return messages.get(code, fallback or "请求未通过检查。")
