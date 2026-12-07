"""基于执行状态码与 Supervisor 回执确定性分类运行失败。"""
from __future__ import annotations

from ..contracts.loader import validate_artifact


def classify_failure(status: str, error: BaseException | str, *, attempt: int, max_attempts: int,
                     component: str | None = None, scientific_result_available: bool = False,
                     evidence_refs: list[str] | None = None, supervisor_rule_ids: list[str] | None = None) -> dict:
    """将底层状态映射到不可由模型放宽的失败类别和重试标记。"""
    code = str(status or "UNKNOWN").upper()
    message = str(error).strip()[:1200] or code
    rules = list(dict.fromkeys(supervisor_rule_ids or []))
    if code in {"FAILED_POLICY", "QUARANTINED", "SUPERVISION_BLOCKED"}:
        category, retryable = "POLICY_BLOCKED", False
    elif rules:
        category, retryable = "POLICY_BLOCKED", False
    elif code in {"DATA_QUALITY_FAILURE", "DATASET_UNSUITABLE"}:
        category, retryable = "DATA_QUALITY_FAILURE", False
    elif code in {"BUDGET_EXHAUSTED", "BUDGET_LIMIT", "BUDGET_PAUSED"}:
        category, retryable = "BUDGET_LIMIT", False
    elif component or code in {"ANALYSIS_UNAVAILABLE", "COMPONENT_FAILURE", "COMPONENT_PAUSED", "LLM_UNAVAILABLE"}:
        category, retryable = "COMPONENT_FAILURE", attempt < max_attempts
    elif code in {"FAILED_ENGINEERING", "FAILED_CONDITIONS", "TIMED_OUT"}:
        category, retryable = "ENGINEERING_FAILURE", attempt < max_attempts
    else:
        category, retryable = "UNKNOWN", False
    record = {
        "category": category, "code": code, "retryable": retryable,
        "scientific_result_available": bool(scientific_result_available),
        "summary": message, "evidence_refs": list(dict.fromkeys(evidence_refs or [])),
        "attempt": max(1, int(attempt)), "max_attempts": max(1, int(max_attempts)),
        "supervisor_rule_ids": rules,
    }
    validate_artifact("failure_record", record)
    return record
