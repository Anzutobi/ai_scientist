"""记录数据约束歧义的人工确认，并在确认后恢复数据源发现。"""
from __future__ import annotations

from pathlib import Path

from ..contracts.loader import (ContractError, now_iso, read_json, validate_artifact,
                                write_json_atomic, write_jsonl_atomic)
from .dataset_catalog import find_datasets
from .dataset_constraints import _identity_mentions
from .resources import GENERATED

CLARIFICATION_PATH = "plan/dataset_clarification.json"
SOURCES_PATH = "plan/dataset_sources.json"
CONSTRAINTS_PATH = "plan/dataset_constraints.json"
WORKFLOW_PATH = "plan/innovation_discovery.json"


def load_clarification(root: Path) -> dict | None:
    """读取当前运行的待确认数据集说明；不存在时返回 None。"""
    path = Path(root) / CLARIFICATION_PATH
    return read_json(path) if path.is_file() else None


def _save_clarification(root: Path, data: dict) -> dict:
    """保存确认状态并更新时间。"""
    data = {**data, "updated_at": now_iso()}
    write_json_atomic(Path(root) / CLARIFICATION_PATH, data)
    return data


def _recommended_for_request(request: dict) -> dict | None:
    """从 Planner 请求和用户偏好中挑出一个可确认的具体数据源。"""
    requested_ref = request.get("requested_ref")
    rows = find_datasets(str(requested_ref)) if requested_ref else []
    concrete = request.get("source_lock") or request.get("url")
    requested_source = request.get("requested_source")
    if not concrete and isinstance(requested_source, str) and requested_source.startswith(
            ("builtin:", "local:", "input:", "https://", "http://")):
        concrete = requested_source
    if concrete:
        row = rows[0] if len(rows) == 1 else None
        return {
            "source": concrete, "ref": requested_ref or concrete,
            "label": row["name"] if row else (requested_ref or concrete),
            **({"canonical_dataset_id": row["canonical_id"]} if row else {}),
        }
    if rows:
        builtin_rows = [row for row in rows if row.get("builtin_source")]
        if len(builtin_rows) == 1:
            row = builtin_rows[0]
            return {"source": row["builtin_source"], "ref": row["dataset_id"],
                    "label": row["name"], "canonical_dataset_id": row["canonical_id"]}
        if len(rows) == 1:
            row = rows[0]
            if row.get("builtin_source"):
                return {"source": row["builtin_source"], "ref": row["dataset_id"],
                        "label": row["name"], "canonical_dataset_id": row["canonical_id"]}
            return {"identity": row["canonical_id"], "ref": row["dataset_id"], "label": row["name"]}
    identities = request.get("identities") or []
    preferences = request.get("preferences") or []
    if len(identities) == 1:
        return {"identity": identities[0], "ref": requested_ref or identities[0], "label": identities[0]}
    if len(preferences) == 1:
        return {"identity": preferences[0], "ref": requested_ref or preferences[0], "label": preferences[0]}
    return None


def clarification_for_fallback(root: Path, fallback_reason: str) -> dict | None:
    """在创新数据源回退前检查是否为约束歧义，并生成待确认问题。"""
    path = Path(root) / CLARIFICATION_PATH
    if path.is_file():
        existing = read_json(path)
        return existing if existing.get("status") == "PENDING" else None
    workflow_path = Path(root) / WORKFLOW_PATH
    sources_path = Path(root) / SOURCES_PATH
    if not workflow_path.is_file() or not sources_path.is_file():
        return None
    workflow = read_json(workflow_path)
    sources = read_json(sources_path)
    ambiguous = []
    for idea in workflow.get("ideas", []):
        if idea.get("status") not in {"SOURCE_SEARCHED", "DATA_BLOCKED"}:
            continue
        record = sources.get(idea.get("idea_id")) or {}
        request = record.get("request") or {}
        if request.get("constraint_status") == "AMBIGUOUS":
            ambiguous.append((idea, request, record))
    if not ambiguous:
        return None
    ambiguous.sort(key=lambda item: -(item[0].get("feasibility") or {}).get("score", 0))
    idea, request, record = ambiguous[0]
    recommended = _recommended_for_request(request)
    reason = record.get("reason") or fallback_reason
    if recommended:
        label = recommended.get("label") or recommended.get("ref") or recommended.get("source")
        location = recommended.get("source") or recommended.get("identity")
        question = (f"数据约束存在歧义，无法唯一确定数据源：{reason}。"
                    f"是否允许使用 {label}（{location}）作为本次研究数据源？")
    else:
        question = (f"数据约束存在歧义，无法唯一确定数据源：{reason}。"
                    "请提供一个明确的数据集（名称、UCI/OpenML ID 或 URL）。")
    return _save_clarification(root, {
        "schema_version": 1,
        "status": "PENDING",
        "question": question,
        "reason": reason,
        "recommended": recommended,
        "idea_ids": [item[0].get("idea_id") for item in ambiguous],
        "answer": None,
        "created_at": now_iso(),
    })


def _resolve_dataset_text(text: str) -> dict:
    """把用户输入的数据集名称、ID 或 URL 解析为可执行的确认规则。"""
    value = text.strip()
    if not value:
        raise ContractError("请输入明确的数据集名称、ID 或 URL")
    if value.startswith(("builtin:", "local:", "input:", "https://", "http://")):
        return {"source": value, "ref": value}
    rows = find_datasets(value)
    if not rows:
        identities = _identity_mentions(value)
        if len(identities) == 1:
            return {"identity": next(iter(identities)), "ref": value}
        raise ContractError("无法识别该数据集，请输入目录中的名称/ID、UCI/OpenML ID 或公开文件 URL")
    canonical = {row["canonical_id"] for row in rows}
    if len(rows) > 1 and len(canonical) == 1:
        rows = [next((row for row in rows if row.get("builtin_source")), rows[0])]
    if len(rows) > 1:
        raise ContractError("该名称对应多个数据集，请输入更明确的名称、ID 或 URL")
    row = rows[0]
    if row.get("builtin_source"):
        return {"source": row["builtin_source"], "ref": row["dataset_id"],
                "label": row["name"], "canonical_dataset_id": row["canonical_id"]}
    return {"identity": row["canonical_id"], "ref": row["dataset_id"], "label": row["name"]}


def answer_from_text(text: str, recommended: dict | None) -> dict:
    """把交互输入转换为确认/拒绝/自定义数据集答复。"""
    value = text.strip()
    if value.casefold() in {"y", "yes", "是"} or (not value and recommended):
        if not recommended:
            raise ContractError("当前没有可确认的推荐数据源，请输入数据集名称、ID 或 URL")
        return {"decision": "confirm"}
    if value.casefold() in {"n", "no", "否", "放弃"}:
        return {"decision": "decline"}
    if not value:
        raise ContractError("请输入 y 确认推荐、n 放弃，或输入明确的数据集名称、ID 或 URL")
    return {"decision": "custom", **_resolve_dataset_text(value)}


def _normalize_answer(answer: object, recommended: dict | None) -> dict:
    """校验文件提交或交互提交的答复格式。"""
    if isinstance(answer, str):
        return answer_from_text(answer, recommended)
    if not isinstance(answer, dict):
        raise ContractError("数据源确认答复必须是对象或字符串")
    decision = answer.get("decision")
    if decision == "confirm":
        if not recommended:
            raise ContractError("当前没有可确认的推荐数据源")
        return {"decision": "confirm"}
    if decision == "decline":
        return {"decision": "decline"}
    if decision == "custom":
        source = answer.get("source")
        identity = answer.get("identity")
        if isinstance(source, str) and source.strip():
            return {"decision": "custom", "source": source.strip(),
                    **{key: answer[key] for key in ("ref", "label") if isinstance(answer.get(key), str)}}
        if isinstance(identity, str) and identity.strip():
            return {"decision": "custom", "identity": identity.strip(),
                    **{key: answer[key] for key in ("ref", "label") if isinstance(answer.get(key), str)}}
        if isinstance(answer.get("text"), str):
            return answer_from_text(answer["text"], recommended)
    raise ContractError("数据源确认答复须包含 decision: confirm/decline/custom，或 text")


def _reset_source_discovery(root: Path, idea_ids: list[str]) -> None:
    """用户确认数据源后只回退数据源发现，不重跑新颖性和可行性审查。"""
    workflow_path = Path(root) / WORKFLOW_PATH
    if not workflow_path.is_file():
        return
    workflow = read_json(workflow_path)
    validate_artifact("innovation_discovery", workflow, source=WORKFLOW_PATH)
    reset_ids = []
    for idea in workflow.get("ideas", []):
        if idea["idea_id"] not in idea_ids or idea.get("status") not in {"SOURCE_SEARCHED", "DATA_BLOCKED"}:
            continue
        feasibility = idea.get("feasibility") or {}
        if feasibility.get("decision") != "FEASIBLE":
            continue
        idea["status"] = "FEASIBLE"
        idea.pop("audit_failure", None)
        idea["dataset_sources"] = []
        idea["data_sources_found"] = 0
        idea["selected_dataset_source_id"] = None
        hypothesis = idea.get("hypothesis")
        if isinstance(hypothesis, dict):
            hypothesis["candidate_experiment_id"] = GENERATED
            hypothesis["feasibility"] = {
                "score": feasibility.get("score", 0),
                "reason": feasibility.get("reason", ""),
            }
        reset_ids.append(idea.get("idea_id"))
    if not reset_ids:
        return
    workflow["phase"] = "DATA_DISCOVERY"
    workflow.pop("fallback_reason", None)
    workflow.pop("selection", None)
    for identifier in reset_ids:
        workflow.get("card_failures", {}).pop(identifier, None)
    validate_artifact("innovation_discovery", workflow, source=WORKFLOW_PATH)
    write_json_atomic(workflow_path, workflow)
    write_jsonl_atomic(Path(root) / "plan" / "hypothesis_pool.jsonl",
                       [idea["hypothesis"] for idea in workflow.get("ideas", [])])
    sources_path = Path(root) / SOURCES_PATH
    if sources_path.is_file():
        sources = read_json(sources_path)
        for identifier in reset_ids:
            sources.pop(identifier, None)
        write_json_atomic(sources_path, sources)


def apply_dataset_answer(root: Path, answer: object) -> dict:
    """保存用户确认，更新约束快照并准备重新解析数据源。"""
    clarification = load_clarification(root)
    if not clarification or clarification.get("status") != "PENDING":
        raise ContractError("当前研究没有待确认的数据集歧义")
    recommended = clarification.get("recommended")
    normalized = _normalize_answer(answer, recommended)
    resolved: dict = {}
    if normalized["decision"] == "confirm":
        resolved = {key: recommended[key] for key in ("source", "identity", "ref", "label")
                    if recommended and recommended.get(key)}
        if not (resolved.get("source") or resolved.get("identity")):
            raise ContractError("推荐数据源缺少可执行的来源或身份")
    elif normalized["decision"] == "custom":
        resolved = {key: normalized[key] for key in ("source", "identity", "ref", "label")
                    if normalized.get(key)}
        if not (resolved.get("source") or resolved.get("identity")):
            raise ContractError("自定义数据集缺少来源或身份")
    if resolved:
        snapshot_path = Path(root) / CONSTRAINTS_PATH
        if not snapshot_path.is_file():
            raise ContractError("缺少已冻结的数据约束快照，无法保存数据源确认")
        snapshot = read_json(snapshot_path)
        snapshot["user_confirmation"] = {
            **resolved,
            "confirmed_at": now_iso(),
        }
        write_json_atomic(snapshot_path, snapshot)
        _reset_source_discovery(Path(root), clarification["idea_ids"])
    answer_payload = {**normalized, **resolved}
    return _save_clarification(Path(root), {
        **clarification,
        "status": "CONFIRMED" if resolved else "DECLINED",
        "answer": answer_payload,
    })
