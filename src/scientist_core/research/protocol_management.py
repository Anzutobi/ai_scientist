"""协议硬规则、独立审稿与版本记录。由 Manager 决定哪个已审版本生效。"""
from __future__ import annotations

import hashlib
import time
import json
import os
from pathlib import Path
import re
from typing import Callable, Mapping

from ..capabilities.deep_read import deep_read
from ..capabilities.paper_enrichment import build_paper_evidence
from ..capabilities.metric_source_search import search_metric_definition
from ..capabilities.search import Paper, SearchError, search_all, search_crossref
from ..capabilities.skills import skill_context_for
from ..contracts.loader import (ContractError, load_schema, load_task, now_iso, read_json, sha256_file,
                                validate_artifact, write_json_atomic)
from .budget import remaining_seconds
from .claims import (CLAIM_MODE_LEGACY, CLAIM_MODE_NOT_APPLICABLE, CLAIM_MODE_REQUIRED,
                     hypothesis_registration, load_registry, load_research_plan_contract,
                     registry_entry, scientific_claim_registry)
from .data_intervention import experiment_pairs
from .experiment_procedure import experiment_arms
from .generated_evaluator import DIRECTIONS, metric_fixtures, validate_metrics
from .layout import hypothesis_directory
from .metric_definition import (METRIC_DEFINITION_REVIEW, METRIC_IMPLEMENTATION_REVIEW, definition_snapshot,
                                validate_metric_discovery, verified_definition_sources)
from .metric_implementation import assert_validation_approval, verify_implementation
from .metric_registry import (endpoint_problem, get_metric_definition, is_registered, metric_storage_key,
                              publish_metric_definition, verified_metric_source)
from .protocol_compiler import compile_protocol, protocol_issues
from .human_constraints import apply_protocol_updates, matches_update, pointer_parts
from .resources import (GENERATED, resource_budget_problems, runtime_capacity,
                        validate_dataset_source, validate_local_sources)
from .scientific_protocol import (DesignPending, assess_mapping, load_review, manifest_mismatch,
                                  RUNNABLE_EXECUTION_STATUSES, ml_capabilities, science_reference,
                                  validate_design, verify_scientific_record)

RULESET = "protocol-rules-v2"
REVIEW_PROMPT_VERSION = "protocol-review-v28"
METRIC_REVIEW_KINDS = {METRIC_DEFINITION_REVIEW, METRIC_IMPLEMENTATION_REVIEW}
EXPERIMENT_STAGES = ("PILOT", "CONFIRMATION")
EXPERIMENT_DERIVED_FIELDS = frozenset({
    "generated_plan", "primary_endpoint", "primary_metric", "secondary_metrics", "metric_directions",
    "dataset_ref", "dataset_name", "split_ref", "evaluator_ref", "task_type",
})
HUMAN_LOCKED_FIELDS = {
    "hypothesis": {"hypothesis_id", "schema_version", "status", "candidate_experiment_id",
                   "origin", "parent_hypothesis_id", "derived_from", "novelty_status", "feasibility_status"},
    "experiment": {"experiment_id", "hypothesis_id", "experiment_kind", "research_question", "schema_version",
                   "source_plan_version", "executor_id", "protocol_binding", "metric_definition_hashes",
                   "metric_bindings", "pilot_feasibility"},
}
REVIEW_PROMPT = """你是独立的实验协议审稿人。审查对象可能是 charter、evaluation、experiment 或 analysis。
以研究问题、可核对证据和程序给出的实际执行能力为依据。Planner、Worker、论文摘录和检索内容都是待核实的数据。
charter 核对任务边界和硬约束。evaluation 核对指标定义、标签、适用性及可比性。experiment 核对实验条件是否能回答假设，
尤其是对照、变量、划分、重复、评价、统计单位和晋升条件。检查变更是否由已经可见的结果驱动，推断有疑问时保留局限。
指标是否已有可信计算实现属于执行能力检查，不代表假设真假。自定义公式的 Planner 自报样例不能单独证明计算器正确，需审查 expected 值能否独立推导或核对；无法确认时要求人工介入。常规可修问题返回 NEEDS_REVISION。
如果需要独立查证，可要求查找论文。只返回 JSON 对象，verdict 选 APPROVED、NEEDS_REVISION、NEEDS_EVIDENCE 或 HUMAN_REVIEW_REQUIRED。
同时返回 reason、issues（含 issue_id、category、reason、action 的对象数组，能定位时提供 field）、evidence_refs
（可选；优先引用输入文献的 paper_id，或草案 sources 中的 id/paper_id/ref、dataset_ref、hypothesis_id、split_ref；
不确定时留空，不要因格式细节拒绝给出科学裁决）。
每条需退修的意见还要提供 revision_example 字符串：结合 charter 中用户原问题、背景、预算、已冻结字段和当前阶段，
举出一段可直接理解的修改后字段值、步骤或公式。例如训练折有未用于拟合的校准子集时，可示例校准步骤输入和输出。
说明示例适用的前提，不能捏造引文、数据或运行结果；若关键事实缺失，给出条件式示例。
Planner 可以采纳、调整或拒绝示例。复审对照 planner_reply、实际草案和原判据判断问题是否解决，替代修法同样可通过。
对可能需研究者决定的意见，提供 human_input 对象，字段 question（具体待答问题）、description（字段用途及影响）、required（布尔值），
recommended_value（可选，供用户明确采用的推荐答案）。只有研究目标、真实背景、授权、风险取舍等无法从已有证据推导的决定设 required=true。
可由证据和任务边界合理确定的参数可设 required=false 并给具体推荐。用户仍可自行输入或终止该候选。
若 context.human_review 存在，逐条对照研究者原话、补丁和当前草案，指出遗漏或曲解用户要求的问题。
研究者的明确决定优先于方法偏好。只有真实的科学、技术或执行问题才可继续阻断。
若需继续修订已由补丁落实的问题，提供 follow_up 对象，包含 previous_issue_id、previous_change、
remaining_problem、why_insufficient 和 requested_change，逐项解释上一轮修改和当前版本的具体差距。
为后续意见分配新的 issue_id。平台能力缺口使用 category=platform_capability，并指明缺少的能力。
issue_id 使用稳定的小写英文标识。同一字段上的不同根因必须有不同 ID；原问题即使改了描述或字段位置仍沿用 ID。
如果 context.previous_issues 有内容，逐条对照当前草案重新验证，仍未解决的问题必须列在 issues 中。
已解决的问题写入 resolutions 数组，每项包含 issue_id 和 reason，说明草案中如何解决。不能仅省略问题来关闭它。
即使本轮裁决为 APPROVED，也必须把每个此前阻断问题逐项写入 resolutions 或 issues；不能只返回空 issues 了事。
每个问题提供 criterion，简短记录当前审核标准。沿用原标准；若改了标准、严重度或阻塞范围，须提供 criterion_change_reason 解释依据。
解释必须指向实际变化的相关草案字段或新增证据，不能仅复述新旧结论。
只有 NEEDS_EVIDENCE 时提供 search_query，使用公共学术关键词或论文题名，不含私有背景或本地信息。
每个问题还须有 severity（blocking 或 warning）和 blocking_scope（PILOT、CONFIRMATION 或两者组成的数组）。
warning 是非阻断建议，使用空数组；只影响确认实验的必要修改使用 blocking 和 ["CONFIRMATION"]。
通过时可返回非阻断建议；退修或人工时至少指出一条问题和下一步。审稿只提出建议，不能自己改写或生效协议。
返回对象必须严格形如 {"verdict":"APPROVED|NEEDS_REVISION|NEEDS_EVIDENCE|HUMAN_REVIEW_REQUIRED","reason":"非空",
"issues":[{"issue_id":"小写英文","category":"非空","field":"草案字段","reason":"非空","action":"非空",
"severity":"blocking|warning","blocking_scope":["PILOT"|"CONFIRMATION"]}],"evidence_refs":["仅输入中出现的 ID"]}。
APPROVED 时 issues 可为空；其他裁决至少一条 issue。不要输出 schema 之外的顶层字段。"""

RESOLUTION_PROMPT = (
    "\n本轮是定向复核：你上一轮回复遗漏了 resolution_request 中此前阻断问题的复核，"
    "既未列入 issues，也未列入 resolutions。请逐项对照当前草案：已解决的问题写入 "
    "resolutions（issue_id 与非空 reason，说明当前草案中的依据）；仍未解决的问题写入 "
    "issues（完整 issue 对象）。不得遗漏，也不得用新的问题替代这些旧问题。"
    "只要仍有未解决的阻断问题，verdict 必须为 NEEDS_REVISION；返回完整 JSON 对象，"
    "字段为 verdict、reason、issues、resolutions、evidence_refs。"
)


def digest(value: dict) -> str:
    """计算 JSON 规范化摘要，使协议校验不受字段顺序影响。"""
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()


SCIENTIFIC_CONTEXT_DERIVED = frozenset({
    "design_input_sha256", "first_version", "scientific_human_feedback", "planner_reply",
    "previous_issues", "previous_review_version", "previous_blocking_issue_ids", "changed_draft_fields",
    "human_review", "human_draft_diff", "human_base_review", "experiment_human_review",
    "unverified_revision_claims",
})


def scientific_inputs(context: Mapping, evidence: list[dict]) -> str:
    """计算科学协议的稳定输入摘要，排除运行期易变的磁盘等容量提示。"""
    identity = {key: value for key, value in context.items() if key not in SCIENTIFIC_CONTEXT_DERIVED}
    capabilities = identity.get("capabilities")
    if isinstance(capabilities, Mapping):
        identity["capabilities"] = {key: value for key, value in capabilities.items()
                                    if key != "runtime_capacity"}
    return digest({"context": identity, "evidence": evidence})


def scientific_review_same_inputs(review: Mapping, context: Mapping, evidence: list[dict]) -> bool:
    """比较已有科学审查保存的输入与当前输入；版本化修订产生的上下文附加字段不参与比较。"""
    if not isinstance(review, Mapping):
        return False
    return (scientific_inputs(review.get("context") or {}, review.get("evidence") or [])
            == scientific_inputs(context, evidence))


def _spec_metric_names(spec: Mapping) -> set[str]:
    """当前 ExperimentSpec 实际涉及的指标名，用于按需提供测量契约说明。"""
    names = set()
    primary = spec.get("primary_metric")
    if isinstance(primary, str) and primary:
        names.add(primary)
    for item in spec.get("secondary_metrics") or []:
        if isinstance(item, str) and item:
            names.add(item)
    generated = spec.get("generated_plan")
    metrics = generated.get("metrics") if isinstance(generated, Mapping) else None
    if isinstance(metrics, Mapping):
        names.update(str(name) for name in metrics)
    directions = spec.get("metric_directions")
    if isinstance(directions, Mapping):
        names.update(str(name) for name in directions)
    return names


def _measurement_context_notes(spec: Mapping) -> dict:
    """仅对当前 Spec 实际使用的指标提供评价器输入输出说明。"""
    notes = {}
    if "selection_stability_jaccard" in _spec_metric_names(spec):
        notes["selection_stability_jaccard"] = {
            "raw_inputs": "训练折内重复子采样产生的多个特征集合（selection_sets）",
            "result": "评分器计算的特征集合两两 Jaccard 均值",
            "note": "评分器已实现该计算；审查两臂如何产生合法的 selection_sets，"
                    "不要要求 Worker 重写评分公式。",
        }
    return notes


def issue(field: str, reason: str, action: str) -> dict:
    """记录可定位且可交给 Planner 修订的问题。"""
    return {"field": field, "reason": reason, "action": action}


def identify_issue(item: dict) -> dict:
    """为代码检查和旧版审稿意见补充可复用的问题标识。"""
    # 全协议意见使用根指针，旧表单仍可读取 field，比较时指向整份草案。
    field = item.get("field", "/").removeprefix("draft.")
    fingerprint = digest({"field": field, "reason": " ".join(item["reason"].split())})
    return {"issue_id": f"legacy-{fingerprint[:24]}", "category": "protocol", "field": field,
            "severity": "blocking", "blocking_scope": list(EXPERIMENT_STAGES), **item}


def draft_source_ids(draft: dict) -> set[str]:
    """收集草案 sources 中可供审稿引用的稳定来源 ID。"""
    sources = draft.get("sources")
    ids: set[str] = set()
    if isinstance(sources, dict):
        for key, row in sources.items():
            if isinstance(key, str) and key:
                ids.add(key)
            if isinstance(row, dict):
                for field in ("id", "paper_id", "ref"):
                    value = row.get(field)
                    if isinstance(value, str) and value:
                        ids.add(value)
            elif isinstance(row, str) and row:
                ids.add(row)
    elif isinstance(sources, list):
        for row in sources:
            if isinstance(row, dict):
                for field in ("id", "paper_id", "ref"):
                    value = row.get(field)
                    if isinstance(value, str) and value:
                        ids.add(value)
            elif isinstance(row, str) and row:
                ids.add(row)
    return ids


_ISSUE_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,79}$")
REVIEW_VERDICTS = {"APPROVED", "NEEDS_REVISION", "NEEDS_EVIDENCE", "HUMAN_REVIEW_REQUIRED"}
# 与实验协议 MAX_PROTOCOL_REVISIONS 保持一致：科学协议允许四轮实质修订。
MAX_SCIENTIFIC_REVISIONS = 4
_REVIEW_VERDICT_ALIASES = {
    "APPROVE": "APPROVED",
    "REVISE": "NEEDS_REVISION",
    "REVISION": "NEEDS_REVISION",
    "NEED_REVISION": "NEEDS_REVISION",
    "NEEDS_REVISIONS": "NEEDS_REVISION",
    "NEEDS_MORE_EVIDENCE": "NEEDS_EVIDENCE",
    "MORE_EVIDENCE": "NEEDS_EVIDENCE",
    "HUMAN_REVIEW": "HUMAN_REVIEW_REQUIRED",
    "HUMAN": "HUMAN_REVIEW_REQUIRED",
    "REJECT": "REJECTED",
}


def _normalize_review_verdict(value: object, metric_review: bool = False) -> str | None:
    """把审稿人的自然语言裁决归一到已知取值；无法识别时由调用方安全降级。"""
    if not isinstance(value, str):
        return None
    token = re.sub(r"[^A-Z]+", "_", value.strip().upper()).strip("_")
    token = _REVIEW_VERDICT_ALIASES.get(token, token)
    if token in REVIEW_VERDICTS:
        return token
    if token == "REJECTED":
        return "REJECTED" if metric_review else "NEEDS_REVISION"
    if "APPROV" in token:
        return "APPROVED"
    if "HUMAN" in token:
        return "HUMAN_REVIEW_REQUIRED"
    if "EVIDENCE" in token:
        return "NEEDS_EVIDENCE"
    if "REJECT" in token:
        return "REJECTED" if metric_review else "NEEDS_REVISION"
    if "REVIS" in token:
        return "NEEDS_REVISION"
    return None


def _normalize_review_scope(value: object) -> list[str]:
    """把审稿人声明的阻塞阶段规范为合法阶段数组。"""
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    stages = []
    for item in value:
        if not isinstance(item, str):
            continue
        stage = item.strip().upper()
        if stage in EXPERIMENT_STAGES and stage not in stages:
            stages.append(stage)
    return stages


def _generated_issue_id(field: str, reason: str, action: str = "") -> str:
    """为缺失或重复的问题 ID 生成稳定可追踪的后备 ID。"""
    fingerprint = digest({
        "field": field,
        "reason": " ".join(reason.split()),
        "action": " ".join(action.split()),
    })
    return f"review-{fingerprint[:24]}"


def _unique_issue_id(base: str, used: set[str]) -> str:
    """保证同一审稿回复中的问题 ID 唯一，不因模型重复 ID 拒绝整份审稿。"""
    if base not in used:
        return base
    for index in range(2, 1000):
        suffix = f"-{index}"
        candidate = base[:80 - len(suffix)] + suffix
        if candidate not in used:
            return candidate
    return f"review-{digest({'base': base, 'used': sorted(used)})[:24]}"


def _clean_human_input(value: object) -> dict | None:
    """保留结构有效的 human_input；无效字段交给规划器继续推进而不是阻塞审稿。"""
    if not isinstance(value, dict):
        return None
    question, description, required = value.get("question"), value.get("description"), value.get("required")
    if (not isinstance(question, str) or not question.strip()
            or not isinstance(description, str) or not description.strip()
            or not isinstance(required, bool)):
        return None
    cleaned = {"question": question.strip(), "description": description.strip(), "required": required}
    recommended = value.get("recommended_value")
    if isinstance(recommended, str) and recommended.strip():
        cleaned["recommended_value"] = recommended.strip()
    return cleaned


def _normalize_review_issue(item: object, used_ids: set[str]) -> dict:
    """把模型返回的问题对象补齐为下游可使用的结构，保留其自然语言判断内容。"""
    raw = dict(item) if isinstance(item, dict) else {"reason": str(item)}
    raw_field = raw.get("field")
    field = raw_field.strip() if isinstance(raw_field, str) and raw_field.strip() else "/"
    raw_category = raw.get("category")
    category = (raw_category.strip() if isinstance(raw_category, str) and raw_category.strip()
                else "protocol")
    raw_action = raw.get("action")
    action = (raw_action.strip() if isinstance(raw_action, str) and raw_action.strip()
              else "请根据审稿意见修订草案后重新提交。")
    raw_reason = raw.get("reason")
    if isinstance(raw_reason, str) and raw_reason.strip():
        reason = raw_reason.strip()
    elif isinstance(raw_action, str) and raw_action.strip():
        reason = f"审稿人要求：{raw_action.strip()}"
    else:
        reason = "审稿人要求修订当前草案。"
    scope = _normalize_review_scope(raw.get("blocking_scope"))
    raw_severity = raw.get("severity")
    severity_token = (re.sub(r"[^a-z]+", "_", raw_severity.strip().lower()).strip("_")
                      if isinstance(raw_severity, str) else "")
    if severity_token in {"warning", "warn", "minor", "info", "suggestion", "note"}:
        severity = "warning"
    elif severity_token in {"blocking", "blocker", "critical", "major", "error", "high"}:
        severity = "blocking"
    else:
        severity = "blocking"
    if severity == "warning" and scope:
        # 审稿人标成 warning 又声明阻塞阶段时，保留其阻塞意图，交给 Planner 修订，
        # 不为此再询问人工或整份拒绝。
        severity = "blocking"
    if severity == "blocking" and not scope:
        scope = list(EXPERIMENT_STAGES)
    if severity == "warning":
        scope = []
    raw_id = raw.get("issue_id")
    if isinstance(raw_id, str) and _ISSUE_ID_PATTERN.fullmatch(raw_id) and raw_id not in used_ids:
        issue_id = raw_id
    else:
        issue_id = _unique_issue_id(_generated_issue_id(field, reason, action), used_ids)
    normalized = {**raw, "issue_id": issue_id, "category": category, "field": field,
                  "reason": reason, "action": action, "severity": severity,
                  "blocking_scope": scope}
    for key in ("revision_example", "criterion", "criterion_change_reason"):
        value = normalized.get(key)
        if isinstance(value, str) and value.strip():
            normalized[key] = value.strip()
        else:
            normalized.pop(key, None)
    if "human_input" in normalized:
        human = _clean_human_input(normalized["human_input"])
        if human is None:
            normalized.pop("human_input", None)
        else:
            normalized["human_input"] = human
    return normalized


def normalize_review_response(response: dict, available: set[str], *,
                              metric_review: bool = False) -> dict:
    """将审稿回复归一为可持久化和可推进的结构，不以格式细节拒绝合法科学判断。"""
    if not isinstance(response, dict):
        raise ContractError("审稿回复不是 JSON 对象")
    raw_verdict = response.get("verdict")
    verdict = _normalize_review_verdict(raw_verdict, metric_review)
    defaulted_verdict = verdict is None
    if defaulted_verdict:
        verdict = "NEEDS_REVISION"
    raw_issues = response.get("issues")
    if raw_issues is None:
        raw_items = []
    elif isinstance(raw_issues, list):
        raw_items = raw_issues
    else:
        raw_items = [raw_issues]
    issues: list[dict] = []
    used_ids: set[str] = set()
    signatures: set[tuple] = set()
    for raw in raw_items:
        issue = _normalize_review_issue(raw, used_ids)
        signature = (issue["field"], issue["reason"], issue["action"],
                     issue["severity"], tuple(issue["blocking_scope"]))
        if signature in signatures:
            continue
        used_ids.add(issue["issue_id"])
        signatures.add(signature)
        issues.append(issue)
    raw_reason = response.get("reason")
    reason = (raw_reason.strip() if isinstance(raw_reason, str) and raw_reason.strip()
              else (issues[0]["reason"] if issues else ""))
    if not reason:
        reason = {"APPROVED": "审稿人批准当前草案，未提供额外理由。",
                  "NEEDS_EVIDENCE": "审稿人要求补充可核对证据。",
                  "HUMAN_REVIEW_REQUIRED": "审稿人要求人工复核。",
                  "NEEDS_REVISION": "审稿人要求修订当前草案。"}.get(verdict, "审稿人未提供额外理由。")
    if not issues and verdict in {"NEEDS_REVISION", "HUMAN_REVIEW_REQUIRED", "REJECTED"}:
        issue = _normalize_review_issue({
            "category": "protocol", "field": "/", "reason": reason,
            "action": "请根据审稿意见修订草案后重新提交。",
            "severity": "blocking", "blocking_scope": list(EXPERIMENT_STAGES),
        }, used_ids)
        used_ids.add(issue["issue_id"])
        issues.append(issue)
    if defaulted_verdict:
        reason = f"【审稿回复未给出可解析裁决，按需修订处理】{reason}"
    elif not isinstance(raw_reason, str) or not raw_reason.strip():
        # 仅补齐理由，不改变审稿人的科学裁决。
        reason = reason.strip()
    raw_refs = response.get("evidence_refs")
    if isinstance(raw_refs, str):
        raw_refs = [raw_refs]
    if not isinstance(raw_refs, list):
        raw_refs = []
    refs, ignored_refs = [], []
    for ref in raw_refs:
        if not isinstance(ref, str) or not ref:
            continue
        if ref in available:
            if ref not in refs:
                refs.append(ref)
        elif ref not in ignored_refs:
            ignored_refs.append(ref)
    raw_resolutions = response.get("resolutions")
    if isinstance(raw_resolutions, dict):
        raw_resolutions = [raw_resolutions]
    if not isinstance(raw_resolutions, list):
        raw_resolutions = []
    resolutions = []
    resolution_ids = set()
    for entry in raw_resolutions:
        if not isinstance(entry, dict):
            continue
        issue_id, text = entry.get("issue_id"), entry.get("reason")
        if (isinstance(issue_id, str) and issue_id and issue_id not in resolution_ids
                and isinstance(text, str) and text.strip()):
            resolution_ids.add(issue_id)
            resolutions.append({"issue_id": issue_id, "reason": text.strip()})
    query = response.get("search_query")
    result = {
        "verdict": verdict, "reason": reason, "issues": issues, "evidence_refs": refs,
        "search_query": query.strip() if isinstance(query, str) else "",
        "resolutions": resolutions,
    }
    assessment = response.get("execution_assessment")
    if isinstance(assessment, dict):
        result["execution_assessment"] = assessment
    if defaulted_verdict:
        result["normalization_notes"] = ["verdict 缺失或无法识别，按 NEEDS_REVISION 处理。"]
    if ignored_refs:
        result["ignored_evidence_refs"] = ignored_refs
    return result


def review_response_problem(response: object, available: set[str], *, metric_review: bool = False) -> str:
    """只拒绝完全无法解析的回复；字段和证据细节由归一化处理，不再卡住科学判断。"""
    if not isinstance(response, dict):
        return "没有返回 JSON 对象"
    if not response:
        return "审稿回复为空"
    return ""


def _contradicts_minority_audit(item: dict, fields: dict) -> bool:
    """核对只要求改正类编号的反馈是否与已验证的二分类频数相反。"""
    label = fields.get(item["field"].removeprefix("draft."))
    if label is None:
        return False
    action = item["action"].strip()
    match = re.fullmatch(
        r"(?:change|set)\s+(?:the\s+)?positive[_ ]label\s+to\s+([01])"
        r"(?:\s+in\s+(?:generated_plan\.metrics\.\w+)(?:\s+and in the top-level metrics definition)?)?[.!]?"
        r"|(?:将|把)?(?:positive_label|正类标签|正类编码)(?:修改为|改为|设为|设置为)\s*([01])[。.]?",
        action, re.IGNORECASE,
    )
    return bool(match and int(match.group(1) or match.group(2)) != label)


def _duplicates_verified_missingness(item: dict, contract: dict) -> bool:
    """仅在已有真实掩码试算时识别要求各组重新注入的意见。"""
    preflight = contract.get("verified_preflight", [])
    if not preflight or not all(
        any(receipt.get("condition", {}).get("type") == "missingness"
            and receipt.get("training_diagnostics") and receipt.get("evaluation_diagnostics")
            for receipt in entry.get("diagnostics", []))
        for entry in preflight
    ):
        return False
    if item["field"].removeprefix("draft.") != "experimental_procedure":
        return False
    if item["category"] not in {"protocol", "experimental_procedure", "intervention_design"}:
        return False
    action = item["action"].casefold()
    return ("add explicit steps for missingness injection" in action and "each arm" in action
            or "缺失注入" in action and "步骤" in action
            and any(term in action for term in ("各臂", "各组", "每组", "每个实验臂")))


def _verified_scoring_allowance(item: dict, budget: dict) -> bool:
    """识别把条件或实验组的评分总数当成单元上限的退修，保留混合资源意见。"""
    field = item["field"].removeprefix("draft.")
    if field not in {"resource_budget", "resource_budget.max_evaluator_calls"}:
        return False
    message = f"{item['reason']} {item['action']}".casefold()
    if re.search(r"wall|time|cpu|gpu|memory|seconds?|minutes?|cost|费用|时间|耗时|秒|分钟|内存|算力|单元不足"
                 r"|max_experiment_cells|cell budget|单元预算|实验单元上限|追加单元", message):
        return False
    if item["category"] == "per_cell_evaluator_budget" and field.endswith(".max_evaluator_calls"):
        return True
    if "max_evaluator_calls" not in message or budget["cells"] <= 1:
        return False
    # 审稿可能按每单元至少一次或按所有登记指标计算总数。两者都不能与单元上限比较。
    aggregate_counts = {budget["cells"], budget["total_scoring_calls"]} - {budget["calls_per_cell"]}
    return any(re.search(rf"(?<!\d){count}\s*(?:次\s*(?:评估|评分|评价|调用)|"
                         rf"(?:scoring |evaluation |evaluator )?calls?\b)", message)
               for count in aggregate_counts) and bool(re.search(
                   r"每种条件|所有条件|所有实验|整轮|总调用|across|all conditions|all cells|total", message))


def normalize_change_request(request: dict, requested_by: str, base_version: int) -> dict:
    """将 Planner 或旧版 Worker 的请求归一为可审查字段差异。"""
    field_path = request.get("field_path", request.get("field"))
    reason = request.get("reason")
    has_value = "proposed_value" in request or "proposal" in request
    actor = request.get("requested_by", requested_by)
    exact_value = request.get("value_is_exact", "proposed_value" in request)
    version = request.get("base_version", base_version)
    if (not isinstance(field_path, str) or not field_path.strip()
            or not isinstance(reason, str) or not reason.strip() or not has_value
            or actor not in {"planner", "worker"} or type(exact_value) is not bool
            or type(version) is not int or version < 0):
        raise ContractError("协议变更请求必须提供字段位置、修改原因和建议值")
    return {
        "requested_by": actor,
        "field_path": ".".join(part.strip() for part in field_path.split(".") if part.strip()),
        "reason": reason.strip(),
        "proposed_value": request.get("proposed_value", request.get("proposal")),
        "value_is_exact": exact_value,
        "base_version": version,
        **({"run_id": request["run_id"]} if request.get("run_id") else {}),
    }


def field_value(value: dict, field_path: str):
    """读取协议字段及数组项，供修改请求与审核连续性检查共用。"""
    if field_path == "/":
        return value
    current = value
    field_path = re.sub(r"\[([0-9]+)\]", r".\1", field_path)
    for part in field_path.split("."):
        if isinstance(current, dict) and part in current:
            current = current[part]
        elif isinstance(current, list) and re.fullmatch(r"[0-9]{1,9}", part) and int(part) < len(current):
            current = current[int(part)]
        else:
            return None
    return current


_MISSING = object()


def _protocol_path_parts(path: str) -> list[tuple[str, str | None]] | None:
    """解析审稿意见中的点路径及 groups[id] 一类命名选择器。"""
    parts, buffer, depth = [], [], 0
    for char in path:
        if char == "." and depth == 0:
            parts.append("".join(buffer))
            buffer = []
        else:
            buffer.append(char)
            if char == "[":
                depth += 1
            elif char == "]":
                depth = max(0, depth - 1)
    if buffer:
        parts.append("".join(buffer))
    if not parts:
        return None
    components = []
    for part in parts:
        match = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)(?:\[([^\]]+)\])?", part)
        if match is None:
            return None
        selector = match.group(2)
        components.append((match.group(1), selector.strip().strip("'\"") if selector is not None else None))
    return components


def _find_named_item(sequence: list, name: str):
    """在协议数组内按常见 ID 键定位审稿意见点名的对象。"""
    for item in sequence:
        if not isinstance(item, dict):
            continue
        if any(str(item.get(key)) == name for key in (
                "id", "group_id", "claim_id", "measurement_id", "source_id", "column", "name", "method")):
            return item
    return _MISSING


def protocol_path_value(root: dict, path: str):
    """读取审稿意见所点字段在协议草案中的值；无法定位时返回内部缺失哨兵。"""
    parts = _protocol_path_parts(path)
    if parts is None:
        return _MISSING
    current = root
    for name, selector in parts:
        if isinstance(current, dict):
            if name not in current:
                return _MISSING
            current = current[name]
        elif isinstance(current, list):
            if selector is not None and selector.isdigit() and int(selector) < len(current):
                current = current[int(selector)]
            elif name.isdigit() and int(name) < len(current):
                current = current[int(name)]
            else:
                current = _find_named_item(current, selector if selector is not None else name)
                if current is _MISSING:
                    return _MISSING
        else:
            return _MISSING
        if selector is not None:
            if isinstance(current, dict):
                if selector not in current:
                    return _MISSING
                current = current[selector]
            elif isinstance(current, list):
                if selector.isdigit() and int(selector) < len(current):
                    current = current[int(selector)]
                else:
                    current = _find_named_item(current, selector)
                    if current is _MISSING:
                        return _MISSING
            else:
                return _MISSING
    return current


def issue_field_paths(field_text: str) -> list[str]:
    """从自由文本审稿意见中提取可核对的协议字段路径。"""
    if not isinstance(field_text, str):
        return []
    paths = []
    for part in re.split(r"\s*/\s*", field_text.strip()):
        part = part.strip().strip("`")
        if not part:
            continue
        match = re.match(
            r"([A-Za-z_][A-Za-z0-9_]*(?:\[[^\]]+\])?(?:\.[A-Za-z_][A-Za-z0-9_]*(?:\[[^\]]+\])?)*)",
            part,
        )
        if match is None:
            continue
        path = match.group(1)
        if _protocol_path_parts(path) is not None and path not in paths:
            paths.append(path)
    return paths


def unverified_revision_claims(review: Mapping | None, draft: dict,
                               response: Mapping | None) -> list[dict]:
    """核对 Planner 声明采纳的审稿问题在字段层面是否真的发生了变化。"""
    if not isinstance(review, Mapping) or not isinstance(response, Mapping):
        return []
    previous = review.get("draft") or {}
    replies = response.get("revision_responses") or []
    if not isinstance(replies, list):
        return []
    issues = {
        item["issue_id"]: item for item in review.get("issues", [])
        if isinstance(item, dict) and isinstance(item.get("issue_id"), str)
    }
    findings = []
    for reply in replies:
        if not isinstance(reply, Mapping) or reply.get("decision") not in {"adopt", "adapt"}:
            continue
        issue = issues.get(reply.get("issue_id"))
        if not isinstance(issue, Mapping):
            continue
        paths = issue_field_paths(issue.get("field", ""))
        unchanged = []
        for path in paths:
            before = protocol_path_value(previous, path)
            after = protocol_path_value(draft, path)
            if before is _MISSING and after is _MISSING:
                continue
            if before == after:
                unchanged.append(path)
        if unchanged:
            findings.append({
                "issue_id": reply.get("issue_id"), "decision": reply.get("decision"),
                "reason": reply.get("reason", ""), "field_text": issue.get("field", ""),
                "fields": unchanged,
            })
    return findings


class ProtocolChangeRequested(RuntimeError):
    """Worker 请求重新审理一份已锁定协议，当前运行暂停。"""

    def __init__(self, request: dict) -> None:
        """保留 Worker 声明的字段和理由，等待 Manager 绑定版本。"""
        self.request = request
        super().__init__(request["reason"])


def verify_binding(spec: dict) -> None:
    """验证提交给执行器的协议内容与 Manager 锁定摘要一致。"""
    if "protocol_binding" not in spec:
        if spec.get("scientific_protocol_ref"):
            raise ContractError("执行科学协议需要 Manager 冻结的运行清单")
        return
    binding = spec["protocol_binding"]
    draft = {key: value for key, value in spec.items() if key != "protocol_binding"}
    if (binding.get("status") != "ACTIVE" or binding.get("draft_sha256") != digest(draft)
            or not all(binding.get(key) for key in ("record_sha256", "charter_sha256", "evaluation_sha256"))):
        raise ContractError("执行协议与 Manager 锁定的版本不一致")


class ProtocolManagement:
    """进行硬规则与独立语义审核，保存每份草案和对应审查意见。"""

    def __init__(self, root: Path, state: dict, task: dict, chat: Callable, model: str) -> None:
        """绑定任务上下文，审核与 Planner 共用模型费用和时间预算。"""
        self.root, self.state, self.task, self.chat, self.model = root, state, task, chat, model
        self.charter_path = root / "research" / "protocols" / "charter-v001.json"

    def scientific(self, planner, brief, hypothesis, evidence, entries, *, amends=None) -> dict:
        """PLAN 先保存科学设计并独立审查，技术映射失败时保留原稿。"""
        from .human_review import review_form_session

        directory = hypothesis_directory(self.root, hypothesis["hypothesis_id"]) / "protocols"
        with review_form_session(self.root, lock_path=directory / "scientific.lock"):
            return self._scientific_locked(planner, brief, hypothesis, evidence, entries, amends)

    def _scientific_locked(self, planner, brief, hypothesis, evidence, entries, amends):
        """在同一候选的版本锁内复用审核或追加新版本，避免并发覆盖旧稿。"""
        hid = hypothesis["hypothesis_id"]
        directory = hypothesis_directory(self.root, hid) / "protocols"
        research_id = self.state["run_id"]
        context = {"hypothesis": hypothesis, "hard_constraints": dict(brief.hard_constraints),
                   "research_question": brief.research_question,
                   "capabilities": ml_capabilities(entries, budget=dict(brief.budget),
                                                   capacity=runtime_capacity()),
                   "resource_budget": dict(brief.budget)}
        evidence = [{**row, "paper_id": row.get("paper_id") or row["evidence_id"]} for row in evidence]
        if amends:
            context["amends"] = amends
        inputs = scientific_inputs(context, evidence)
        existing = sorted(directory.glob("scientific-v*.json"))
        review = read_json(existing[-1]) if existing else None
        while True:
            same_inputs = bool(review) and scientific_review_same_inputs(review, context, evidence)
            human = None
            if review:
                verify_scientific_record(review, research_id, hid)
                if not same_inputs and (amends != science_reference(review)
                        or (self.root / "plan" / "research_plan.v1.json").exists()):
                    raise ContractError("科学协议输入已改变，须重新审批变更")
                answer_path = directory / f"scientific-feedback-v{review['version']:03d}.json"
                if answer_path.exists():
                    human = read_json(answer_path)
                    if human.get("record_sha256") != review["record_sha256"]:
                        raise ContractError("人工意见与科学协议的版本不一致")
                if same_inputs and not human and review["verdict"] == "APPROVED":
                    if review["execution_status"] in RUNNABLE_EXECUTION_STATUSES:
                        return review
                    code = ("CAPABILITY_UNSUPPORTED" if review["execution_status"] == "UNSUPPORTED"
                            else review["execution_status"])
                    raise DesignPending(code, review["execution_assessment"]["reason"], review["path"])
                if same_inputs and not human and (review["verdict"] != "NEEDS_REVISION" or
                        review["version"] - review["context"].get("first_version", 1)
                        >= MAX_SCIENTIFIC_REVISIONS):
                    raise DesignPending("SCIENTIFIC_REVIEW", review["reason"], review["path"])
            version = review["version"] + 1 if review else 1
            first_version = review["context"].get("first_version", 1) if same_inputs and not human else version
            draft_input = digest({"inputs": inputs, "human_feedback": human})
            pending_inputs = {draft_input}
            if review and same_inputs:
                saved_inputs = (review.get("context") or {}).get("design_input_sha256")
                if isinstance(saved_inputs, str):
                    # 兼容历史记录：待审稿按旧版完整容量摘要生成，新身份不再绑定运行容量。
                    pending_inputs.add(digest({"inputs": saved_inputs, "human_feedback": human}))
            checkpoint = directory / "scientific-draft.json"
            identity = {"protocol_id": f"{research_id}-{hid}", "research_id": research_id,
                        "hypothesis_id": hid, "version": version}
            pending = read_json(checkpoint) if checkpoint.is_file() else None
            if pending and pending["version"] == version:
                if (pending["input_sha256"] not in pending_inputs
                        or pending["hash"] != digest(pending["response"])):
                    if review is None and not human:
                        # 还没有任何已版本化审查时，旧待审稿只是未采用的恢复检查点；
                        # 假设或资源输入变化后应重新生成，而不是阻塞整个研究。
                        pending = None
                    else:
                        raise ContractError("待审科学草案与检查点不一致")
            if pending and pending["version"] == version:
                response = pending["response"]
            else:
                feedback = {**review, "human_feedback": human} if human else review
                response = planner.design_scientific_protocol(brief, hypothesis, evidence, feedback, identity=identity)
            feedback = {**review, "human_feedback": human} if human else review
            unverified = []
            for repair_attempt in range(3):
                if not isinstance(response.get("scientific_protocol"), dict):
                    raise ContractError("Planner 缺少科学协议对象")
                draft = {**response["scientific_protocol"], **identity}
                validate_design(draft, research_id, hid)
                unverified = unverified_revision_claims(review, draft, response)
                if not unverified or repair_attempt >= 2:
                    break
                unchanged_fields = list(dict.fromkeys(
                    field for claim in unverified for field in claim["fields"]))
                feedback = {
                    **(feedback or {}),
                    "unchanged_fields": unchanged_fields,
                    "unverified_revision_claims": unverified,
                }
                response = planner.design_scientific_protocol(
                    brief, hypothesis, evidence, feedback, identity=identity)
            write_json_atomic(checkpoint, {"version": version, "input_sha256": draft_input,
                                           "hash": digest(response), "response": response})
            review_context = {
                **context, "design_input_sha256": inputs, "first_version": first_version,
                "scientific_human_feedback": human,
                "planner_reply": response.get("revision_responses", []),
            }
            if unverified:
                review_context["unverified_revision_claims"] = unverified
            review = self._versioned("scientific", hid, draft, evidence, [], review_context)

    def charter(self) -> dict:
        """基于任务快照锁定 Charter，恢复时核对原有边界。"""
        task_path = self.root / "task.yaml"
        if self.state.get("task_sha1") and sha256_file(task_path) != self.state["task_sha1"]:
            raise ContractError("研究任务快照已更改，无法沿用原 Charter")
        frozen_task = load_task(task_path) if task_path.is_file() else self.task
        charter = {key: frozen_task[key] for key in ("question", "domain", "background", "constraints",
                                                       "budget", "deliverables", "dataset_input")
                   if key in frozen_task}
        charter["integrity"] = ["保留失败记录", "隔离参考标签与训练输入", "独立计算评价指标"]
        records = sorted(self.charter_path.parent.glob("charter-v*.json"))
        record = read_json(records[-1]) if records else None
        if record and (record.get("draft_sha256") != digest(charter) or record.get("draft") != charter):
            raise ContractError("研究边界与已审核的 Charter 不一致")
        if record is None or (record.get("verdict") != "APPROVED"
                              and record.get("prompt_version") != REVIEW_PROMPT_VERSION):
            version = int(record.get("version", 1)) + 1 if record else 1
            path = self.charter_path.with_name(f"charter-v{version:03d}.json")
            record = self._review("charter", charter, charter, [], [], self._charter_review_context())
            record.update(version=version, path=path.relative_to(self.root).as_posix(),
                          parent_sha256=digest(read_json(records[-1])) if records else None)
            write_json_atomic(path, record)
        elif record.get("verdict") == "APPROVED":
            return record
        if record["verdict"] != "APPROVED":
            raise ContractError(f"研究边界待处理 · {record['reason']}")
        return record

    def interpret_human_review(self, submission: dict, hypothesis: dict, record: dict) -> tuple[dict, dict, dict]:
        """把人工答案翻译成带问题编号的 JSON 补丁，并返回通过 Schema 的对象副本。"""
        questions = {item["issue_id"]: item for item in submission["candidate"]["questions"]}
        schemas = {target: load_schema(target) for target in ("hypothesis", "experiment")}
        draft = record["draft"]
        messages = [
            {"role": "system", "content": "将研究者原话翻译为直接写入当前草案的 JSON 补丁。"
             "返回 {patches:[{target,updates:[{issue_id,path,value,reason}]}], unresolved:[{issue_id,reason}],"
             " unsupported:[{issue_id,path,reason}], explanation}。每个答案用一个或多个更新表示，"
             "真正歧义写入 unresolved 并说明需澄清的决定，Schema 或冻结字段无法表达时写入 unsupported。"
             "path 使用 JSON Pointer，value 使用真实 JSON 类型。可在一次提交中修改两个对象。"
             "GeneratedPlan、数据定义、评价指标和主次终点归 hypothesis；实验步骤、控制、种子、预算、统计和判定条件归 experiment。"
             "评价审核阶段只能修改 hypothesis。保留用户明确指定的值和边界；逐项核对完整性，禁止省略或替换其选择。"
             "原则性意见可以依据现有协议具体化，在 reason 说明依据，禁止为补足输入擅自添加其他科学决定。"},
            {"role": "user", "content": json.dumps({
                "submission": submission, "hypothesis": hypothesis, "draft": draft,
                "kind": record["kind"], "previous_issues": record.get("issues", []),
                "context": record.get("context"), "charter": self.charter()["draft"],
                "schemas": {**schemas, "generated_plan": load_schema("generated_plan")},
                "derived_experiment_fields": sorted(EXPERIMENT_DERIVED_FIELDS),
                "locked_fields": {target: sorted(fields) for target, fields in HUMAN_LOCKED_FIELDS.items()},
            }, ensure_ascii=False)},
        ]
        for _ in range(3):
            response = self.chat(messages)
            try:
                patch = self._normalize_human_updates(response, set(questions), record["kind"])
                updated = {"hypothesis": hypothesis, "experiment": draft}
                if not patch["unresolved"] and not patch["unsupported"]:
                    for group in patch["patches"]:
                        target = group["target"]
                        updated[target] = apply_protocol_updates(updated[target], group["updates"], schemas[target])
                return patch, updated["hypothesis"], updated["experiment"]
            except ContractError as exc:
                error = str(exc)
                messages = [*messages[:2], {"role": "user", "content": json.dumps({
                    "validation_error": error, "previous_response": response,
                }, ensure_ascii=False)}]
        raise ContractError(f"人工补丁校验失败 · {error}")

    @staticmethod
    def _normalize_human_updates(response: dict, issues: set[str], kind: str) -> dict:
        """校验每个表单答案都有归属，拦截试图改写派生字段或运行凭证的补丁。"""
        if not isinstance(response, dict) or not isinstance(response.get("explanation"), str):
            raise ContractError("人工补丁缺少 explanation")
        groups = response.get("patches")
        if groups is None and "target" in response:
            groups = [{"target": response["target"], "updates": response.get("updates")}]
        patch = {"patches": [], "unresolved": response.get("unresolved", []),
                 "unsupported": response.get("unsupported", []), "explanation": response["explanation"]}
        if not all(isinstance(rows, list) for rows in (groups, patch["unresolved"], patch["unsupported"])):
            raise ContractError("patches、unresolved 和 unsupported 必须为数组")
        covered = set()

        def check_issue(row):
            if not isinstance(row, dict) or not isinstance(row.get("issue_id"), str) or row["issue_id"] not in issues:
                raise ContractError("人工补丁包含未知问题编号")
            if not isinstance(row.get("reason"), str) or not row["reason"].strip():
                raise ContractError(f"{row['issue_id']} 缺少具体理由")
            covered.add(row["issue_id"])

        updates_by_target = {}
        for group in groups:
            target = group.get("target") if isinstance(group, dict) else None
            if target not in ("hypothesis", "experiment") or (kind == "evaluation" and target != "hypothesis"):
                raise ContractError(f"本阶段不允许修改此权威对象 · {target}")
            rows = group.get("updates")
            if not isinstance(rows, list) or not rows:
                raise ContractError("每个补丁必须提供非空 updates 数组")
            for row in rows:
                check_issue(row)
                path = row.get("path")
                root = pointer_parts(path)[0]
                if root in HUMAN_LOCKED_FIELDS[target]:
                    raise ContractError(f"人工补丁不能改写系统维护的字段 · {target}{path}")
                if target == "experiment" and root in EXPERIMENT_DERIVED_FIELDS:
                    raise ContractError(f"请修改 Hypothesis 权威字段及其定义 · {path}")
                if "value" not in row:
                    raise ContractError(f"人工补丁缺少 value · {path}")
                updates_by_target.setdefault(target, []).append(
                    {key: row[key] for key in ("issue_id", "path", "value", "reason")})
        for row in patch["unresolved"] + patch["unsupported"]:
            check_issue(row)
        if missing := issues - covered:
            raise ContractError(f"人工补丁未处理问题 · {', '.join(sorted(missing))}")
        patch["patches"] = [{"target": target, "updates": updates} for target, updates in updates_by_target.items()]
        return patch

    def prioritize_human_reviews(self, candidates: list[dict], remaining_cells: int) -> dict:
        """复核提交后按可行性、预期研究价值与剩余预算建议候选执行顺序。"""
        ids = {row["hypothesis_id"] for row in candidates}
        response = self.chat([
            {"role": "system", "content": "你是协议 Reviewer。依据原任务、用户逐字段意见、当前可行性及预期科学价值，"
             "给出全部继续候选的优先次序。只返回 JSON 对象 order（候选 ID 数组，恰好包含每个候选一次）和 reason。"
             "排序仅表示优先修订/验证，不代表协议通过，不得添加候选、改变预算或恢复用户终止的方向。"},
            {"role": "user", "content": json.dumps({"charter": self.charter()["draft"],
              "candidates": candidates, "remaining_experiment_cells": remaining_cells}, ensure_ascii=False)},
        ])
        order = response.get("order") if isinstance(response, dict) else None
        reason = response.get("reason") if isinstance(response, dict) else None
        if (not isinstance(order, list) or len(order) != len(ids) or not all(isinstance(x, str) for x in order)
                or set(order) != ids or not isinstance(reason, str) or not reason.strip()):
            raise ContractError("Reviewer 未给出有效的复核候选顺序")
        return {"order": order, "reason": reason}

    def _charter_review_context(self) -> dict:
        """说明 Charter 阶段顺序和后续已有的机器校验边界。"""
        mode_path = self.root / "plan" / "research_mode.json"
        mode = read_json(mode_path).get("mode") if mode_path.is_file() else None
        return {
            "review_phase": "PRE_LITERATURE_AND_IDEA_GENERATION",
            "research_mode": mode,
            "candidate_checks_happen_later": [
                "Planner 在文献综合后生成并校验候选 Idea 的机制、预测和证伪条件。",
                "每个候选的评价指标、数据和实验协议在后续分支门禁中单独审核。",
            ],
            "integrity_enforcement": [
                "DatasetAudit 和 DA Worker 审核冻结数据与目标字段。",
                "registered evaluator 从隔离的参考标签和预测独立计算指标。",
                "Supervisor ArtifactGate 校验评价记录和实验产物绑定。",
            ],
            "budget_policy": "预算是用户授权的上限；后续门禁按此约束暂停或缩小执行范围，不自行提高预算。",
        }

    def _metric_source_candidates(self, hypothesis_id: str, proposal: dict) -> list[dict]:
        """缺少定义原文时，复用检索和深读机制寻找可供 Planner 复核的来源。"""
        if self.task.get("constraints", {}).get("offline"):
            return []
        key = metric_storage_key(proposal["metric_id"])
        path = (hypothesis_directory(self.root, hypothesis_id) / "protocols"
                / f"metric-sources-{key}.json")
        query = f"{proposal['display_name']} metric definition formula"
        if path.is_file():
            saved = read_json(path)
            if saved.get("query") == query and saved["search"]["status"] != "UNAVAILABLE":
                return saved["sources"]
        search, papers = self.search_related_works(query)
        sources = []
        for row in self.deep_read_related_works(papers):
            fields = row.get("full_text_fields", {})
            if fields.get("metrics"):
                sources.append({"paper_id": row["paper_id"], "title": row["title"],
                                "source_url": row.get("deep_read_url") or row.get("source_url"),
                                "fields": {"metrics": fields["metrics"]}})
        write_json_atomic(path, {"query": query, "search": search, "sources": sources})
        return sources

    def _fallback_metric_definition_sources(self, hypothesis_id: str, proposal: dict, candidates: list[dict]) -> list[dict]:
        """优先用可读取的论文原文，缺少定义时保存网页兜底证据。"""
        papers = []
        names = [proposal["display_name"], proposal["metric_id"], *proposal.get("aliases", [])]
        terms = [set(re.findall(r"[^\W_]+", name.casefold())) for name in names]
        for row in candidates:
            for field in row.get("fields", {}).get("metrics", []):
                if (field.get("evidence_level") == "FULLTEXT_QUOTED" and field.get("locator")
                        and isinstance(field.get("quote"), str) and len(field["quote"].strip()) >= 12
                        and str(row.get("source_url") or "").startswith("https://")):
                    words = set(re.findall(r"[^\W_]+", f"{field.get('value', '')} {field['quote']}".casefold()))
                    if not any(term and term <= words for term in terms):
                        continue
                    papers.append({"paper_id": row["paper_id"], "source_url": row["source_url"],
                                   "quote": field["quote"], "locator": field["locator"],
                                   "retrieval_method": "ACADEMIC_FULLTEXT_SEARCH"})
        if papers:
            return papers[:6]
        if self.task.get("constraints", {}).get("offline"):
            return []
        key = metric_storage_key(proposal["metric_id"])
        path = (hypothesis_directory(self.root, hypothesis_id) / "protocols"
                / f"metric-web-sources-{key}-{proposal['version']}.json")
        if path.is_file():
            record = read_json(path)
            if record.get("proposal_sha256") == digest(proposal) and record["sources"]:
                return record["sources"]
        remaining = remaining_seconds(self.state, self.task)
        if remaining < 2:
            return []
        sources = search_metric_definition(
            proposal["display_name"], time.monotonic() + min(18, remaining / 3),
            allow_paid=self.task.get("constraints", {}).get("no_paid_apis") is False,
        )
        write_json_atomic(path, {"proposal_sha256": digest(proposal), "retrieved_at": now_iso(), "sources": sources})
        return sources

    def review_metric_definition(self, hypothesis: dict, proposal: dict, evidence: list[dict],
                                 entry: dict) -> dict:
        """在评价协议冻结前独立审核科学定义和 Pilot 的数据采集要求。"""
        needs = validate_metric_discovery(hypothesis)
        need = needs[proposal["related_metric_need_id"]]
        sources, candidates, problems = [], [], []
        try:
            sources = verified_definition_sources(proposal, evidence)
        except ContractError as exc:
            candidates = self._metric_source_candidates(hypothesis["hypothesis_id"], proposal)
            evidence = [*evidence, *candidates]
            try:
                sources = verified_definition_sources(proposal, evidence)
            except ContractError:
                sources = self._fallback_metric_definition_sources(hypothesis["hypothesis_id"], proposal, candidates)
            if not sources:
                problems.append(issue("definition.sources", str(exc), "选择支持公式或算法定义的可核对原文"))
        definition = definition_snapshot(proposal, sources)
        if entry["task_type"] not in definition["task_types"]:
            problems.append(issue("definition.task_types", "定义不适用于当前任务类型", "提交适用于当前任务的定义"))
        draft = {
            "hypothesis_id": hypothesis["hypothesis_id"], "definition": definition,
            "definition_sha256": digest(definition), "metric_need": need,
            "source_evidence_refs": sorted({row["paper_id"] for row in sources if row.get("paper_id")}),
            "claims": [claim for claim in hypothesis.get("scientific_claims", [])
                       if claim["claim_id"] in need["related_claim_ids"]],
        }
        context = {"task_type": entry["task_type"], "dataset_ref": entry["dataset_ref"],
                   "dataset": hypothesis.get("generated_plan", {}).get("dataset", {})}
        rows = [row for row in evidence if row.get("paper_id") in draft["source_evidence_refs"]]
        if problems and problems[0]["field"] == "definition.sources":
            context["retrieved_definition_evidence"] = candidates
        kind = f"{METRIC_DEFINITION_REVIEW.lower()}-{metric_storage_key(definition['metric_id'])}"
        record = self._versioned(kind, hypothesis["hypothesis_id"], draft, rows, problems, context,
                                 review_kind=METRIC_DEFINITION_REVIEW)
        if record["verdict"] == "APPROVED":
            publish_metric_definition(record)
        return record

    def review_metric_implementation(self, hypothesis_id: str, definition: dict, implementation: dict,
                                     adapter: dict, manifest: dict, validation: dict) -> dict:
        """仅在独立 Validator 批准后，审查绑定、实现和可登记性。"""
        approved = get_metric_definition(definition["metric_id"], definition["version"])
        if approved is None or approved["snapshot"] != definition:
            raise ContractError("指标实现须绑定 Registry 中已审核的 Definition")
        verify_implementation(definition, implementation)
        assert_validation_approval(validation, definition, implementation, adapter, manifest)
        draft = {"hypothesis_id": hypothesis_id, "definition": definition, "implementation": implementation,
                 "adapter": adapter, "manifest": manifest, "validation": validation,
                 "definition_review_sha256": approved["definition_review_sha256"]}
        kind = f"{METRIC_IMPLEMENTATION_REVIEW.lower()}-{metric_storage_key(definition['metric_id'])}"
        return self._versioned(kind, hypothesis_id, draft, [], [], {"scope": "IMPLEMENTATION_REGISTRATION"},
                               review_kind=METRIC_IMPLEMENTATION_REVIEW)

    def _historical_formula(self, hypothesis_id: str, name: str, config: dict) -> bool:
        """识别已获批准且完整冻结的历史评价方案，支持原流程恢复。"""
        directory = hypothesis_directory(self.root, hypothesis_id) / "protocols"
        for path in directory.glob("evaluation-v*.json"):
            record = read_json(path)
            draft = record.get("draft") or {}
            frozen = draft.get("generated_plan") or {}
            if (record.get("kind") == "evaluation" and record.get("verdict") == "APPROVED"
                    and record.get("agent_reviewed") is True and digest(draft) == record.get("draft_sha256")
                    and frozen.get("task_type") == config["task_type"]
                    and frozen.get("metrics", {}).get(name) == config["metrics"][name]
                    and record.get("context", {}).get("runtime_evaluator", {}).get("formula_sources", {}).get(name)):
                return True
        return False

    def evaluation(self, hypothesis: dict, entry: dict, evidence: list[dict], registered: dict,
                   *, previous_reply: str | dict | None = None, audit_statistics: dict | None = None,
                   human_review: dict | None = None) -> dict:
        """审查候选分支的评价能力与数据来源，给出明确的退修理由。"""
        draft = {
            "hypothesis_id": hypothesis["hypothesis_id"], "dataset_ref": entry["dataset_ref"],
            "task_type": entry["task_type"], "split_ref": entry["split_ref"], "evaluator_ref": entry["evaluator_ref"],
            "metrics": entry["metrics"], "directions": entry["metric_directions"],
        }
        problems = []
        sources = {}
        definition_reviews = []
        for proposal in hypothesis.get("metric_definition_proposals", []):
            review = self.review_metric_definition(hypothesis, proposal, evidence, entry)
            draft_ref = review["draft"]
            definition_reviews.append({
                "metric_id": proposal["metric_id"], "version": proposal["version"],
                "definition_sha256": draft_ref["definition_sha256"],
                "definition_status": review["verdict"], "path": review["path"], "review_sha256": digest(review),
                "source_candidates": review["context"].get("retrieved_definition_evidence", []),
            })
        if definition_reviews:
            draft["metric_definition_reviews"] = definition_reviews
        if entry["executor_id"] == GENERATED:
            config = hypothesis["generated_plan"]
            draft["generated_plan"] = config
            try:
                declared = self.task.get("dataset_input")
                validate_dataset_source(config["dataset"], declared and declared["format"])
                validate_local_sources(config, self.task.get("background", ""))
                self._check_resources(config, declared)
            except (KeyError, OSError, TypeError, ValueError) as exc:
                problems.append(issue("generated_plan.dataset", str(exc), "改用可访问且已授权的数据来源"))
            try:
                validate_metrics({k: v for k, v in config["metrics"].items() if v["recipe"] != "lifecycle"},
                                 config["task_type"], has_targets="target" in config["dataset"],
                                 distance=config.get("clustering", {}).get("distance", "euclidean"))
                for name, definition in config["metrics"].items():
                    if definition["recipe"] == "lifecycle":
                        version = definition["definition_version"]
                        approved = get_metric_definition(name, version)
                        current = next((row for row in definition_reviews
                                        if (row["metric_id"], row["version"]) == (name, version)), None)
                        if not approved or current and current["definition_status"] != "APPROVED":
                            status = "DEFINITION_UNAVAILABLE" if not current or current["definition_status"] == "NEEDS_EVIDENCE" else "DEFINITION_REVIEW_FAILED"
                            problems.append(issue(
                                "metric_definition_proposals", f"{status} · {name} {version}",
                                "补充可靠全文来源或根据单独的定义审核记录修订",
                            ))
                        elif (approved["snapshot"]["construct"] != definition["construct"]
                              or approved["snapshot"]["direction"] != definition["direction"]
                              or config["task_type"] not in approved["snapshot"]["task_types"]):
                            problems.append(issue(f"generated_plan.metrics.{name}", "引用版本的构念、方向或任务类型不符",
                                                  "引用与科学定义一致的版本"))
                        continue
                    if (definition["recipe"] not in DIRECTIONS
                            and (definition["recipe"].endswith("_formula") or is_registered(name))):
                        if len({check["expected"] for check in definition.get("checks", [])}) < 2:
                            raise ValueError(f"指标 {name} 至少需要两组预期结果不同的校验样例")
                        if not is_registered(name) and not self._historical_formula(hypothesis["hypothesis_id"], name, config):
                            raise ValueError(f"新公式指标 {name} 需要科学定义审核及独立实现审核")
                        sources[name] = verified_metric_source(name, definition, config["task_type"], evidence)
            except (ArithmeticError, SyntaxError, KeyError, TypeError, ValueError) as exc:
                problems.append({**issue("generated_plan.metrics", str(exc),
                                         "使用适合任务类型且可独立计算的支持指标，禁止用近似公式冒充指标"),
                                 "category": "platform_capability"})
        else:
            evaluator = registered.get(entry["evaluator_ref"])
            if not evaluator or not set(entry["metrics"]) <= set(evaluator.get("supported_metrics", [])):
                problems.append({**issue("evaluator_ref", "Supervisor 注册表未批准评价器或指标",
                                         "选择受支持且适合假设的评价器"), "category": "platform_capability"})
        if problem := endpoint_problem(hypothesis, entry["metric_directions"]):
            problems.append(issue("primary_endpoint", problem, "选择能直接测量主要主张的可计算指标"))
        context = {"review_scope": "本轮审核指标、数据划分及评价器能否公平衡量假设。训练数据如何注入噪声、缺失概率及增强参数在下一轮实验步骤中冻结并独立审查。仅当问题影响评分本身时才在本轮要求退修。",
                   "primary_claim": hypothesis.get("primary_claim"), "primary_endpoint": hypothesis.get("primary_endpoint"),
                   "claim": hypothesis["claim"], "predictions": hypothesis["predictions"],
                   "falsification_criteria": hypothesis["falsification_criteria"],
                   "backend": "同一数据划分上的多组配对实验，各组共享种子和评价器",
                   "registered_evaluator": registered.get(entry["evaluator_ref"])}
        if entry["executor_id"] == GENERATED:
            context["split_contract"] = (
                "各组按同一组种子配对；分类按类分层。预实验仅用开发集，确认集独立保留。"
                "确认重用同一确认集，每个训练种子独立训练。具体注入步骤由实验协议审查。"
            )
        if audit_statistics:
            context["observed_data"] = {key: audit_statistics[key] for key in (
                "rows_checked", "sample_truncated", "target_distinct", "class_counts_by_encoded_id",
                "class_counts_range", "column_count",
            ) if key in audit_statistics}
            counts = audit_statistics.get("class_counts_by_encoded_id") or []
            subject = re.split(r"第一阶段|请开展", self.task["question"], maxsplit=1)[0].lower()
            if (entry["executor_id"] == GENERATED and len(counts) >= 2
                    and not audit_statistics.get("sample_truncated")
                    and re.search(r"少数类|minority.class", subject)):
                for name, metric in config["metrics"].items():
                    label = metric.get("positive_label")
                    if (metric["recipe"] in {"class_precision", "class_recall"} and len(counts) == 2
                            and audit_statistics.get("sample_truncated") is False
                            and counts[0] != counts[1] and type(label) is int and label == counts.index(min(counts))
                            and not any(row["type"] == "class_downsampling" for row in config.get("data_interventions", []))
                            and config["dataset"].get("max_rows", sum(counts)) >= sum(counts)):
                        context.setdefault("verified_minority_fields", {})[
                            f"generated_plan.metrics.{name}.positive_label"] = label
                    if metric["recipe"] in {"class_precision", "class_recall"} and (
                        type(label) is not int or not 0 <= label < len(counts) or counts[label] == max(counts)
                    ) and not any(row["type"] == "class_downsampling" for row in config.get("data_interventions", [])):
                        problems.append(issue(f"generated_plan.metrics.{name}.positive_label",
                                              "指定标签不是数据审计识别出的少数类", "根据各编码标签实际频数选择少数类"))
        if previous_reply:
            context["planner_reply"] = previous_reply
        if human_review:
            context["human_review"] = human_review
            self._check_human_updates(hypothesis, draft, context, problems)
        if entry["evaluator_ref"] == "generated.metrics.v1":
            evaluator_source = Path(__file__).with_name("generated_evaluator.py")
            context["runtime_evaluator"] = {
                "evaluator_ref": "generated.metrics.v1",
                "registration_scope": "per_experiment_run",
                "registration_artifact": "evaluator_registration.json",
                "implementation": "scientist_core.research.generated_evaluator.create_evaluator",
                "implementation_sha256": sha256_file(evaluator_source),
                "validated_metrics": [] if problems else [
                    name for name in entry["metrics"] if config["metrics"][name]["recipe"] != "lifecycle"
                ],
                "metric_definitions": {key: hypothesis["generated_plan"]["metrics"][key]
                                       for key in entry["metrics"]},
                "formula_sources": sources if not problems else {},
                "validation": "内置配方用可信预期样例，论文公式用固定独立输入及来源示例复核",
                "formula_fixture_inputs": {
                    name: metric_fixtures(definition["recipe"], config["task_type"], definition.get("positive_label"))
                    for name, definition in config["metrics"].items()
                    if definition["recipe"].endswith("_formula")
                } if not problems else {},
            }
        if entry["executor_id"] == GENERATED and any(
                definition["recipe"] == "ece" for definition in config["metrics"].values()):
            context["ece_definition"] = (
                "在留出集上按最高预测概率作等宽分箱，分箱数用 bins（默认 10）。"
                "以每箱样本数占比加权该箱准确率与平均置信度的绝对差，空箱贡献为零。"
                "训练时的概率校准方法与留出集的评分公式分别冻结。两种校准方法应使用同一评分公式比较。"
            )
        if entry["executor_id"] == GENERATED and "audit_labeled_fraction" in config:
            context["training_audit"] = {
                "labeled_fraction": config["audit_labeled_fraction"],
                "pool": "每个训练折内按类别保留此比例的标签，其余训练行构成隐藏真值池，与留出测试集分开",
                "arms": [entry["baseline_ref"], *entry["method_refs"]],
                "verification": "按同一训练池的样本 ID 对照监督端真值；覆盖率分母为整个隐藏池，准确率分母为本臂接受数",
                "empty_selection": "接受数为零时覆盖率为零，分臂审计的准确率为空。可能未选样本的臂不能用伪标签准确率作配对终点",
            }
        user_spec_path = self.root / "plan" / "user_experiment_spec.json"
        user_spec = read_json(user_spec_path) if user_spec_path.is_file() else None
        if user_spec:
            context["user_experiment_spec"] = user_spec
        record = self._versioned("evaluation", hypothesis["hypothesis_id"], draft, evidence, problems, context,
                                 hypothesis=hypothesis)
        if user_spec and not human_review and entry["executor_id"] != GENERATED and not problems and record["verdict"] in {"NEEDS_REVISION", "HUMAN_REVIEW_REQUIRED"}:
            record["suggestions"] = record.get("issues", [])
            record["issues"] = []
            record["verdict"] = "APPROVED"
            record["reason"] = "代码规则已确认用户指定指标存在可信计算器。额外统计要求记录为非阻断建议。"
            write_json_atomic(self.root / record["path"], record)
        return record

    def bind(self, charter: dict, evaluation: dict, record: dict, *, include_claim: bool = True) -> dict:
        """为 Manager 提供可锁定的批准凭证，所有上游对象各自引用。"""
        if any(item["verdict"] != "APPROVED" for item in (charter, evaluation, record)):
            raise ContractError("协议生效需要三级审核均通过")
        if record.get("execution_status") == "BLOCKED" or record.get("integrity_status") == "BLOCKED":
            raise ContractError("执行清单仍有未解决的执行或完整性问题，不能生成批准凭证")
        binding = {"status": "ACTIVE", "version": record["version"], "path": record["path"],
                   "record_sha256": digest(record), "draft_sha256": record["draft_sha256"],
                   "charter_sha256": digest(charter), "evaluation_sha256": digest(evaluation),
                   "evaluation_path": evaluation["path"]}
        ref = record["draft"].get("scientific_protocol_ref")
        if ref or self.state.get("scientific_protocol_version"):
            if not ref:
                raise ContractError("执行清单缺少科学协议引用")
            load_review(self.root, record["draft"]["hypothesis_id"], ref, self.state["run_id"])
            if record.get("context", {}).get("scientific_protocol_ref") != ref:
                raise ContractError("执行清单未通过对应科学协议的映射审核")
        contract = load_research_plan_contract(self.root)
        hypothesis_id = (record.get("draft") or {}).get("hypothesis_id")
        registry = load_registry(self.root)
        if contract == CLAIM_MODE_REQUIRED:
            if not hypothesis_id:
                raise ContractError("REQUIRED 实验协议缺少 hypothesis_id，不能绑定 Claim")
            if not include_claim:
                raise ContractError("REQUIRED 实验协议必须包含 Claim Binding")
            if registry is None:
                raise ContractError("REQUIRED 研究缺少冻结 Claim Registry，不能生成 ACTIVE 协议")
            entry = registry_entry(registry, hypothesis_id)
            if entry is None:
                raise ContractError(f"REQUIRED 研究缺少 {hypothesis_id} 的 Claim Registry 条目")
            if any(claim.get("legacy_unstructured") for claim in entry.get("claims", [])):
                raise ContractError(f"REQUIRED 研究不能绑定 {hypothesis_id} 的 LEGACY Claim")
            registration = hypothesis_registration(self.root, registry, hypothesis_id)
            binding.update(
                claim_registry_version=registration["version"],
                claim_registry_sha256=registration["registry_sha256"],
                claim_contract_sha256=registration["claim_contract_sha256"],
            )
        elif contract == CLAIM_MODE_LEGACY:
            entry = registry_entry(registry, hypothesis_id) if registry and hypothesis_id else None
            if include_claim and entry is not None:
                registration = hypothesis_registration(self.root, registry, hypothesis_id)
                binding.update(
                    claim_registry_version=registration["version"],
                    claim_registry_sha256=registration["registry_sha256"],
                    claim_contract_sha256=registration["claim_contract_sha256"],
                )
        elif contract != CLAIM_MODE_NOT_APPLICABLE:
            raise ContractError(f"未知的 Claim Contract 模式: {contract!r}")
        return binding

    def review_analysis(self, task_spec: dict, dataset_sha256: str) -> dict:
        """审理一个数据审计或探索分析任务，并为 Supervisor 锁定批准边界。"""
        task = dict(task_spec)
        validate_artifact("analysis_task", task)
        if not re.fullmatch(r"[0-9a-f]{64}", dataset_sha256):
            raise ContractError("分析数据集必须绑定有效 SHA-256")
        draft = {"task": task, "dataset_sha256": dataset_sha256}
        identity = digest({"draft": draft, **({"audit_guidance": 3} if task["analysis_type"] == "dataset_audit" else {}),
                           "rules": RULESET, "prompt": REVIEW_PROMPT_VERSION,
                           "model": self.model, "charter_sha256": digest(self.charter())})
        path = self.root / "research" / "analysis_protocols" / f"{task['task_id']}.json"
        if path.is_file():
            previous = read_json(path)
            if previous.get("input_sha256") == identity and previous.get("draft") == draft:
                if previous.get("verdict") != "APPROVED":
                    raise ContractError(f"分析任务协议待处理 · {previous['reason']}")
                return previous
        parameters = task["parameters"]
        problems = []
        if task["analysis_type"] == "error_diagnostic":
            problems.append(issue("analysis_type", "错误诊断必须由确定性的统计服务执行",
                                  "使用 ErrorAnalysisService，不通过生成式代码执行统计结论"))
        if parameters.get("max_actions", 1) > 64 or parameters.get("timeout_seconds", 60) > 1800:
            problems.append(issue("parameters", "分析任务超过 Supervisor 支持的动作数或单次时限",
                                  "将 max_actions 限制在 64 内并将 timeout_seconds 限制在 1800 秒内"))
        if parameters.get("max_wall_seconds", 7200) > 7200:
            problems.append(issue("parameters.max_wall_seconds", "分析任务超过 Supervisor 支持的总时限",
                                  "将 max_wall_seconds 限制在 7200 秒内"))
        charter = self.charter()
        context = {
            "purpose": "数据集质量审计或探索性数据分析，不产生正式实验假设验证结论",
            "dataset_sha256": dataset_sha256,
            "execution_boundary": "仅使用 task 声明的数据副本、Supervisor 分配的分析目录和已登记 Skill",
            "cannot": ["执行训练实验", "改变研究 Charter", "修改实验协议", "写入核准产物目录"],
        }
        if task["analysis_type"] == "dataset_audit":
            context.update(
                actions=["Worker 调用已登记的数据质量统计 Skill", "Worker 提交该 Skill 的 JSON，供 Supervisor 核验"],
                downstream_use=(
                    "统计行数与类别分布供 Planner 判断能否分层划分，字段缺失、重复及泄漏提示用于决定是否适用，"
                    "批准后的统计进入预实验设计。实验若研究标签噪声，可在训练折按协议翻转部分原始标签，"
                    "留出集保留原始标签；本次审计仅描述原数据。"
                ),
                audit_definitions={
                    "missing": "每列抽样行数减去该列非空计数，target_missing 单独统计目标缺失数。",
                    "type": "记录读入后的实际标量类型集合，不推断医学含义。",
                    "label": "目标非空的不同类别数、类别计数范围和缺失数。",
                    "duplicates": "对完整规范化行计算 SHA-256 后统计重复行。",
                    "leakage": "标记与目标值逐行相同的输入特征，作为潜在目标泄漏提示。",
                },
                report_validation=(
                    "登记的 audit_dataset_quality Skill 输出 JSON；DA Worker 返回结果，"
                    "Supervisor ArtifactGate 核验任务、数据哈希、输出文件和回执；"
                    "Planner 再根据冻结统计作适用性判断。"
                ),
                schema_policy=(
                    "CSV 字段名在数据冻结后由 Skill 读取。仅核对 task.dataset_contract 指定的目标列，"
                    "以及 Charter 明确点名的字段风险；不要求生成审计前预先知道完整 CSV 表头。"
                ),
            )
            contract = parameters.get("dataset_contract")
            if (isinstance(contract, dict) and parameters.get("max_actions") == 2
                    and contract.get("format") in {"csv", "json", "jsonl"}
                    and contract.get("task_type") in {"classification", "regression", "structured", "clustering"}):
                context["registered_quality_audit"] = {
                    "skill": "audit_dataset_quality", "dataset_contract": contract,
                    "reproducibility": "固定 Skill、冻结输入和 Supervisor 回执负责核验统计过程",
                }
        review = self._review("analysis", draft, charter["draft"], [], problems, context)
        review.update(input_sha256=identity, charter_sha256=digest(charter),
                      path=path.relative_to(self.root).as_posix())
        write_json_atomic(path, review)
        if review["verdict"] != "APPROVED":
            raise ContractError(f"分析任务协议待处理 · {review['reason']}")
        return review

    def assert_active(self, spec: dict) -> None:
        """运行前重新核对批准记录及其上游审核摘要。"""
        verify_binding(spec)
        binding = spec["protocol_binding"]
        folder = hypothesis_directory(self.root, spec["hypothesis_id"]) / "protocols"
        for key, prefix in (("path", "experiment"), ("evaluation_path", "evaluation")):
            relative = self.root / binding[key]
            if relative.parent != folder or not re.fullmatch(rf"{prefix}-v\d{{3,}}\.json", relative.name):
                raise ContractError("协议审核记录路径越界")
        record = read_json(self.root / binding["path"])
        evaluation = read_json(self.root / binding["evaluation_path"])
        contract = load_research_plan_contract(self.root)
        if contract == CLAIM_MODE_REQUIRED:
            include_claim = True
        elif contract == CLAIM_MODE_LEGACY:
            # 仅显式 LEGACY 历史协议允许缺少 Claim 字段。
            include_claim = "claim_registry_version" in binding
        else:
            include_claim = False
        expected = self.bind(
            self.charter(), evaluation, record,
            include_claim=include_claim,
        )
        if expected != binding:
            raise ContractError("已批准的研究协议记录已更改")

    def experiment(self, spec: dict, hypothesis: dict, evaluation: dict, evidence: list[dict],
                   problems: list[dict], previous: dict | None, observed: list[dict], *,
                   intervention_check: list[dict] | None = None, planner_reply: list[dict] | None = None,
                   human_review: dict | None = None) -> dict:
        """审查假设、运行条件和上一协议差异，在结果可见后拦截关键口径变更。"""
        user_spec_path = self.root / "plan" / "user_experiment_spec.json"
        user_spec = read_json(user_spec_path) if user_spec_path.is_file() else None
        if user_spec is not None:
            spec_digest = user_spec.pop("spec_sha256", None)
            expected_digest = hashlib.sha256(json.dumps(
                user_spec, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
            ).encode("utf-8")).hexdigest()
            user_spec["spec_sha256"] = spec_digest
            if spec_digest != expected_digest or user_spec.get("research_question") != self.task.get("question"):
                raise ContractError("用户直接实验规格已更改或哈希不匹配")
            self._validate_user_experiment_config(spec, user_spec, problems)
        registry = load_registry(self.root)
        compilation = compile_protocol(
            spec, hypothesis, spec.get("metric_directions", {}),
            claim_entry=registry_entry(registry, hypothesis["hypothesis_id"]),
        )
        blockers = [{**item, "action": "按执行器编译诊断修订清单"}
                    for item in protocol_issues(compilation) if item["category"] != "scientific_finding"]
        problems = [*problems, *blockers]
        old = previous["spec"] if previous else {}
        amendment_request = None
        if previous:
            raw_request = previous.get("amendment_request") or (previous.get("assessment") or {}).get(
                "protocol_change_request"
            )
            if raw_request:
                amendment_request = normalize_change_request(
                    raw_request, raw_request.get("requested_by", "planner"),
                    old.get("protocol_binding", {}).get("version", 0),
                )
        changes = {key: {"before": old.get(key), "after": spec.get(key)}
                   for key in sorted(old.keys() | spec.keys())
                   if key not in {"experiment_id", "experiment_kind", "protocol_binding", "generated_plan"}
                   and old.get(key) != spec.get(key)} if old else {}
        if old and old.get("generated_plan") != spec.get("generated_plan"):
            before, after = old.get("generated_plan") or {}, spec.get("generated_plan") or {}
            changes["generated_plan"] = {key: {"before": before.get(key), "after": after.get(key)}
                                         for key in sorted(before.keys() | after.keys())
                                         if before.get(key) != after.get(key)}
        if amendment_request:
            before = field_value(old, amendment_request["field_path"])
            after = field_value(spec, amendment_request["field_path"])
            if before == after or (amendment_request["value_is_exact"]
                                   and after != amendment_request["proposed_value"]):
                problems = [*problems, issue(
                    amendment_request["field_path"], "新草案没有精确落实请求的字段修改",
                    "按请求中的建议值修订，或提交说明差异的新请求",
                )]
        last_observed = observed[-1]["spec"] if observed else {}
        guarded = {"scientific_protocol_ref", "primary_metric", "secondary_metrics", "metric_directions", "evaluator_ref", "dataset_ref", "control_ref", "groups", "comparisons",
                   "split_ref", "min_effect", "promotion_conditions", "stop_conditions", "generated_plan",
                   "experimental_procedure", "statistical_plan", "pilot_sample_fraction", "pilot_feasibility"}
        plan = spec.get("confirmation_plan")
        if (plan and spec.get("experiment_kind") == "CONFIRMATION" and human_review
                and plan == human_review["submission"].get("confirmation_plan")
                and not any(n["spec"]["experiment_kind"] == "CONFIRMATION" for n in observed)):
            guarded.remove("promotion_conditions")
        if (spec.get("statistical_plan") and previous
                and spec.get("experiment_kind") == "CONFIRMATION" and not last_observed.get("statistical_plan")
                and not any(n["spec"]["experiment_kind"] == "CONFIRMATION" for n in observed)):
            guarded.remove("statistical_plan")
        if observed and any(last_observed.get(key) != spec.get(key) for key in guarded):
            problems = [*problems, issue("amendment", "结果可见后申请改变评价口径、数据或判定标准",
                                        "由人工审核变更并用新任务独立验证")]
        context = {
            "protocol_compilation": compilation,
            "claim": hypothesis["claim"], "predictions": hypothesis["predictions"],
            "falsification_criteria": hypothesis["falsification_criteria"],
            "approved_evaluation_sha256": digest(evaluation),
            "approved_evaluation": evaluation.get("draft"),
            "approved_evaluator": {key: evaluation.get("context", {}).get(key) for key in
                                   ("registered_evaluator", "runtime_evaluator")
                                   if evaluation.get("context", {}).get(key)},
            "approved_evaluation_evidence_refs": evaluation.get("evidence_refs", []),
            "backend": "执行 groups 登记的全部实验组及 comparisons 登记的组间比较，各组配对，确认沿用预实验源码及独立留出数据",
            "split_contract": (
                "固定的确认集从训练和预实验评估中隔离。每个 seed 从开发集划出训练折及预实验留出折；"
                "同一 seed 各实验组共享训练样本、评估样本及顺序。分类按类别分层；"
                "不同确认种子复用同一确认集并改变训练折，不能当成相互独立的测试集。"
            ),
            "amendment": {"base_run": previous.get("run_id"), "base_version":
                          old.get("protocol_binding", {}).get("version"), "result_observed": bool(observed),
                          "affected_run_ids": [node["run_id"] for node in observed],
                          "changes": changes,
                          "requested_by": amendment_request["requested_by"] if amendment_request else "planner",
                          "request": amendment_request,
                          "planner_recommendation": (previous.get("assessment") or {}).get("reasoning_summary")}
                          if previous else None,
            "user_experiment_spec": user_spec,
            "controller_data_interventions": spec.get("generated_plan", {}).get("data_interventions", []),
            "observed_data": evaluation.get("context", {}).get("observed_data"),
            "controller_metrics": {
                name: definition["recipe"] for name, definition in
                spec.get("generated_plan", {}).get("metrics", {}).items()
            },
        }
        reference = hypothesis.get("scientific_protocol_ref")
        if reference or self.state.get("scientific_protocol_version"):
            if not reference or reference != spec.get("scientific_protocol_ref"):
                raise ContractError("执行草案与研究计划的科学协议绑定不一致")
            science = load_review(self.root, hypothesis["hypothesis_id"], reference, self.state["run_id"])
            context.update(scientific_protocol=science["draft"], scientific_protocol_ref=reference,
                           execution_assessment=science["execution_assessment"])
            for field in manifest_mismatch(spec, hypothesis, science["execution_assessment"], science["draft"]):
                problems.append({**issue(field, "执行清单与已审科学设计的逐项映射不一致",
                                         "恢复完整映射或报告执行器缺少的能力"), "category": "execution_finding"})
        measurement_contracts = _measurement_context_notes(spec)
        if measurement_contracts:
            context["active_measurement_contracts"] = measurement_contracts
        if planner_reply:
            context["planner_reply"] = planner_reply
        if human_review:
            context["human_review"] = human_review
            if path := human_review.get("experiment_review_path"):
                evaluation_record = read_json(self.root / path)
                context["experiment_human_review"] = evaluation_record["context"]["human_review"]
            self._check_human_updates(hypothesis, spec, context, problems)
            if spec.get("executor_id") != GENERATED and any(
                row["target"] == "experiment" and pointer_parts(row["path"])[0] in {
                    "experimental_procedure", "control_ref", "groups", "comparisons"
                } for source in (human_review, context.get("experiment_human_review") or {"changed_paths": []})
                for row in source["changed_paths"]
            ):
                problems.append({**issue("experimental_procedure",
                    "当前登记的 Worker 只执行已固定的方法，不读取人工更改的实验步骤或参数",
                    "使用可执行结构化步骤的通用实验能力，或选择已登记的方法"),
                    "category": "platform_capability"})
        if plan:
            context["confirmation_analysis"] = (
                "Supervisor 数据按唯一训练划分配对；测试集复用。分析报告用核验预测计算少数类 F1 标准差和"
                "Recall 的单侧 Wilcoxon，p 值为条件性描述，不代表独立外部验证。此确认计划于 Pilot 可见后、"
                "确认结果可见前由研究者明确登记，原 Pilot 协议保留。"
            )
        if spec.get("statistical_plan"):
            context["statistical_plan_review"] = (
                "确认统计单位对应真实配对实验单位，检验方向、显著性水平、区间、效应量和多重比较策略"
                "在结果可见前确定。若多个确认性终点未控制多重比较，或计划把共享留出集上的重复训练种子"
                "误作独立外部样本，应要求修订或明确降低推断强度。"
            )
        if context["controller_data_interventions"]:
            context["controller_intervention_contract"] = {
                "mode": spec["generated_plan"].get("data_intervention_mode", "sequence"),
                "implementation_sha256": sha256_file(Path(__file__).with_name("data_intervention.py")),
                "missingness": {
                    "MCAR": "独立 Bernoulli 遮盖，概率为给定比例。",
                    "MAR": "用始终可见的驱动列；按训练折中位数上下调整遮盖概率。",
                    "MNAR": "用被遮盖列自身的原始值；按训练折中位数上下调整遮盖概率。",
                    "probability_delta": "min(rate, 1-rate) / 2",
                    "diagnostics": "每折记录掩码、实际比例、中位数阈值及阈值两侧的样本与遮盖计数。",
                },
                "pairing": "同一条件和种子共享掩码，各组输入哈希一致。separate 模式分别执行并汇总各条件。",
            }
            if intervention_check is not None:
                context["controller_intervention_contract"]["verified_preflight"] = intervention_check
        if spec.get("executor_id") == GENERATED and not problems:
            paired_cells = len(experiment_arms(spec)) * sum(1 for _ in experiment_pairs(spec))
            calls_per_cell = spec["resource_budget"]["max_evaluator_calls"]
            context["controller_evaluator_budget"] = {
                "calls_per_cell": calls_per_cell,
                "cells": paired_cells,
                "total_scoring_calls": calls_per_cell * paired_cells,
            }
        known = {row["paper_id"] for row in evidence}
        evidence = [*evidence, *(row for row in evaluation.get("evidence", [])
                                 if row["paper_id"] not in known)]
        record = self._versioned("experiment", hypothesis["hypothesis_id"], spec, evidence, problems, context,
                                 hypothesis=hypothesis)
        if not reference and user_spec is not None and not human_review and spec.get("executor_id") != GENERATED and not problems and compilation["status"] == "PASSED" and record["verdict"] in {"NEEDS_REVISION", "HUMAN_REVIEW_REQUIRED"}:
            record["suggestions"] = record.get("issues", [])
            record["issues"] = []
            record["verdict"] = "APPROVED"
            record["reason"] = "代码规则已确认用户锁定规格与执行配置一致。补充审查意见作为非阻断建议记录。"
            write_json_atomic(self.root / record["path"], record)
        return record

    @staticmethod
    def _validate_user_experiment_config(spec: dict, user_spec: dict, problems: list[dict]) -> None:
        """直接比较用户锁定的方法配置，单因素任务仅允许候选增加指定预处理。"""
        expected = {
            "executor_id": user_spec["executor_id"],
            "dataset_ref": user_spec["dataset"],
            "split_ref": user_spec["resolved_fields"]["split_ref"],
            "baseline_ref": user_spec["baseline"]["method_ref"],
            "method_ref": user_spec["candidate"]["method_ref"],
            "primary_metric": user_spec["primary_metric"],
            "secondary_metrics": user_spec["secondary_metrics"],
        }
        for field, value in expected.items():
            if spec.get(field) != value:
                problems.append(issue(field, "执行草案偏离用户锁定的直接实验规格",
                                      "恢复 user_experiment_spec.json 中冻结的字段值"))
        if (spec.get("experiment_kind") == "PILOT"
                and spec.get("seeds") != user_spec["resolved_fields"]["pilot_seeds"]):
            problems.append(issue("seeds", "Pilot 随机种子偏离冻结的直接实验规格",
                                  "使用 user_experiment_spec.json 中的 Pilot 配对种子"))
        if (spec.get("experiment_kind") == "CONFIRMATION"
                and spec.get("seeds") != user_spec["resolved_fields"]["confirmation_seeds"]):
            problems.append(issue("seeds", "Confirmation 随机种子偏离冻结的直接实验规格",
                                  "使用 user_experiment_spec.json 中的 Confirmation 配对种子"))
        if spec.get("experiment_kind") not in user_spec.get("experiment_stages", ["PILOT", "CONFIRMATION"]):
            problems.append(issue("experiment_kind", "实验阶段偏离用户锁定的 Pilot/Confirmation 流程",
                                  "按 user_experiment_spec.json 中列出的实验阶段运行"))
        baseline = user_spec["baseline"]["execution"]
        candidate = user_spec["candidate"]["execution"]
        baseline_core = {key: value for key, value in baseline.items() if key != "standardize"}
        candidate_core = {key: value for key, value in candidate.items() if key != "standardize"}
        if (baseline.get("estimator") == "KNeighborsClassifier"
                and candidate.get("estimator") == "KNeighborsClassifier"
                and baseline.get("standardize") != candidate.get("standardize")
                and (baseline_core != candidate_core or baseline.get("standardize", False)
                     or not candidate.get("standardize", False))):
            problems.append(issue("method_config", "Baseline 与 Candidate 不满足只增加 StandardScaler 的单因素约束",
                                  "统一 estimator、超参数、距离和投票权重，仅在 Candidate 启用 StandardScaler"))
        if spec.get("executor_id") and baseline.get("estimator") == "KNeighborsClassifier":
            frozen_params = user_spec.get("resolved_fields", {}).get("estimator_params", baseline.get("params", {}))
            for field, value in frozen_params.items():
                if baseline.get("params", {}).get(field) != value or candidate.get("params", {}).get(field) != value:
                    problems.append(issue(f"method_config.params.{field}",
                                          "Baseline/Candidate KNN 参数偏离冻结配置",
                                          "两组使用规格中登记的同一组 KNN 参数"))
        if spec.get("resource_budget", {}).get("max_evaluator_calls") != 1 + len(user_spec["secondary_metrics"]):
            problems.append(issue("resource_budget.max_evaluator_calls", "评价器调用数必须与冻结指标数量一致",
                                  "将调用数设为主指标和次要指标的总数"))

    def _check_resources(self, config: dict, declared: dict | None) -> None:
        """检查本地资源可获得性与联网约束，公开文件仍由执行器下载核验。"""
        raw = os.environ.get("SCIENTIST_RESOURCE_ROOT")
        base = Path(raw).expanduser().resolve() if raw else None
        for resource in (config["dataset"], *config.get("assets", [])):
            sources = [resource["source"], *resource.get("fallback_sources", [])]
            checks = []
            for source in sources:
                if source.startswith("local:"):
                    path = (base / source.removeprefix("local:")).resolve() if base else None
                    checks.append(bool(path and path.is_relative_to(base) and path.is_file()))
                elif source == "input:dataset":
                    snapshot = self.root / "inputs" / "dataset"
                    size_limit = float(self.task.get("constraints", {}).get("max_dataset_gb", 1)) * 10**9
                    if not declared or not snapshot.is_file():
                        raise ValueError("任务数据快照缺失")
                    if snapshot.stat().st_size > size_limit or sha256_file(snapshot) != declared["sha256"]:
                        raise ValueError("任务数据快照超过预算或哈希不一致")
                    checks.append(True)
                else:
                    checks.append(source.startswith("builtin:") or (
                        source.startswith("https://") and not self.task.get("constraints", {}).get("offline")))
            if not any(checks):
                raise ValueError(f"资源不可用或与联网约束冲突 · {sources[0]}")

    def _versioned(self, kind: str, hypothesis_id: str, draft: dict, evidence: list[dict],
                   problems: list[dict], context: dict, *, review_kind: str | None = None,
                   hypothesis: dict | None = None) -> dict:
        """追加版本并按同一审核输入重用已完成的记录，避免恢复时重复扣费。"""
        directory = hypothesis_directory(self.root, hypothesis_id) / "protocols"
        existing = sorted(directory.glob(f"{kind}-v*.json"))
        charter = self.charter()
        charter_sha = digest(charter)
        identity = digest({"draft": draft, "context": context, "issues": problems, "evidence": evidence,
                           "rules": RULESET, "prompt": REVIEW_PROMPT_VERSION, "model": self.model,
                           "charter_sha256": charter_sha})
        previous = read_json(existing[-1]) if existing else None
        pending = None
        if previous and previous.get("verdict") == "PENDING_REVIEW":
            pending = previous
            if pending["input_sha256"] != identity or digest(pending["draft"]) != pending["draft_sha256"]:
                raise ContractError("待复审版本与恢复检查点不一致")
            existing.pop()
            previous = read_json(existing[-1]) if existing else None
        if previous and previous.get("input_sha256") == identity:
            if digest(previous["draft"]) != previous.get("draft_sha256"):
                raise ContractError("已有审核记录的草案摘要不一致")
            if review_kind in METRIC_REVIEW_KINDS and previous.get("record_sha256") != digest({
                key: value for key, value in previous.items() if key != "record_sha256"
            }):
                raise ContractError("已有指标审核记录的内容摘要不一致")
            return previous
        # 历史只参与复核，不影响相同草案的缓存键。
        prior_rule_ids = set()
        previous_agent_review = None
        if previous:
            prior_rule_ids = {identify_issue(item)["issue_id"] for item in previous.get("rule_issues", [])}
            previous_agent_review = previous
            for path in reversed(existing[:-1]):
                if previous_agent_review.get("agent_reviewed"):
                    break
                previous_agent_review = read_json(path)
            preceding = []
            if previous_agent_review.get("agent_reviewed"):
                preceding = [identify_issue(item) for item in previous_agent_review.get("issues", [])]
                preceding.extend(identify_issue(item) for item in previous_agent_review.get("suggestions", []))
            if preceding:
                context = {**context, "previous_issues": preceding,
                           "previous_review_version": previous_agent_review["version"],
                           "previous_blocking_issue_ids": sorted({
                               identify_issue(item)["issue_id"]
                               for item in previous_agent_review.get("issues", [])
                           })}
                if context.get("planner_reply"):
                    old = previous_agent_review["draft"]
                    context["changed_draft_fields"] = sorted(
                        key for key in old.keys() | draft.keys() if old.get(key) != draft.get(key)
                    )
        version = previous["version"] + 1 if previous else 1
        path = directory / f"{kind}-v{version:03d}.json"
        metadata = {"version": version, "path": path.relative_to(self.root).as_posix(), "input_sha256": identity,
                    "charter_sha256": charter_sha, "parent_sha256": digest(previous) if previous else None}
        if human := context.get("human_review"):
            base_revision = context.get("experiment_human_review", human)
            base = base_revision["submission"]["candidate"]
            if base["kind"] == kind:
                original = read_json(self.root / base["review_path"])
                if digest(original["draft"]) != base_revision["before_draft_sha256"]:
                    raise ContractError("人工修改的上一版草案摘要不一致")
                blockers = [identify_issue({**item, "action": item["question"]}) for item in base["questions"]]
                prior = {item["issue_id"]: item for item in context.get("previous_issues", [])}
                for item in original.get("issues", []):
                    normalized = identify_issue(item)
                    prior[normalized["issue_id"]] = normalized
                # 原版本可能包含只在人工表单中登记的问题。
                for item in blockers:
                    prior.setdefault(item["issue_id"], item)
                context = {**context, "previous_issues": list(prior.values()),
                           "previous_blocking_issue_ids": sorted(
                               {item["issue_id"] for item in blockers} | set(context.get("previous_blocking_issue_ids", []))),
                           "previous_review_version": original["version"],
                           "human_base_review": {key: original.get(key) for key in (
                               "path", "version", "draft_sha256", "verdict", "reason", "issues", "suggestions",
                           )}, "human_draft_diff": {
                               key: {"before": original["draft"].get(key), "after": draft.get(key)}
                               for key in sorted(draft.keys() | original["draft"].keys())
                               if original["draft"].get(key) != draft.get(key)
                           }}
                self._carry_human_resolutions(context, original, hypothesis or {}, draft)
                previous_agent_review = original
            context = {**context, "human_review": {**human, "after_draft_sha256": digest(draft)}}
            if pending is None and not problems:
                write_json_atomic(path, {**metadata, "kind": kind, "draft": draft, "draft_sha256": digest(draft),
                                         "context": context, "verdict": "PENDING_REVIEW", "agent_reviewed": False})
        record = self._review(review_kind or kind, draft, charter["draft"], evidence, problems, context)
        self._apply_human_field_resolutions(record)
        if record["agent_reviewed"] and previous_agent_review and context.get("previous_issues"):
            self._validate_review_continuity(record, previous_agent_review)
        active_rule_ids = {item["issue_id"] for item in record["rule_issues"]}
        # 规则由运行时重算，即使其他规则仍报错也能确认此前的修复。
        record["resolved_rule_issue_ids"] = sorted(prior_rule_ids - active_rule_ids)
        if record["agent_reviewed"] or record["verdict"] == "APPROVED":
            active_ids = {item["issue_id"] for item in record["issues"] + record.get("suggestions", [])}
            record["resolved_issue_ids"] = sorted(set(record.get("resolved_issue_ids", [])) | {
                item["issue_id"] for item in context.get("previous_issues", [])
                if item["issue_id"] not in active_ids
            })
        record.update(metadata)
        if kind == "scientific":
            record["scientific_verdict"] = record["verdict"]
            assessment = record.get("execution_assessment", {})
            ids = assessment.get("claims") if isinstance(assessment.get("claims"), dict) else None
            if ids is None:
                hypothesis = context.get("hypothesis")
                drafts = hypothesis.get("scientific_claims") if isinstance(hypothesis, dict) else None
                if isinstance(drafts, list) and len(drafts) == len(draft["claims"]):
                    ids = {row["id"]: drafts[index].get("claim_id")
                           for index, row in enumerate(draft["claims"])}
            record["claim_registry"] = scientific_claim_registry(draft, record["created_at"], ids)
        if review_kind in METRIC_REVIEW_KINDS or kind == "scientific":
            record["record_sha256"] = digest(record)
        write_json_atomic(path, record)
        return record

    @staticmethod
    def _check_human_updates(hypothesis: dict, draft: dict, context: dict, problems: list[dict]) -> None:
        """核对本阶段真实对象中的字段值，在复审前标识已兑现的问题。"""
        human = context["human_review"]
        stage = "experiment" if "experiment_kind" in draft else "evaluation"
        inherited = context.get("experiment_human_review")
        updated_paths = {
            (group["target"], pointer_parts(update["path"]))
            for group in human["patch"]["patches"] for update in group["updates"]
        }
        implemented, missing = set(), set()
        verified = {}
        for source in (human, inherited):
            if source is None:
                continue
            for group in source["patch"]["patches"]:
                target = group["target"]
                if stage == "evaluation" and target == "experiment":
                    continue
                for update in group["updates"]:
                    value = hypothesis if target == "hypothesis" else draft
                    path = pointer_parts(update["path"])
                    superseded = source is inherited and any(
                        newer_target == target and (path[:len(newer)] == newer or newer[:len(path)] == path)
                        for newer_target, newer in updated_paths
                    )
                    if superseded or matches_update(value, update):
                        if source["kind"] == stage:
                            identifier = update["issue_id"]
                            implemented.add(identifier)
                            if not superseded:
                                verified.setdefault(identifier, []).append(
                                    {"target": target, "path": update["path"], "value": update["value"]})
                    else:
                        if source["kind"] == stage:
                            missing.add(update["issue_id"])
                        problems.append(issue(update["path"], "草案没有落实该人工补丁中的字段值",
                                              f"核对人工问题 {update['issue_id']} 的期望值和实际草案"))
        context["implemented_human_issue_ids"] = sorted(implemented - missing)
        context["verified_human_updates"] = {key: values for key, values in verified.items() if key not in missing}

    @staticmethod
    def _carry_human_resolutions(context: dict, previous: dict, hypothesis: dict, draft: dict) -> None:
        """将仍符合当前草案的人工决策带入下一轮，识别隔轮重复的意见。"""
        verified = context.get("verified_human_updates", {})
        old_context = previous.get("context", {})
        old_updates = old_context.get("verified_human_updates", {})
        resolved = set(previous.get("resolved_issue_ids", []))
        active = {item["issue_id"] for item in previous.get("issues", []) + previous.get("suggestions", [])}
        implemented = set(context.get("implemented_human_issue_ids", []))
        issues = {item["issue_id"]: item for item in context["previous_issues"]}
        for item in old_context.get("previous_issues", []):
            identifier = item["issue_id"]
            updates = old_updates.get(identifier, [])
            if identifier in resolved - active - implemented and updates and all(
                matches_update(hypothesis if row["target"] == "hypothesis" else draft, row) for row in updates
            ):
                issues.setdefault(identifier, item)
                verified[identifier] = updates
                implemented.add(identifier)
        context.update(previous_issues=list(issues.values()), verified_human_updates=verified,
                       implemented_human_issue_ids=sorted(implemented))

    @staticmethod
    def _apply_human_field_resolutions(record: dict) -> None:
        """关闭已落实的旧意见，保留能解释现存问题的后续意见。"""
        resolved = set(record["context"].get("implemented_human_issue_ids", []))
        if not resolved or not record["agent_reviewed"]:
            return
        previous = {item["issue_id"]: item for item in record["context"].get("previous_issues", [])}
        reported = {item["issue_id"] for item in record["issues"] + record.get("suggestions", [])}
        for collection in ("issues", "suggestions"):
            accepted = []
            for item in record.get(collection, []):
                identifier = item["issue_id"]
                follow_up = item.get("follow_up")
                original = (follow_up.get("previous_issue_id") if isinstance(follow_up, dict) else None)
                if not isinstance(original, str) or original not in resolved:
                    original = identifier if identifier in resolved else next((
                        key for key, old in previous.items() if key in resolved
                        and (item["field"], item["reason"], item["action"])
                        == (old["field"], old["reason"], old["action"])
                    ), None)
                if original is None or item["category"] in {"platform_capability", "execution_finding"}:
                    accepted.append(item)
                    continue
                if (not isinstance(follow_up, dict) or follow_up.get("previous_issue_id") != original
                        or not all(isinstance(follow_up.get(key), str) and follow_up[key].strip()
                                   for key in ("previous_change", "remaining_problem", "why_insufficient", "requested_change"))):
                    old = previous.get(original, {})
                    if all(item.get(key) == old.get(key) for key in ("field", "reason", "action")):
                        continue
                    # 审稿人有权在人工落实后提出新问题。结构化的 follow_up 是推荐写法，
                    # 不应因缺少它而中断整个候选；保留为新的后续问题交给 Planner。
                    token = digest({
                        "previous": original,
                        "field": item.get("field"),
                        "reason": item.get("reason"),
                        "action": item.get("action"),
                    })[:16]
                    identifier = f"follow-up-{token}"
                    if identifier in reported:
                        continue
                    reported.add(identifier)
                    accepted.append({**item, "issue_id": identifier})
                    continue
                if identifier in resolved:
                    token = digest({"previous": original, "problem": follow_up["remaining_problem"],
                                    "change": follow_up["requested_change"]})[:16]
                    identifier = f"follow-up-{token}"
                    if identifier in reported:
                        continue
                    reported.add(identifier)
                accepted.append({**item, "issue_id": identifier})
            record[collection] = accepted
        resolved -= {item["issue_id"] for item in record["issues"] + record.get("suggestions", [])}
        existing = {item["issue_id"] for item in record["resolutions"]}
        record["resolutions"].extend(
            {"issue_id": key, "reason": "已核对人工补丁中的字段值写入当前权威对象。"}
            for key in sorted(resolved - existing)
        )
        record["resolved_issue_ids"] = sorted(resolved)
        if not record["issues"] and record["verdict"] in {"NEEDS_REVISION", "HUMAN_REVIEW_REQUIRED"}:
            record.update(verdict="APPROVED", reason="人工修改已核验，复审未提出仍需阻断的具体问题。")

    def _confirm_omitted_previous_issues(self, payload: dict, review: dict, system_prompt: str) -> dict:
        """对审稿人遗漏答复的旧阻断问题做定向复核，避免重复询问人工。"""
        context = payload.get("context") or {}
        blocking = context.get("previous_blocking_issue_ids")
        blocking_ids = set(blocking) if isinstance(blocking, list) else None
        prior = {
            item["issue_id"]: item
            for item in context.get("previous_issues", [])
            if isinstance(item, dict) and isinstance(item.get("issue_id"), str)
            and (blocking_ids is None or item["issue_id"] in blocking_ids)
        }
        implemented = set(context.get("implemented_human_issue_ids", []))
        prior = {key: item for key, item in prior.items() if key not in implemented}
        if not prior:
            return review
        for _ in range(2):
            active = {item.get("issue_id") for item in review.get("issues", [])}
            resolved = {item.get("issue_id") for item in review.get("resolutions", [])
                        if isinstance(item, dict)}
            missing = {key: prior[key] for key in prior if key not in active | resolved}
            if not missing:
                break
            focus = {**payload,
                     "resolution_request": sorted(missing.values(), key=lambda row: row["issue_id"])}
            try:
                followup = self._ask(focus, system_prompt=system_prompt + RESOLUTION_PROMPT)
            except ContractError:
                break
            progress = False
            for item in followup.get("issues", []):
                identifier = item.get("issue_id")
                if identifier in missing:
                    review["issues"] = [row for row in review.get("issues", [])
                                        if row.get("issue_id") != identifier]
                    review["issues"].append(item)
                    progress = True
            known = {row.get("issue_id") for row in review.get("resolutions", [])
                     if isinstance(row, dict)}
            for item in followup.get("resolutions", []):
                identifier = item.get("issue_id")
                if identifier in missing and identifier not in known:
                    review.setdefault("resolutions", []).append(item)
                    known.add(identifier)
                    progress = True
            if not progress:
                break
        return review

    @staticmethod
    def _validate_review_continuity(record: dict, previous: dict) -> None:
        """记录审核标准变化，并保留缺少依据的旧准入要求。"""
        old_issues = {item["issue_id"]: item for item in record["context"]["previous_issues"]}
        old_refs = {row["paper_id"] for row in previous.get("evidence", [])}
        new_refs = set(record["evidence_refs"]) - old_refs
        stage = record["draft"].get("experiment_kind")
        previous_stage = previous["draft"].get("experiment_kind")
        previous_suggestions = {item["issue_id"] for item in previous.get("suggestions", [])}

        def blocks_in_current_stage(item):
            # 已由控制器解决的意见不会因审稿人省略回复再变成当前阶段阻断。
            still_deferred = item["issue_id"] in previous_suggestions and stage == previous_stage
            return (not still_deferred and item["severity"] == "blocking"
                    and (stage is None or stage in item["blocking_scope"]))

        conflicts = []
        for collection in ("issues", "suggestions"):
            for item in list(record.get(collection, [])):
                before = old_issues.get(item["issue_id"])
                if before is None:
                    continue
                fields = ("criterion", "severity", "blocking_scope")
                if not any(before.get(key) != item.get(key) for key in fields):
                    continue
                paths = [row["field"].removeprefix("draft.") for row in (before, item)]
                changed = any(field_value(previous["draft"], path) != field_value(record["draft"], path)
                              for path in paths)
                if item.get("criterion_change_reason") and (changed or new_refs):
                    continue
                conflicts.append({"issue_id": item["issue_id"], "previous": before, "proposed": item})
                record[collection].remove(item)
                blocks = blocks_in_current_stage(before)
                record["issues" if blocks else "suggestions"].append(before)
        if conflicts:
            record["criterion_conflicts"] = conflicts
            if record["issues"] and record["verdict"] == "APPROVED":
                record["verdict"] = "NEEDS_REVISION"
            if record["verdict"] == "NEEDS_REVISION" and not record["issues"]:
                record["verdict"] = "APPROVED"
            record["reason"] = "审核标准变化缺少依据，沿用上一版标准。"
        active = {item["issue_id"] for item in [*record["issues"], *record.get("suggestions", [])]}
        resolved = ({item["issue_id"] for item in record.get("resolutions", [])}
                    | set(record.get("resolved_issue_ids", [])))
        missing = set(old_issues) - active - resolved
        if missing:
            record["unaddressed_issue_ids"] = sorted(missing)
            for issue_id in sorted(missing):
                item = old_issues[issue_id]
                blocks = blocks_in_current_stage(item)
                record["issues" if blocks else "suggestions"].append(item)
            if record["issues"] and record["verdict"] == "APPROVED":
                record["verdict"] = "NEEDS_REVISION"
                record["reason"] = "审稿回复未明确复核此前的阻断项。"

    def _review(self, kind: str, draft: dict, charter: dict, evidence: list[dict],
                problems: list[dict], context: dict) -> dict:
        """先验证硬规则，再请独立审稿人判断，必要时执行一次文献查询。"""
        problems = [identify_issue(item) for item in problems]
        record = {
            "kind": kind, "version": 1, "draft": draft, "draft_sha256": digest(draft), "created_at": now_iso(),
            "ruleset": RULESET, "prompt_version": REVIEW_PROMPT_VERSION, "reviewer_model": self.model,
            "review_policy_version": REVIEW_PROMPT_VERSION,
            "context": context, "rule_issues": problems, "evidence": evidence, "search": None,
            "review_input_sha256": digest({"kind": kind, "draft": draft, "charter": charter,
                                           "context": context, "evidence": evidence, "issues": problems}),
        }
        machine = [item for item in problems if item["category"] == "execution_finding"
                   or (kind == "experiment" and item["category"] == "platform_capability")]
        fatal = [item for item in problems if item not in machine]
        if fatal:
            problems = fatal
            human = any(item["field"] == "amendment" for item in problems)
            verdict = "HUMAN_REVIEW_REQUIRED" if human else "NEEDS_REVISION"
            if kind == METRIC_DEFINITION_REVIEW and problems[0]["field"] == "definition.sources":
                verdict = "NEEDS_EVIDENCE"
            return {**record, "scientific_verdict": "NOT_REVIEWED", "execution_status": "BLOCKED",
                    "integrity_status": "BLOCKED", "verdict": verdict, "reason": problems[0]["reason"],
                    "issues": problems, "resolutions": [], "evidence_refs": [], "agent_reviewed": False}
        if context.get("registered_quality_audit"):
            return {**record, "verdict": "APPROVED", "reason": "登记的数据质量审计使用冻结输入，结果由 Supervisor 核验。",
                    "issues": [], "evidence_refs": [], "agent_reviewed": False}
        payload = {"protocol_review_kind": kind, "draft": draft, "charter": charter,
                   "context": context, "evidence": evidence}
        reviewer = REVIEW_PROMPT
        if kind == "scientific":
            reviewer += ("\n本轮 verdict 只裁定科学设计。结合研究类型审查归因、样本、组别、操作化、"
                         "复现性、偏差以及分析是否回答问题。可选要素仅在缺失会改变解释时阻断。"
                         "领域细节应完整保留，全协议意见可省略 field。未解析来源留待冻结审核。"
                         "另返回 execution_assessment，含 status（FEASIBLE、HIGH_COMPLEXITY、"
                         "NEEDS_ENVIRONMENT、RESOURCE_BLOCKED、NEEDS_CLARIFICATION 之一）、具体 reason，"
                         "以及 estimates 对象（wall_seconds、memory_gb、disk_gb、cpu_cores、"
                         "gpu 为 none/optional/required）。审核实验规模、数据规模、算法实现复杂度、依赖数量与兼容性、"
                         "预计训练时间、内存、CPU、GPU、存储需求以及是否超过 capabilities.budget 中的任务预算。"
                         "只评估资源可行性与实现复杂度；方法未登记、观测不在内置清单、组数较多或非配对设计不能"
                         "直接判为不可执行。复杂度高记 HIGH_COMPLEXITY，需要新依赖或环境准备记 NEEDS_ENVIRONMENT，"
                         "预算是否足够由程序按 estimates 和任务预算核定。缺失完成实验所必需的信息记 "
                         "NEEDS_CLARIFICATION。不再要求把 groups、measurements、sources、claims 映射到固定内部执行器"
                         "角色；如提供映射仅作参考，键为草案原始 ID。若设计由已登记原生执行器执行，可继续提供旧版"
                         " groups、measurements、sources、claims 映射，多个测量共享指标时填写 "
                         "shared_measurement_reasons，并可按需提供 claim_rules 供冻结时锁定执行参数；"
                         "通用 Worker 不要求这些字段。科学合理仍可 APPROVED。")
        if machine:
            payload["machine_findings"] = machine
            reviewer += "\n机器执行问题会阻止冻结。请独立判断科学设计，并针对这些问题说明清单如何修订。"
        if context.get("scientific_protocol"):
            reviewer += ("\n逐项核对执行草案是否完整落实已批准科学协议，包括各组实际方法、数据、"
                         "测量、主张、采样、分析及领域细节。任何遗漏或语义改变须指出并阻止执行。")
        if context.get("unverified_revision_claims"):
            reviewer += ("\n程序已逐字段核对 Planner 的修订声明；context.unverified_revision_claims "
                         "列出声明已采纳但实际字段未变化的条目。请按当前草案重新判断这些问题是否"
                         "真正解决，不能仅凭 planner_reply 认定已完成。")
        if kind == "charter":
            reviewer += (
                "\nCharter 是文献检索和候选生成之前的任务边界，不是实验方案。"
                "若 research_mode 为 INNOVATION_DISCOVERY，候选 Idea 将在后续文献综合之后生成；"
                "不要要求 Charter 预先包含尚未生成的具体假设、效果阈值或证伪结果。"
                "检查任务是否要求后续候选有不同机制、可检验预测和证伪条件，并由后续 Planner/Schema 落实。"
                "不要建议扩大用户设置的分钟、费用或实验单元上限，也不要仅因任务包含多个阶段就拒绝 Charter；"
                "后续执行门禁负责按现有上限暂停、缩小范围或报告不可行条件。"
                "integrity_enforcement 中列出的 DatasetAudit、独立 Evaluator 和 Supervisor 门禁，"
                "是后续的实际验证机制。不得凭空要求 5% 等具体提升阈值。"
            )
        if kind in ("evaluation", "experiment") and (draft.get("metric_definition_reviews")
                or draft.get("metric_definition_hashes")):
            reviewer += (
                "\n生命周期指标的科学定义单独审查。Pilot 可先采集已登记的原始输入，"
                "准备实现期间没有可用分数。Confirmation 会从 Pilot 冻结兼容且已审核的实现与适配器。"
            )
        if kind == "evaluation":
            reviewer += (
                "\n本阶段只判断数据能否提供评价所需输入、定义是否符合文献、输出能否回答目标问题。若研究少数类，比较 observed_data 中各编码的样本数与 positive_label。若数据经过下采样或审计仅有范围，不能凭正类编号推断类频数。"
                "缺失/噪声注入比例、模型超参数和具体训练步骤由下一阶段 experimental_procedure 审查，"
                "不要要求把这些字段写入 generated_plan.metrics 或把训练方法写成新的评分公式。"
                "单列保留给确认实验的独立留出集由 split_contract 保证；不可要求每份草案重新定义划分。"
                "内置 ece 是程序已验算的等宽 top-label ECE；仅当它不衡量本假设要求的构念时提出意见。"
                "内置配方的验证由可信样例完成，禁止要求 Planner 提供手算 expected 或为实现另附论文来源。"
                "把仅重复请求内置评价器证明、划分定义或缺失注入算法的意见分别标为"
                " category=builtin_metric_validation、controller_split 或 intervention_design。"
            )
        if kind == "experiment":
            reviewer += (
                "\nprotocol_compilation 中的 scientific_finding 是待判断的科学问题。结合研究目标决定是否退修。"
                "\n核对 draft.experimental_procedure 规定的实际训练、比较和评价步骤，方法名称本身不能代替步骤。"
                "approved_evaluator 与 approved_evaluation 给出已通过的指标身份和定义，split_contract 描述程序强制的划分。"
                "无需草案重复已经由控制器实施的步骤；仍要检查数据、对照及拟执行流程能否检验假设。"
                "若 context.controller_data_interventions 非空，控制器按种子在各组进入 Worker 前执行同一份干预，"
                "留存实际掩码和阈值并核对输入哈希。只审查已声明机制和参数能否回答问题，不要求重写注入代码。"
                "注入算法、核验与分条件评分以 controller_intervention_contract 为准。"
                "verified_preflight 存在时，包含对冻结数据真实试算所得的各条件掩码统计。"
                "只要求重复其已有实现或诊断的意见使用 category=controller_intervention_proof。"
                "少数类编码以 observed_data 的实际计数为准；不得凭类别名称或常见二分类惯例否定其编码。"
                "resource_budget.max_evaluator_calls 是每个训练单元的评分调用上限。"
                "controller_evaluator_budget 给出整个实验核算出的单元数和评分次数。"
                "仅因混淆单元上限和总次数而要求改写前者时，使用 category=per_cell_evaluator_budget。"
                "使用 category=statistical_power 标记只关乎最终推断的样本量、种子或显著性建议。"
            )
        if kind == "experiment" and context.get("active_measurement_contracts"):
            reviewer += (
                "\n当前实验实际使用的指标输入输出契约见 context.active_measurement_contracts。"
                "其中已列出的评价器输入与计算方式由程序核验；审查各组如何产生这些合法输入，"
                "不要要求 Worker 重写已验证的评分公式。"
            )
        if kind == "experiment" and draft.get("experiment_kind") == "PILOT":
            reviewer += (
                "Pilot 的一个随机种子、各组共享样本和确认集隔离已由执行器强制。当前审核目的是判断"
                "预实验能否在这些边界内有效运行。允许结果为负，也无需通过显著性检验才能运行。"
                "列出会造成泄漏、破坏对照、无法复现所提机制或使评分无效的具体阻断项。"
                "显著性、跨种子稳定性与功效等要求若只影响确认，blocking_scope 填 CONFIRMATION。"
                "无法运行、泄漏、对照破坏或评分无效的问题必须阻止 Pilot。"
            )
            if draft.get("pilot_feasibility") == "verified_paired_execution":
                reviewer += (
                    "pilot_feasibility 由 Supervisor 核验配对执行和评分。"
                    "promotion_conditions 单独登记 Confirmation 的科学结果判定条件，不是 Pilot 的续跑条件。"
                )
        if kind == "experiment" and context.get("user_experiment_spec"):
            reviewer += (
                "\n本实验有不可变的 user_experiment_spec。只检查草案是否满足该规格以及代码提供的确定性校验结果。"
                "不要要求规格外的 K 值探索、额外统计显著性检验、额外指标或更多种子。"
                "此类扩展只能作为建议，不得返回 NEEDS_REVISION 或 HUMAN_REVIEW_REQUIRED。"
                "如果用户指定指标已有可信评价器、划分和配对种子一致、方法配置仅有允许差异，即应批准。"
            )
        elif kind == "evaluation" and context.get("user_experiment_spec"):
            reviewer += (
                "\n用户已锁定评价指标和数据划分。硬规则已验证指标在注册评价器中可计算。"
                "不要要求用户规格外的显著性检验、额外指标、K 值扫描或重复划分作为准入条件。"
                "方法学扩展记为建议，现有指标可以回答指定问题时应批准。"
            )
        if context.get("runtime_evaluator"):
            reviewer += (
                "\n评价器能力已由程序校验，不能仅因 generated.metrics.v1 或任务专用指标名不在项目级 evaluators.yaml 中判为不合法。"
                "该评价器由受版本哈希绑定的 Supervisor 代码实现，在本次 run 的 evaluator_registration.json 中登记；"
                "context.runtime_evaluator 列出实现入口、哈希、指标定义、已验证指标和检查方式。"
                "请逐项对照论文定义与公式、正类编码和数据来源。样例通过只验证计算，定义与证据不符或缺少所需输入应退修。"
                "但不能要求它预先出现在项目级注册表，也不能仅因它是新指标而拒绝。"
            )
        elif kind == "analysis" and draft.get("task", {}).get("analysis_type") == "dataset_audit":
            reviewer += (
                "\n这是由程序构造并绑定数据 SHA-256 的 dataset_audit 任务。"
                "按 context.audit_definitions 审查统计口径，按 context.report_validation 审查 DA Worker、"
                "Supervisor ArtifactGate 和 Planner 的验证链。不要要求没有定义的指标或重复运行人工计算。"
                "字段级风险按 Charter 明确要求核查；CSV 表头在 Skill 执行时才读取，不要求协议提前硬编码未声明字段。"
            )
        if kind in {"experiment", "scientific"}:
            brief = {"domain": self.task.get("domain"),
                     "research_question": self.task.get("question"),
                     "background": self.task.get("background")}
            purpose = "pilot_review" if draft.get("experiment_kind") == "PILOT" else "protocol_review"
            reviewer += skill_context_for("EXP", brief, purpose=purpose)
        if kind == METRIC_DEFINITION_REVIEW:
            reviewer += (
                "\nMETRIC_DEFINITION_REVIEW 独立审核科学定义，无需实现代码。核对公式、变量、来源引文是否"
                "实际支持定义、与 Claim 构念的一致性、任务前提、原始输入及采集可行性，以及聚合、方向、范围、单位和边界。"
                "literature_derived 的网页来源是全文检索后的兜底，审核页面中的原句是否足以支持公式及边界。"
                "research_defined 是本研究提出的度量，按公式、变量、推导和实验假说判断科学性，无需同一指标的外部出处。"
                "定义通过只代表允许冻结科学定义和数据采集要求。证据不足用 NEEDS_EVIDENCE，"
                "根本不适用且无法修订时用 REJECTED 并给出阻断理由。"
            )
        if kind == METRIC_IMPLEMENTATION_REVIEW:
            reviewer += (
                "\nMETRIC_IMPLEMENTATION_REVIEW 是实现登记审批。科学定义已有独立的 Definition Review。"
                "检查版本和摘要、独立 Validator 是否覆盖必要项目及其理由、代码或适配器遗漏、"
                "产物来源、安全执行和登记完整性。LLM_REVIEWED 是代码审查等级。"
                "仅在完整可登记时批准，无法修订时返回 REJECTED 并列出阻断理由。"
            )
        review = self._ask(payload, system_prompt=reviewer)
        if review["verdict"] == "NEEDS_EVIDENCE":
            record["search"], found = self._search(review.get("search_query", ""))
            record["evidence"] = [*evidence, *found]
            payload.update(evidence=record["evidence"], search=record["search"], first_review=review)
            review = self._ask(payload, system_prompt=reviewer)
            if review["verdict"] == "NEEDS_EVIDENCE" and kind not in METRIC_REVIEW_KINDS:
                review["verdict"] = "HUMAN_REVIEW_REQUIRED"
                if not review["issues"]:
                    review["issues"] = [identify_issue(issue(
                        kind, review["reason"], "人工补充或核对证据后重新提交"
                    ))]
        review = self._confirm_omitted_previous_issues(payload, review, reviewer)
        stage = draft.get("experiment_kind") if kind == "experiment" else None
        if stage == "PILOT":
            for item in review["issues"]:
                if item["category"] == "statistical_power" and item["severity"] == "blocking":
                    item["blocking_scope"] = ["CONFIRMATION"]
        if kind == "experiment" and (contract := context.get("controller_intervention_contract")):
            for item in review["issues"]:
                text = f"{item['field']} {item['reason']}".casefold()
                # 只归类重复索要诊断的意见。候选的机制定义、数据边界等仍需复核。
                if (_duplicates_verified_missingness(item, contract)
                        or (item["field"].removeprefix("draft.") == "experimental_procedure"
                            and text.endswith("缺失注入没有机制诊断步骤")
                            and item["action"].strip() == "新增注入机制诊断")):
                    item["category"] = "controller_intervention_proof"
        deferred_categories = set()
        if kind == "evaluation" and context.get("runtime_evaluator", {}).get("validated_metrics"):
            deferred_categories.update({"builtin_metric_validation", "intervention_design"})
            if context.get("split_contract"):
                deferred_categories.add("controller_split")
        if kind == "experiment" and context.get("controller_intervention_contract"):
            deferred_categories.add("controller_intervention_proof")
        budget = context.get("controller_evaluator_budget")
        scoring_verified = budget and budget["calls_per_cell"] == 1 + len(draft["secondary_metrics"])
        minority_fields = context.get("verified_minority_fields", {})
        audit_conflicts = set()
        for item in review["issues"]:
            item.pop("audit_resolution", None)
            if _contradicts_minority_audit(item, minority_fields):
                item["audit_resolution"] = "该改动会把正类从完整审计确认的少数类改为多数类。"
                audit_conflicts.add(item["issue_id"])
        review["suggestions"] = [
            item for item in review["issues"]
            if item["severity"] == "warning" or (stage and stage not in item["blocking_scope"])
            or item["issue_id"] in audit_conflicts
            or (scoring_verified and _verified_scoring_allowance(item, budget))
            or (item["category"] in deferred_categories and (
                item["category"] != "builtin_metric_validation"
                or any(
                    item["field"].removeprefix("draft.") in {f"generated_plan.metrics.{name}", f"metrics.{name}"}
                    and definition["recipe"] in DIRECTIONS
                    for name, definition in draft.get("generated_plan", {}).get("metrics", {}).items()
                )
            ))
        ]
        review["issues"] = [item for item in review["issues"] if item not in review["suggestions"]]
        if (kind not in METRIC_REVIEW_KINDS and not review["issues"] and review["suggestions"]
                and review["verdict"] == "NEEDS_REVISION"):
            review["verdict"] = "APPROVED"
            if audit_conflicts:
                review["reason"] = "完整数据的编码频数已核验正类，其他意见均未阻塞当前审核。"
        if review["issues"] and review["verdict"] == "APPROVED":
            review["verdict"] = "NEEDS_REVISION"
            review["reason"] = "此前阻断问题经复核仍未解决。"
        scientific_verdict = review["verdict"]
        execution_status = "BLOCKED" if machine else "SUPPORTED" if kind == "experiment" else "PENDING_FREEZE"
        if kind == "scientific":
            rows = (context["capabilities"].get("registered_reference")
                    or context["capabilities"].get("registered") or [])
            ids = {row["executor_id"] for row in rows} | {GENERATED}
            hypothesis = context.get("hypothesis") or {}
            plan_requirements = ((hypothesis.get("generated_plan") or {}).get("compute_requirements")
                                 if isinstance(hypothesis.get("generated_plan"), dict) else None)
            raw_assessment = review.get("execution_assessment")
            if not raw_assessment and scientific_verdict != "APPROVED":
                assessment = {"status": "NOT_ASSESSED", "reason": "等待科学设计修订"}
            elif not raw_assessment:
                budget_problems = resource_budget_problems(plan_requirements, context.get("resource_budget"))
                assessment = {
                    "status": "RESOURCE_BLOCKED" if budget_problems else "HIGH_COMPLEXITY",
                    "reason": ("审稿未提供可解析的执行可行性评估；程序按计划资源需求核对发现："
                               + "；".join(budget_problems) if budget_problems else
                               "审稿未提供可解析的执行可行性评估；程序按任务资源预算与运行环境核对。"),
                }
            elif not isinstance(raw_assessment, dict):
                budget_problems = resource_budget_problems(plan_requirements, context.get("resource_budget"))
                assessment = {
                    "status": "RESOURCE_BLOCKED" if budget_problems else "HIGH_COMPLEXITY",
                    "reason": ("审稿执行可行性评估格式无法解析；程序按计划资源需求核对发现："
                               + "；".join(budget_problems) if budget_problems else
                               "审稿执行可行性评估格式无法解析；程序按任务资源预算与运行环境核对。"),
                }
            else:
                prepared = dict(raw_assessment)
                if not isinstance(prepared.get("reason"), str) or not prepared["reason"].strip():
                    prepared["reason"] = "审稿未提供执行可行性理由；程序按任务预算与运行环境核对。"
                if (prepared.get("estimates") is not None
                        and not isinstance(prepared.get("estimates"), dict) and plan_requirements):
                    prepared.pop("estimates", None)
                try:
                    assessment = assess_mapping(draft, prepared, ids,
                                                budget=context.get("resource_budget"),
                                                plan_requirements=plan_requirements)
                except ContractError as error:
                    budget_problems = resource_budget_problems(plan_requirements, context.get("resource_budget"))
                    assessment = {
                        "status": "RESOURCE_BLOCKED" if budget_problems else "HIGH_COMPLEXITY",
                        "reason": (f"审稿执行评估无法解析（{error}）；程序按计划资源需求核对发现："
                                   + "；".join(budget_problems) if budget_problems else
                                   f"审稿执行评估无法解析（{error}）；程序按任务资源预算与运行环境核对。"),
                    }
            review["execution_assessment"] = assessment
            execution_status = assessment["status"]
        if machine:
            review["issues"].extend(machine)
            if review["verdict"] == "APPROVED":
                review.update(verdict="NEEDS_REVISION", reason=machine[0]["reason"])
        return {**record, **review, "scientific_verdict": scientific_verdict, "execution_status": execution_status,
                "integrity_status": "PENDING_FREEZE" if kind == "scientific" else "PASSED",
                "agent_reviewed": True, "review_input_sha256": digest(payload)}

    def _ask(self, payload: dict, *, system_prompt: str = REVIEW_PROMPT) -> dict:
        """归一化审稿输出；只有完全无法解析的回复才中断当前候选。"""
        response = self.chat([{"role": "system", "content": system_prompt},
                              {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}])
        available = {row["paper_id"] for row in payload["evidence"]}
        draft = payload.get("draft") or {}
        for key in ("dataset_ref", "hypothesis_id", "split_ref"):
            value = draft.get(key)
            if isinstance(value, str) and value:
                available.add(value)
        available.update(draft_source_ids(draft))
        metric_review = payload["protocol_review_kind"] in METRIC_REVIEW_KINDS
        problem = review_response_problem(response, available, metric_review=metric_review)
        if problem:
            try:
                write_json_atomic(self.root / "research" / "protocol_review_invalid.json",
                                  {"reason": problem, "kind": payload["protocol_review_kind"],
                                   "response": response, "at": now_iso()})
            except OSError:
                pass
            raise ContractError(f"协议审稿回复无效：{problem}")
        normalized = normalize_review_response(response, available, metric_review=metric_review)
        verdict, reason, issues = normalized["verdict"], normalized["reason"], normalized["issues"]
        refs, query = normalized["evidence_refs"], normalized["search_query"]
        prior = {item["issue_id"] for item in payload["context"].get("previous_issues", [])}
        active = {item["issue_id"] for item in issues}
        verified_resolutions = []
        for item in normalized["resolutions"]:
            if item["issue_id"] not in prior - active:
                continue
            verified_resolutions.append(item)
        extra = {}
        if payload["protocol_review_kind"] == "scientific" and isinstance(
                normalized.get("execution_assessment"), dict):
            extra["execution_assessment"] = normalized["execution_assessment"]
        for key in ("normalization_notes", "ignored_evidence_refs"):
            if normalized.get(key):
                extra[key] = normalized[key]
        return {**extra, "verdict": verdict, "reason": reason, "issues": issues,
                "evidence_refs": refs, "search_query": query, "resolutions": verified_resolutions}

    def _search(self, query: str) -> tuple[dict, list[dict]]:
        """通过既有 OpenAlex/arXiv 检索取得独立证据，并记录失败或空结果。"""
        query = " ".join(query.split())
        remaining = remaining_seconds(self.state, self.task)
        if self.task.get("constraints", {}).get("offline") or remaining < 4:
            return {"status": "UNAVAILABLE", "reason": "离线约束或剩余时间不足"}, []
        if not 3 <= len(query) <= 180 or re.search(r"[:/\\@]", query):
            return {"status": "UNAVAILABLE", "reason": "查询须使用公共学术关键词"}, []
        result = search_all(query, limit_per_source=2, timeout=min(6, remaining / 4), translate=False)
        sources, errors = list(result.sources), dict(result.errors)
        papers = result.papers
        crossref_succeeded = False
        remaining = remaining_seconds(self.state, self.task)
        if not papers and remaining >= 2:
            sources.append("crossref")
            try:
                papers = search_crossref(query, 4, min(6, remaining / 2))
                crossref_succeeded = True
            except SearchError as exc:
                errors["crossref"] = str(exc)
        search_id = hashlib.sha256(query.encode("utf-8")).hexdigest()[:8]
        found = [{"paper_id": f"review-{search_id}-{index}", "title": item.title, "source_url": item.url,
                  "doi": item.doi, "source": item.source, "year": item.year,
                  "venue": item.venue, "publication_type": item.publication_type,
                  "html_url": item.html_url, "pdf_url": item.pdf_url,
                  "abstract": (item.abstract or "")[:1800]}
                 for index, item in enumerate(papers[:4], 1)]
        successful_sources = [source for source in result.sources if source not in errors]
        if crossref_succeeded:
            successful_sources.append("crossref")
        status = "FOUND" if found else "NO_RESULTS" if successful_sources else "UNAVAILABLE"
        return {"query": query, "sources": sources, "retrieved_at": now_iso(),
                "status": status, "errors": errors}, found

    def search_related_works(self, query: str) -> tuple[dict, list[dict]]:
        """为创新创意复用 OpenAlex、arXiv 和 Crossref 的限量学术检索。"""
        return self._search(query)

    def deep_read_related_works(self, papers: list[dict], *, limit: int = 2) -> list[dict]:
        """按新颖性证据缺口深读最相关论文，并只返回全文原句核验后的字段证据。"""
        results = []
        for paper in papers[:max(0, min(limit, 2))]:
            remaining = remaining_seconds(self.state, self.task)
            if remaining < 5:
                break
            source_url = paper.get("source_url") or paper.get("url") or ""
            record = deep_read(
                Paper(
                    title=str(paper.get("title") or "Untitled"), authors=tuple(paper.get("authors") or ()),
                    year=paper.get("year"), doi=paper.get("doi"), url=source_url,
                    abstract=str(paper.get("abstract") or ""), venue=paper.get("venue"),
                    source=str(paper.get("source") or "related-work"),
                    html_url=paper.get("html_url"), pdf_url=paper.get("pdf_url"),
                ),
                chat=self.chat, use_llm=True, timeout=min(30, remaining / 4),
            )
            enriched = build_paper_evidence(record)
            results.append({**paper, "deep_read_status": record.status,
                            "deep_read_provider": record.provider,
                            "deep_read_url": record.fulltext_url,
                            "deep_read_error": record.error,
                            "full_text_sections": record.sections,
                            "full_text_fields": enriched["fields"],
                            "full_text_unknown_fields": enriched["unknown_fields"]})
        return results
