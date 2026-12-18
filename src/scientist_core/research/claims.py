"""Claim Registry：主张、测量计划、证据资格与冻结版本的唯一权威来源。

Planner 生成的 ``hypothesis.claims`` 只是规划草案。PLAN 完成时由 Manager 调用
``build_registry``/``freeze_registry`` 冻结为 ``plan/claims.v<N>.json``；此后协议
编译、证据判定和写作都只读取该冻结版本。修改 claim 必须产生新版本，并保留
父版本哈希与修改时的结果可见状态。

本模块只做纯逻辑：不启动 Worker、不读写实验产物、不依赖 Manager。
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Iterable, Mapping

from jsonschema import Draft7Validator

from ..contracts.loader import (ContractError, load_schema, now_iso, read_json, sha256_file,
                                validate_artifact, write_json_atomic)
from .metric_registry import measurement_contract

REGISTRY_DIR = "plan"
REGISTRY_GLOB = "claims.v*.json"
LEGACY_HISTORICAL = "LEGACY_UNSTRUCTURED"
RESEARCH_PLAN_PATH = "plan/research_plan.v1.json"
CLAIM_MIGRATION_PATH = "plan/claim_contract_migration.json"
CLAIM_MIGRATION_SOURCE = "EXPLICIT_HISTORICAL_MIGRATION"

# Measurement Plan 状态只回答"这项测量有没有完成且回执有效"。
PLAN_STATUSES = ("PLANNED", "PENDING_STAGE", "MEASURED", "MEASUREMENT_INVALID",
                 "NOT_EXECUTED", "SKIPPED_APPROVED")
# Claim 状态回答"这些测量对主张说明了什么"。
CLAIM_STATUSES = ("PENDING", "PENDING_CONFIRMATION", "UNTESTED", "INCONCLUSIVE",
                  "PRELIMINARY_SUPPORT", "PRELIMINARY_CONTRADICTION", "SUPPORTED",
                  "CONTRADICTED", LEGACY_HISTORICAL)
EVIDENCE_TIERS = ("PILOT", "CONFIRMATORY", "EXPLORATORY")
DECISION_SCOPES = ("FEASIBILITY_ONLY", "REGISTERED_SCIENTIFIC_CLAIM", "EXPLORATORY_ONLY")
CLAIM_MODE_REQUIRED = "REQUIRED"
CLAIM_MODE_NOT_APPLICABLE = "NOT_APPLICABLE"
CLAIM_MODE_LEGACY = "LEGACY"
CLAIM_MODES = {CLAIM_MODE_REQUIRED, CLAIM_MODE_NOT_APPLICABLE, CLAIM_MODE_LEGACY}
# 不产生实验协议/科学结论的研究路径明确不适用 Claim 机制。
CLAIM_NOT_APPLICABLE_MODES = {"KNOWLEDGE_SYNTHESIS", "DATA_EXPLORATION", "EXPLORATORY_ANALYSIS"}

# 输入来源 -> 生成器契约。名称匹配不够，还要核对作用域、重采样次数、输出与来源。
PRODUCER_CONTRACTS: dict[str, dict[str, Any]] = {
    "metric_artifact": {"operations": {"metric_only"}, "scopes": None,
                        "outputs": {"metric_artifact"}, "provenance": set()},
    "metric_value": {"operations": {"metric_only"}, "scopes": None,
                     "outputs": set(), "provenance": set()},
    "predictions": {"operations": {"metric_only"},
                    "scopes": None, "outputs": {"predictions"}, "provenance": set()},
    "probabilities": {"operations": {"probability_predictions"}, "scopes": None,
                      "outputs": {"predictions", "probabilities"}, "provenance": set()},
    "features": {"operations": {"training_fold_split"}, "scopes": None,
                 "outputs": {"features", "predictions"}, "provenance": set()},
    "selection_sets": {
        "operations": {"repeated_subsampling"}, "scopes": {"training_fold_only"},
        "minimum_resamples": 2,
        "outputs": {"selection_sets"}, "provenance": set(),
    },
    "pseudo_label_audit": {
        "operations": {"pseudo_label_pool"}, "scopes": {"training_fold_only"},
        "outputs": {"pseudo_label_audit"}, "provenance": set(),
    },
}


def digest(value: Mapping) -> str:
    """对注册表或回执做稳定 JSON 摘要，作为版本身份。"""
    data = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def claim_contract_mode_for_research(mode: str) -> str:
    """按研究模式决定新建 ResearchPlan 的 Claim Contract 模式。"""
    return (CLAIM_MODE_NOT_APPLICABLE if str(mode or "").upper() in CLAIM_NOT_APPLICABLE_MODES
            else CLAIM_MODE_REQUIRED)


def _valid_migration_record(root: Path, plan: Mapping, path: Path) -> dict:
    """核验显式历史迁移记录确实对应当前 ResearchPlan 摘要。"""
    record = read_json(path)
    plan_path = Path(root) / RESEARCH_PLAN_PATH
    if not isinstance(record, Mapping):
        raise ContractError("Claim Contract 迁移记录格式无效")
    if (record.get("schema_version") != 1 or record.get("mode") != CLAIM_MODE_LEGACY
            or record.get("result") != CLAIM_MODE_LEGACY
            or record.get("migration_source") != CLAIM_MIGRATION_SOURCE
            or record.get("research_id") != plan.get("research_id")
            or record.get("plan_path") != RESEARCH_PLAN_PATH
            or not plan_path.is_file()
            or record.get("plan_sha256") != sha256_file(plan_path)):
        raise ContractError("Claim Contract 迁移记录无效，或已与当前 ResearchPlan 不一致")
    return dict(record)


def resolve_research_plan_contract(root: Path, plan: Mapping) -> str:
    """解析新建/历史 ResearchPlan 的 Claim Contract 模式；缺失字段不再自动 LEGACY。"""
    root = Path(root)
    contract = plan.get("claim_contract")
    migration_path = root / CLAIM_MIGRATION_PATH
    if migration_path.is_file():
        _valid_migration_record(root, plan, migration_path)
        if contract not in (None, CLAIM_MODE_LEGACY):
            raise ContractError(
                "ResearchPlan 已显式声明 Claim Contract，但存在历史迁移记录，二者不能混用")
        return CLAIM_MODE_LEGACY
    if contract in (CLAIM_MODE_REQUIRED, CLAIM_MODE_NOT_APPLICABLE):
        return str(contract)
    if contract == CLAIM_MODE_LEGACY:
        raise ContractError(
            "LEGACY Claim Contract 只能通过显式历史迁移记录读取；请调用 "
            "migrate_legacy_research_plan()")
    if contract is None:
        raise ContractError(
            "ResearchPlan 缺少 claim_contract：新研究必须显式声明 REQUIRED 或 NOT_APPLICABLE；"
            "历史计划需先调用 migrate_legacy_research_plan() 显式迁移")
    raise ContractError(f"未知的 Claim Contract 模式: {contract!r}")


def load_research_plan_contract(root: Path) -> str:
    """从研究目录读取 ResearchPlan 并解析 Claim Contract，供协议绑定/校验使用。"""
    plan_path = Path(root) / RESEARCH_PLAN_PATH
    if not plan_path.is_file():
        raise ContractError("缺少研究计划，无法确认 Claim Contract")
    return resolve_research_plan_contract(Path(root), read_json(plan_path))


def migrate_legacy_research_plan(root: Path, *, reason: str = "显式历史研究兼容迁移") -> dict:
    """显式登记历史 ResearchPlan 的 LEGACY 身份；不修改原始 ResearchPlan。

    这是唯一把缺少 claim_contract 的历史计划接入 Legacy 读取路径的入口。
    迁移记录保存原计划摘要、来源、结果与观察到的历史产物信息。
    """
    root = Path(root)
    plan_path = root / RESEARCH_PLAN_PATH
    if not plan_path.is_file():
        raise ContractError("缺少历史 ResearchPlan，无法迁移")
    plan = read_json(plan_path)
    contract = plan.get("claim_contract")
    if contract not in (None, CLAIM_MODE_LEGACY):
        raise ContractError("只有缺少 claim_contract 或显式为 LEGACY 的旧计划可以迁移")
    record_path = root / CLAIM_MIGRATION_PATH
    plan_digest = sha256_file(plan_path)
    if record_path.is_file():
        record = read_json(record_path)
        if record.get("plan_sha256") != plan_digest:
            raise ContractError("已有 Claim Contract 迁移记录与当前 ResearchPlan 摘要不一致")
        return _valid_migration_record(root, plan, record_path)
    record = {
        "schema_version": 1, "research_id": plan.get("research_id"),
        "mode": CLAIM_MODE_LEGACY, "result": CLAIM_MODE_LEGACY,
        "migration_source": CLAIM_MIGRATION_SOURCE,
        "reason": str(reason or "显式历史研究兼容迁移"),
        "plan_path": RESEARCH_PLAN_PATH, "plan_sha256": plan_digest,
        "historical_markers": {
            "plan_created_at": plan.get("created_at"),
            "research_tree_present": (root / "research" / "tree.json").is_file(),
            "state_present": (root / "state.json").is_file(),
        },
        "migrated_at": now_iso(),
    }
    write_json_atomic(record_path, record)
    return record


def contract_sha256(entry: Mapping) -> str:
    """Hypothesis 注册条目的契约身份；只覆盖主张定义，不受版本元数据影响。"""
    return digest({"hypothesis_id": entry["hypothesis_id"],
                   "claim_aggregation": entry["claim_aggregation"],
                   "claims": entry["claims"]})


def validate_hypothesis_claim_contract(hypothesis: Mapping, *, source: str = "Planner hypothesis") -> list[dict]:
    """校验结构化科学主张满足 REQUIRED 契约，返回编译后的 Claim 列表。

    该检查只做确定性的结构与语义绑定检查，不调用 LLM。Planner 修订与
    Manager 动态衍生假设都必须通过同一检查，避免通过删除 Claim 绕过。
    """
    hypothesis_id = str(hypothesis.get("hypothesis_id") or "?")
    drafts = hypothesis.get("scientific_claims")
    if not isinstance(drafts, list) or not drafts:
        raise ContractError(
            f"{source}: {hypothesis_id} 必须提供非空 scientific_claims；"
            "新研究不能因缺少 Claim 自动降级为 LEGACY")
    try:
        compiled = compile_scientific_claims(hypothesis)
    except (KeyError, TypeError, ValueError) as error:
        raise ContractError(
            f"{source}: {hypothesis_id} 的 scientific_claims 无法编译为 Claim · {error}") from error
    if len(compiled) != len(drafts):
        raise ContractError(f"{source}: {hypothesis_id} 的科学主张编译数量不一致")
    primary_endpoint = hypothesis.get("primary_endpoint") or {}
    plan_metrics = ((hypothesis.get("generated_plan") or {}).get("metrics") or {})
    measured = set(hypothesis.get("metric_candidates") or [])
    if isinstance(plan_metrics, Mapping):
        measured.update(plan_metrics)
    if primary_endpoint.get("metric"):
        measured.add(primary_endpoint["metric"])
    directions = {}
    if isinstance(plan_metrics, Mapping):
        for metric, definition in plan_metrics.items():
            if isinstance(definition, Mapping) and definition.get("direction"):
                directions[metric] = definition["direction"]
    if primary_endpoint.get("metric") and primary_endpoint.get("direction"):
        directions[primary_endpoint["metric"]] = primary_endpoint["direction"]
    seen: set[str] = set()
    for draft, claim in zip(drafts, compiled):
        claim_id = str(claim["claim_id"])
        if claim_id in seen:
            raise ContractError(f"{source}: {hypothesis_id} 的科学主张 ID 重复 · {claim_id}")
        seen.add(claim_id)
        validate_claim(claim, source=f"{source}:{claim_id}")
        metric = str(draft["metric"])
        if metric not in measured:
            raise ContractError(
                f"科学主张 {claim_id} 的指标 {metric} 未被实验指标定义覆盖")
        if metric in directions and draft["direction"] != directions[metric]:
            raise ContractError(
                f"科学主张 {claim_id} 的指标方向与实验指标定义不一致")
        stage = str(draft["required_stage"])
        if stage == "CONFIRMATION":
            if draft.get("evidence_tier") not in (None, "CONFIRMATORY"):
                raise ContractError(f"科学主张 {claim_id} 的 Confirmation 证据层级不合法")
            if draft.get("decision_scope") not in (None, "REGISTERED_SCIENTIFIC_CLAIM"):
                raise ContractError(f"科学主张 {claim_id} 的 Confirmation 决策范围不合法")
            if not (draft.get("statistical_requirement") or "minimum_effect" in draft):
                raise ContractError(
                    f"科学主张 {claim_id} 的 Confirmation 决策规则缺少最小效应量或统计要求")
        else:
            if draft.get("evidence_tier") not in (None, "PILOT", "EXPLORATORY"):
                raise ContractError(f"科学主张 {claim_id} 的 Pilot 证据层级不合法")
            if draft.get("decision_scope") not in (None, "FEASIBILITY_ONLY", "EXPLORATORY_ONLY"):
                raise ContractError(f"科学主张 {claim_id} 的 Pilot 决策范围不合法")
            if not (draft.get("statistical_requirement") or "minimum_effect" in draft
                    or "minimum_value" in draft):
                raise ContractError(
                    f"科学主张 {claim_id} 的 Pilot 决策规则缺少最小效应量或统计要求")
        if (draft.get("role") == "guardrail" and primary_endpoint.get("metric") == metric):
            raise ContractError(f"科学主张 {claim_id} 不能把主终点指标登记为 guardrail")
    if not any(str(draft["required_stage"]) == "CONFIRMATION" for draft in drafts):
        raise ContractError(
            f"{source}: {hypothesis_id} 必须至少包含一条 Confirmation 科学主张")
    primary_claims = [draft for draft in drafts if draft.get("role", "primary") == "primary"]
    if primary_endpoint.get("metric"):
        if not any(draft["metric"] == primary_endpoint["metric"] for draft in primary_claims):
            raise ContractError(
                f"{source}: {hypothesis_id} 的 primary 主张必须覆盖 primary_endpoint 指标")
    elif not primary_claims:
        raise ContractError(f"{source}: {hypothesis_id} 必须至少登记一条 primary 科学主张")
    return compiled


def _claim_validator() -> Draft7Validator:
    """claim 定义内联在 claim_plan schema 中，可单独校验单条主张。"""
    definitions = load_schema("claim_plan")["definitions"]
    return Draft7Validator({"$ref": "#/definitions/claim", "definitions": definitions})


def validate_claim(claim: Any, source: str = "claim") -> None:
    """校验单条主张；失败时给出可定位的 ContractError。"""
    errors = sorted(_claim_validator().iter_errors(claim), key=lambda item: list(item.absolute_path))
    if not errors:
        return
    first = errors[0]
    pointer = "/" + "/".join(str(part) for part in first.absolute_path) if first.absolute_path else "/"
    raise ContractError(f"{source}: {first.message} (at {pointer})",
                        field_path=".".join(str(part) for part in first.absolute_path) or None)


def default_claim_aggregation(claims: Iterable[Mapping]) -> dict:
    """默认要求全部 claim 成立；可选 claim 只做补充报告。"""
    identifiers = [str(claim["claim_id"]) for claim in claims]
    return {"type": "all_required_claims", "required_claim_ids": identifiers}


def scientific_claim_registry(draft: dict, frozen_at: str, claim_ids: dict | None = None) -> dict:
    """科学审查时登记开放观测，执行时另行绑定可核验的测量实现。"""
    claims = []
    hid = draft["hypothesis_id"]
    for index, source in enumerate(draft["claims"], start=1):
        plans = [{"observation_id": row["id"], "name": row["name"], "construct": row["construct"],
                  "operationalization": row["operationalization"], "required_for_claim": True,
                  "observation": row} for row in draft["measurements"] if source["id"] in row["claim_refs"]]
        local_id = claim_ids[source["id"]] if claim_ids is not None else f"C{index}"
        claims.append({"claim_id": f"{hid}-{local_id}", "hypothesis_id": hid, "scientific_claim_id": source["id"],
                       "statement": source["statement"], "kind": "observation", "evidence_kind": "observation",
                       "evidence_tier": source.get("evidence_tier", "EXPLORATORY"),
                       "decision_scope": source.get("decision_scope", "EXPLORATORY_ONLY"),
                       "provenance": "PLANNER", "evidence_eligibility": "NEW_CONTRACT",
                       "measurement_plans": plans, "aggregation_rule": {"type": "all_required_evidence",
                           "required_plan_indexes": list(range(len(plans)))}})
    return build_registry(draft["research_id"], [{"hypothesis_id": hid, "claims": claims}],
                          version=draft["version"], frozen_at=frozen_at)


def normalize_legacy(hypothesis: Mapping, historical_status: str | None = None) -> list[dict]:
    """从旧假设派生只用于历史兼容的 Claim，不把它当成新契约证据。

    旧字段无法回答"原 claim 是否还包含机制主张、指标是否覆盖整个 claim、
    原实验是否产生合法测量输入"。因此派生结果固定为 HISTORICAL_ONLY，
    决策规则为 descriptive，不能据此给出 SUPPORTED/CONTRADICTED。
    """
    hypothesis_id = str(hypothesis["hypothesis_id"])
    endpoint = hypothesis.get("primary_endpoint") or {}
    metric = endpoint.get("metric") or next(iter(hypothesis.get("metric_candidates") or []), "balanced_accuracy")
    direction = endpoint.get("direction") or "maximize"
    return [{
        "claim_id": f"LEGACY_{hypothesis_id.upper()}_C1",
        "hypothesis_id": hypothesis_id,
        "statement": str(hypothesis.get("claim") or hypothesis.get("primary_claim")
                         or f"{hypothesis_id} 的历史假设主张（旧字段派生，仅作展示）"),
        "kind": "metric",
        "evidence_kind": "metric",
        "evidence_tier": "CONFIRMATORY",
        "decision_scope": "REGISTERED_SCIENTIFIC_CLAIM",
        "provenance": "LEGACY_DERIVED",
        "evidence_eligibility": "HISTORICAL_ONLY",
        "legacy_unstructured": True,
        "legacy_historical_status": historical_status or hypothesis.get("status"),
        "measurement_plans": [{
            "metric": metric, "role": "primary", "required_for_claim": True,
            "required_stage": "CONFIRMATION", "analysis_unit": "paired_seed",
            "input_source": "metric_value",
            "input_producer": {"operation": "metric_only", "scope": "feature_matrix_only"},
            "aggregation": "paired_improvement",
            "decision_rule": {"type": "descriptive", "metric": metric, "direction": direction},
        }],
        "aggregation_rule": {"type": "all_required_evidence", "required_plan_indexes": [0]},
    }]


def _metric_definition(hypothesis: Mapping, metric: str) -> dict | None:
    generated = hypothesis.get("generated_plan")
    metrics = generated.get("metrics") if isinstance(generated, Mapping) else None
    if isinstance(metrics, Mapping) and isinstance(metrics.get(metric), Mapping):
        return dict(metrics[metric])
    return None


def compile_scientific_claims(hypothesis: Mapping) -> list[dict]:
    """把 Planner 声明的结构化科学主张编译成 Registry Claim；未声明时返回空列表。"""
    claims = []
    for draft in hypothesis.get("scientific_claims") or []:
        metric = str(draft["metric"])
        contract = measurement_contract(metric, _metric_definition(hypothesis, metric))
        if contract is None:
            raise ContractError(
                f"科学主张 {hypothesis['hypothesis_id']}-{draft['claim_id']} 的指标 {metric} "
                "未被实验指标定义覆盖或没有可核验的测量输入契约")
        producer = dict(contract["input_producer"])
        producer["required_outputs"] = list(producer.get("required_outputs") or [])
        stage = str(draft["required_stage"])
        tier = (draft.get("evidence_tier")
                or ("CONFIRMATORY" if stage == "CONFIRMATION" else "PILOT"))
        scope = (draft.get("decision_scope")
                 or ("REGISTERED_SCIENTIFIC_CLAIM" if stage == "CONFIRMATION" else "FEASIBILITY_ONLY"))
        rule = {"metric": draft["metric"], "direction": draft["direction"]}
        if draft.get("statistical_requirement"):
            rule.update(type="significance",
                        statistical_requirement=draft["statistical_requirement"],
                        statistical_plan_ref="statistical_plan")
        elif "minimum_value" in draft:
            rule.update(type="feasibility_threshold", minimum_value=draft["minimum_value"])
        elif "minimum_effect" in draft:
            rule.update(type="confirmation_threshold", minimum_effect=draft["minimum_effect"])
        else:
            rule.update(type="descriptive")
        claims.append({
            "claim_id": f"{hypothesis['hypothesis_id']}-{draft['claim_id']}",
            "hypothesis_id": hypothesis["hypothesis_id"],
            "statement": draft["statement"], "kind": "metric", "evidence_kind": "metric",
            "evidence_tier": tier, "decision_scope": scope,
            "provenance": "PLANNER", "evidence_eligibility": "NEW_CONTRACT",
            "measurement_plans": [{
                "metric": metric, "role": draft.get("role", "primary"),
                "required_for_claim": True, "required_stage": stage,
                "analysis_unit": contract["analysis_unit"],
                "input_source": contract["input_source"],
                "input_producer": producer,
                "aggregation": contract["statistical_aggregation"], "decision_rule": rule,
            }],
            "aggregation_rule": {"type": "all_required_evidence", "required_plan_indexes": [0]},
        })
    return claims


def validate_registry(registry: Any, source: str = "claim_plan") -> None:
    """校验注册表结构与跨字段一致性（全局唯一、引用完整、索引在范围内）。"""
    validate_artifact("claim_plan", registry, source=source)
    seen: set[str] = set()
    hypothesis_ids: set[str] = set()
    for entry in registry["hypotheses"]:
        hypothesis_id = entry["hypothesis_id"]
        if hypothesis_id in hypothesis_ids:
            raise ContractError(f"{source}: 重复的 hypothesis_id {hypothesis_id}")
        hypothesis_ids.add(hypothesis_id)
        claims = {str(claim["claim_id"]): claim for claim in entry["claims"]}
        for claim in entry["claims"]:
            validate_claim(claim, source=f"{source}:{claim['claim_id']}")
            claim_id = str(claim["claim_id"])
            if claim_id in seen:
                raise ContractError(f"{source}: claim_id 必须在整个计划内唯一 · {claim_id}")
            seen.add(claim_id)
            if claim["hypothesis_id"] != hypothesis_id:
                raise ContractError(f"{source}: {claim_id} 的 hypothesis_id 与所在条目不一致")
            required = set(claim["aggregation_rule"]["required_plan_indexes"])
            if required and max(required) >= len(claim["measurement_plans"]):
                raise ContractError(f"{source}: {claim_id} 的 required_plan_indexes 越界")
            flagged = {index for index, plan in enumerate(claim["measurement_plans"])
                       if plan.get("required_for_claim")}
            if flagged != required:
                raise ContractError(
                    f"{source}: {claim_id} 的 required_for_claim 与 required_plan_indexes 不一致")
        aggregation = entry["claim_aggregation"]
        required_claims = set(aggregation["required_claim_ids"])
        optional_claims = set(aggregation.get("optional_claim_ids", []))
        if not required_claims <= set(claims):
            raise ContractError(f"{source}: {hypothesis_id} 的必要 claim 不在注册表中")
        if optional_claims & required_claims or not optional_claims <= set(claims):
            raise ContractError(f"{source}: {hypothesis_id} 的可选 claim 定义不一致")
        if aggregation["type"] == "preregistered" and not aggregation.get("preregistration_reason"):
            raise ContractError(f"{source}: {hypothesis_id} 的预登记汇总规则缺少理由")
        registered_version = entry.get("registered_version")
        if registered_version is not None:
            if not isinstance(registered_version, int) or not 1 <= registered_version <= int(registry["version"]):
                raise ContractError(
                    f"{source}: {hypothesis_id} 的首次注册版本必须在当前版本范围内")
            if "registered_sha256" not in entry:
                raise ContractError(f"{source}: {hypothesis_id} 缺少首次注册契约哈希")
        if "registered_sha256" in entry:
            if entry["registered_sha256"] != contract_sha256(entry):
                raise ContractError(
                    f"{source}: {hypothesis_id} 的首次注册契约哈希与当前主张定义不一致")


def _entry_for_hypothesis(hypothesis: Mapping, *, version: int, allow_legacy: bool = False) -> dict:
    """把 Hypothesis 草案编译成一条可冻结的 Registry 条目。"""
    hypothesis_id = hypothesis["hypothesis_id"]
    claims = list(hypothesis.get("claims") or [])
    if not claims:
        claims = compile_scientific_claims(hypothesis)
    if not claims:
        if not allow_legacy:
            raise ContractError(
                f"新研究必须为 {hypothesis_id} 登记结构化科学主张；"
                "缺少 claims 时不能自动降级为 LEGACY")
        claims = normalize_legacy(hypothesis)
    aggregation = (hypothesis.get("claim_aggregation")
                   or default_claim_aggregation(claims))
    if not aggregation.get("required_claim_ids"):
        aggregation = default_claim_aggregation(claims)
    entry = {"hypothesis_id": hypothesis_id, "claim_aggregation": aggregation, "claims": claims}
    entry["registered_version"] = int(version)
    entry["registered_sha256"] = contract_sha256(entry)
    return entry


def build_registry(research_id: str, hypotheses: Iterable[Mapping], *, version: int = 1,
                   source: str = "PLANNER", parent_sha256: str | None = None,
                   change_reason: str | None = None, results_visible_at_change: bool = False,
                   frozen_at: str | None = None, allow_legacy: bool = False) -> dict:
    """把规划草案装配成可冻结的注册表。

    新研究默认拒绝自动降级：缺少结构化主张时直接报错，只有显式允许的旧运行
    恢复路径才派生 LEGACY 条目。
    """
    entries = []
    derived = False
    for hypothesis in hypotheses:
        entry = _entry_for_hypothesis(hypothesis, version=version, allow_legacy=allow_legacy)
        aggregation = (hypothesis.get("claim_aggregation")
                       or entry.get("claim_aggregation"))
        if not aggregation.get("required_claim_ids"):
            aggregation = default_claim_aggregation(entry["claims"])
        entry["claim_aggregation"] = aggregation
        entry["registered_sha256"] = contract_sha256(entry)
        if any(claim.get("legacy_unstructured") for claim in entry["claims"]):
            derived = True
        entries.append(entry)
    registry = {
        "schema_version": 1, "research_id": research_id, "version": version,
        "frozen_at": frozen_at or now_iso(),
        "parent_sha256": parent_sha256,
        "source": "LEGACY_DERIVED" if derived else source,
        "hypotheses": entries,
    }
    if change_reason:
        registry["change_reason"] = change_reason
    if results_visible_at_change:
        registry["results_visible_at_change"] = True
    validate_registry(registry)
    return registry


def registry_sha256(registry: Mapping) -> str:
    """注册表身份；版本号与内容哈希一起写进证据回执。"""
    return digest(registry)


def registry_coverage(registry: Mapping) -> dict:
    """统计冻结注册表中结构化主张与 LEGACY 主张的覆盖比例。"""
    claims = [claim for entry in registry.get("hypotheses", []) for claim in entry.get("claims", [])]
    legacy = sum(1 for claim in claims if claim.get("legacy_unstructured"))
    total = len(claims)
    return {"version": int(registry.get("version", 1)), "source": registry.get("source"),
            "claims": total, "structured_claims": total - legacy, "legacy_claims": legacy,
            "legacy_ratio": round(legacy / total, 4) if total else 0.0}


def freeze_registry(root: Path, registry: Mapping) -> tuple[str, str]:
    """不可覆盖地写入 plan/claims.v<N>.json，返回相对路径与内容哈希。"""
    validate_registry(registry)
    filename = f"claims.v{int(registry['version'])}.json"
    path = Path(root) / REGISTRY_DIR / filename
    if path.exists():
        raise ContractError(f"Claim Registry 版本已冻结，不能覆盖 · {filename}")
    write_json_atomic(path, dict(registry))
    return path.relative_to(Path(root)).as_posix(), registry_sha256(registry)


def load_registry_versions(root: Path) -> list[tuple[int, dict]]:
    """按版本号读取全部已冻结 Registry；用于核验每个 Hypothesis 的首注册版本。"""
    directory = Path(root) / REGISTRY_DIR
    records = []
    for path in directory.glob(REGISTRY_GLOB) if directory.is_dir() else []:
        match = re.fullmatch(r"claims\.v([0-9]+)\.json", path.name)
        if match:
            records.append((int(match.group(1)), path))
    if not records:
        return []
    versions = []
    for version, path in sorted(records):
        registry = read_json(path)
        validate_registry(registry, source=path.as_posix())
        versions.append((version, registry))
    return versions


def load_registry(root: Path) -> dict | None:
    """读取最新冻结版本；有多个版本时按版本号排序。"""
    versions = load_registry_versions(root)
    return versions[-1][1] if versions else None


def hypothesis_registration(root: Path, registry: Mapping, hypothesis_id: str) -> dict:
    """确定 Hypothesis 首次进入 Registry 的版本/哈希，避免后续扩展重绑历史证据。"""
    entry = registry_entry(registry, hypothesis_id)
    if entry is None:
        raise ContractError(f"Claim Registry 缺少假设 {hypothesis_id}")
    contract_sha = contract_sha256(entry)
    recorded_sha = entry.get("registered_sha256")
    if recorded_sha is not None and recorded_sha != contract_sha:
        raise ContractError(f"{hypothesis_id} 的首次注册契约哈希与当前主张定义不一致")
    recorded = entry.get("registered_version")
    versions = load_registry_versions(root)
    by_version = {version: record for version, record in versions}
    if isinstance(recorded, int):
        if recorded in by_version:
            historical = by_version[recorded]
            historical_entry = registry_entry(historical, hypothesis_id)
            if historical_entry is None or contract_sha256(historical_entry) != contract_sha:
                raise ContractError(
                    f"{hypothesis_id} 的注册版本 v{recorded} 与当前主张契约不一致")
            return {"version": recorded, "registry_sha256": digest(historical),
                    "claim_contract_sha256": contract_sha}
        if recorded == int(registry.get("version", 1)):
            # 内存中构造的注册表（未持久化）或当前版本尚未落盘时，以当前内容身份为准。
            return {"version": recorded, "registry_sha256": digest(registry),
                    "claim_contract_sha256": contract_sha}
        raise ContractError(f"{hypothesis_id} 的首次注册版本 v{recorded} 缺少冻结文件，无法核验")
    # 历史 Registry 没有逐 Hypothesis 版本字段时，从最早的冻结版本查找同一契约。
    for version, record in versions:
        historical_entry = registry_entry(record, hypothesis_id)
        if historical_entry is not None and contract_sha256(historical_entry) == contract_sha:
            return {"version": version, "registry_sha256": digest(record),
                    "claim_contract_sha256": contract_sha}
    if not versions and int(registry.get("version", 1)) == 1:
        return {"version": 1, "registry_sha256": digest(registry),
                "claim_contract_sha256": contract_sha}
    raise ContractError(
        f"{hypothesis_id} 缺少可核验的首次注册版本；历史运行不能伪装成新契约证据")


def extend_registry(root: Path, research_id: str, hypotheses: Iterable[Mapping], *,
                    change_reason: str | None = None, source: str = "PLANNER") -> dict:
    """把已批准的新 Hypothesis 追加为下一个不可覆盖的 Registry 版本。

    只追加 Registry 中不存在的 Hypothesis；已有条目保持原样，重复调用是幂等的。
    动态新增的 Hypothesis 必须提供结构化科学主张，不继承旧研究的 LEGACY 规则。
    """
    current = load_registry(root)
    items = list(hypotheses)
    if current is None:
        registry = build_registry(research_id, items, source=source)
        freeze_registry(root, registry)
        return registry
    history = load_registry_versions(root)
    current_version = int(current.get("version", 1))
    next_version = current_version + 1
    missing: list[dict] = []
    for hypothesis in items:
        hypothesis_id = hypothesis["hypothesis_id"]
        existing = registry_entry(current, hypothesis_id)
        if existing is not None:
            if any(claim.get("legacy_unstructured") for claim in existing.get("claims", [])):
                if compile_scientific_claims(hypothesis):
                    raise ContractError(
                        f"{hypothesis_id} 已作为 LEGACY 条目冻结，不能静默升级为结构化主张")
                continue
            expected = _entry_for_hypothesis(hypothesis, version=next_version)
            if contract_sha256(existing) != contract_sha256(expected):
                raise ContractError(
                    f"{hypothesis_id} 已在 Registry 中但主张内容不一致，拒绝静默覆盖")
            continue
        if not compile_scientific_claims(hypothesis):
            raise ContractError(
                f"动态新增假设 {hypothesis_id} 缺少结构化科学主张；不能继承 LEGACY 或自动派生")
        missing.append(_entry_for_hypothesis(hypothesis, version=next_version))
    if not missing:
        return current
    entries = []
    for old in current["hypotheses"]:
        copied = dict(old)
        if "registered_version" not in copied:
            first = current_version
            for version, record in history:
                historical = registry_entry(record, old["hypothesis_id"])
                if historical is not None and contract_sha256(historical) == contract_sha256(old):
                    first = version
                    break
            copied["registered_version"] = first
            copied["registered_sha256"] = contract_sha256(old)
        entries.append(copied)
    entries.extend(missing)
    registry = {
        **{key: value for key, value in current.items() if key != "hypotheses"},
        "version": next_version, "frozen_at": now_iso(),
        "parent_sha256": digest(current), "source": current.get("source", source),
        "change_reason": change_reason or "动态批准新假设后扩展 Claim Registry",
        "results_visible_at_change": True, "hypotheses": entries,
    }
    validate_registry(registry)
    freeze_registry(root, registry)
    return registry


def ensure_frozen_registry(root: Path, research_id: str, hypotheses: Iterable[Mapping], *,
                           allow_legacy: bool = False,
                           mode: str = CLAIM_MODE_REQUIRED) -> dict | None:
    """读取已冻结注册表；缺失时按规划草案构建并冻结第一版，供协议编译复用。"""
    if mode not in CLAIM_MODES:
        raise ContractError(f"未知的 Claim Contract 模式: {mode!r}")
    if allow_legacy and mode != CLAIM_MODE_LEGACY:
        raise ContractError("allow_legacy 仅允许用于显式 LEGACY 模式")
    if mode == CLAIM_MODE_NOT_APPLICABLE:
        return None
    items = list(hypotheses)
    registry = load_registry(root)
    if registry is None:
        registry = build_registry(
            research_id, items, allow_legacy=(mode == CLAIM_MODE_LEGACY and allow_legacy))
        freeze_registry(root, registry)
    if mode == CLAIM_MODE_REQUIRED:
        for hypothesis in items:
            entry = registry_entry(registry, hypothesis["hypothesis_id"])
            if entry is None:
                raise ContractError(
                    f"REQUIRED Claim Contract 要求 {hypothesis['hypothesis_id']} "
                    "在冻结 Claim Registry 中存在必需条目")
            if any(claim.get("legacy_unstructured") for claim in entry.get("claims", [])):
                raise ContractError(
                    f"REQUIRED Claim Contract 拒绝 {hypothesis['hypothesis_id']} 的 LEGACY 自动派生条目")
    write_json_atomic(Path(root) / REGISTRY_DIR / "claim_registry_summary.json",
                      {**registry_coverage(registry), "mode": mode})
    return registry


def registry_entry(registry: Mapping | None, hypothesis_id: str) -> dict | None:
    """按假设取注册条目，供协议编译与证据判定复用。"""
    for entry in (registry or {}).get("hypotheses", []):
        if entry.get("hypothesis_id") == hypothesis_id:
            return entry
    return None


def _producer_capability_issues(claim_id: str, index: int, plan: Mapping) -> list[dict]:
    """静态检查：输入来源是否被系统支持，契约字段是否齐全；不检查当前流程。"""
    source = str(plan["input_source"])
    contract = PRODUCER_CONTRACTS[source]
    producer = plan["input_producer"]
    path = f"claims.{claim_id}.measurement_plans.{index}.input_producer"
    issues = []
    if producer["operation"] not in contract["operations"]:
        issues.append({"field": path, "reason": f"{source} 需要 {sorted(contract['operations'])} 生成器"})
    if contract.get("scopes") and producer["scope"] not in contract["scopes"]:
        issues.append({"field": path, "reason": f"{source} 的输入作用域必须是 {sorted(contract['scopes'])}"})
    minimum = contract.get("minimum_resamples")
    if minimum and int(producer.get("minimum_resamples") or 0) < minimum:
        issues.append({"field": path, "reason": f"{source} 至少需要 {minimum} 次重采样"})
    outputs = set(producer.get("required_outputs") or [])
    missing_outputs = contract["outputs"] - outputs
    if missing_outputs:
        issues.append({"field": path, "reason": f"缺少必需输出 {sorted(missing_outputs)}"})
    provenance = set(producer.get("required_provenance") or [])
    missing_provenance = contract["provenance"] - provenance
    if missing_provenance:
        issues.append({"field": path, "reason": f"缺少来源凭据 {sorted(missing_provenance)}"})
    return issues


def _producer_execution_issues(claim_id: str, index: int, plan: Mapping,
                               procedure: Mapping) -> list[dict]:
    """当前阶段执行检查：草案流程是否按合法作用域产生该输入。"""
    source = str(plan["input_source"])
    if source in {"metric_value", "predictions", "probabilities", "features", "metric_artifact"}:
        return []
    producer = plan["input_producer"]
    outputs = set(producer.get("required_outputs") or [])
    path = f"claims.{claim_id}.measurement_plans.{index}.input_producer"
    steps = [step for body in procedure.values() if isinstance(body, Mapping)
             for step in body.get("steps", []) if isinstance(step, Mapping)]
    matched = None
    for step in steps:
        blob = " ".join(str(step.get(key, "")) for key in ("operation", "method", "definition", "method_ref"))
        blob += " " + " ".join(str(item) for item in (step.get("diagnostics") or []))
        blob += " " + " ".join(str(item) for item in (step.get("additional_outputs") or []))
        aliases = {"pseudo_label_audit": ("pseudo_label_audit", "pseudo_labels", "pseudo_label_pool")}
        if (producer["operation"] in blob
                or (outputs and any(name in blob for name in outputs))
                or any(alias in blob for alias in aliases.get(source, ()))):
            matched = step
    if matched is None:
        return [{"field": path, "reason": f"草案流程没有产生 {source} 的步骤"}]
    issues = []
    inputs = set(matched.get("input") or [])
    if inputs & {"evaluation_fold", "reference_labels", "evaluation_labels"}:
        issues.append({"field": path, "reason": f"{source} 的生成步骤使用了评价折或参考标签"})
    if source == "selection_sets" and "training_fold" not in inputs:
        issues.append({"field": path, "reason": "特征选择集合必须来自训练折"})
    return issues


def _metric_contract_for(hypothesis: Mapping, spec: Mapping, metric: str) -> dict | None:
    """按当前假设或实验 Spec 的指标定义解析原始输入契约。"""
    definition = _metric_definition(hypothesis, metric)
    if definition is None:
        definition = _metric_definition(spec, metric)
    return measurement_contract(metric, definition)


def coverage_issues(hypothesis: Mapping, spec: Mapping, entry: Mapping) -> list[dict]:
    """协议编译期检查：静态能力始终检查，执行契约只对当前阶段生效。

    Confirmation 专用的测量方案不会要求 Pilot 流程产生 selection_sets；反过来，
    Pilot 阶段也不能用未声明的指标或缺失的步骤通过编译。
    """
    issues: list[dict] = []
    stage = spec.get("experiment_kind")
    declared = {spec.get("primary_metric"), *(spec.get("secondary_metrics") or [])}
    directions = spec.get("metric_directions") or {}
    procedure = spec.get("experimental_procedure") or {}
    frozen_statistics = spec.get("statistical_plan") or {}
    configured = (hypothesis.get("generated_plan") or {}).get("metrics") or {}
    universe = (set(hypothesis.get("metric_candidates") or []) | set(configured) | declared)
    for claim in entry.get("claims", []):
        claim_id = str(claim.get("claim_id"))
        if claim.get("legacy_unstructured"):
            continue
        if any("observation_id" in p for p in claim.get("measurement_plans", [])):
            issues.append({"field": f"claims.{claim_id}.measurement_plans",
                           "reason": "CAPABILITY_UNSUPPORTED · 当前 ML 评分器无法核验此科学观测"})
            continue
        if claim["evidence_kind"] != "metric":
            if claim["decision_scope"] != "EXPLORATORY_ONLY":
                issues.append({"field": f"claims.{claim_id}.decision_scope",
                               "reason": "非数值证据尚未实现自动核验，只能登记为探索性"})
            continue
        plans = claim.get("measurement_plans") or []
        if not plans:
            issues.append({"field": f"claims.{claim_id}.measurement_plans",
                           "reason": "数值主张必须登记测量方案"})
            continue
        if claim["decision_scope"] == "REGISTERED_SCIENTIFIC_CLAIM":
            if claim["evidence_tier"] != "CONFIRMATORY":
                issues.append({"field": f"claims.{claim_id}.evidence_tier",
                               "reason": "正式科学主张必须由确认性证据判定"})
            if any(plan["required_stage"] != "CONFIRMATION" for plan in plans):
                issues.append({"field": f"claims.{claim_id}.measurement_plans",
                               "reason": "正式科学主张的测量阶段必须是 CONFIRMATION"})
        elif claim["decision_scope"] == "FEASIBILITY_ONLY":
            if claim["evidence_tier"] != "PILOT":
                issues.append({"field": f"claims.{claim_id}.evidence_tier",
                               "reason": "可行性主张的证据层级必须是 PILOT"})
            if any(plan["required_stage"] != "PILOT" for plan in plans):
                issues.append({"field": f"claims.{claim_id}.measurement_plans",
                               "reason": "可行性主张必须在 Pilot 阶段完成测量"})
        for index, plan in enumerate(plans):
            path = f"claims.{claim_id}.measurement_plans.{index}"
            metric = plan["metric"]
            rule = plan["decision_rule"]
            # 第一层：静态能力与契约完整性。
            if metric not in universe:
                issues.append({"field": path, "reason": f"指标 {metric} 未在假设的指标候选中登记"})
            contract = _metric_contract_for(hypothesis, spec, metric)
            if contract is None:
                issues.append({"field": path,
                               "reason": f"指标 {metric} 没有可核验的测量输入契约"})
            else:
                if plan["input_source"] != contract["input_source"]:
                    issues.append({
                        "field": path,
                        "reason": (f"指标 {metric} 的原始输入应为 {contract['input_source']}，"
                                   f"不能声明为 {plan['input_source']}"),
                    })
                if (not contract.get("formal_claim_allowed", True)
                        and stage == "CONFIRMATION"
                        and claim["decision_scope"] == "REGISTERED_SCIENTIFIC_CLAIM"):
                    issues.append({
                        "field": path,
                        "reason": (f"指标 {metric} 缺少可独立核验的测量来源记录，"
                                   "不能用于 Confirmation 正式科学结论"),
                    })
            if rule["metric"] != metric:
                issues.append({"field": f"{path}.decision_rule.metric",
                               "reason": "判定规则的指标与测量指标不一致"})
            expected_direction = directions.get(metric) or configured.get(metric, {}).get("direction")
            if expected_direction and rule["direction"] != expected_direction:
                issues.append({"field": f"{path}.decision_rule.direction",
                               "reason": f"指标方向应为 {expected_direction}"})
            if rule["type"] in {"confirmation_threshold", "min_effect"} and "minimum_effect" not in rule:
                issues.append({"field": f"{path}.decision_rule.minimum_effect",
                               "reason": "阈值规则必须登记最小效应量"})
            if rule["type"] == "feasibility_threshold" and "minimum_value" not in rule:
                issues.append({"field": f"{path}.decision_rule.minimum_value",
                               "reason": "可行性阈值规则必须登记最低值"})
            if rule["type"] == "significance" and not rule.get("statistical_requirement"):
                issues.append({"field": f"{path}.decision_rule.statistical_requirement",
                               "reason": "显著性规则必须引用冻结统计计划"})
            if rule["type"] == "descriptive" and claim["decision_scope"] != "EXPLORATORY_ONLY":
                issues.append({"field": f"{path}.decision_rule.type",
                               "reason": "描述性规则不能判定科学主张，只能用于探索性登记"})
            issues.extend(_producer_capability_issues(claim_id, index, plan))
            # 第二层：只有当前实验阶段才检查指标声明、统计计划和流程执行。
            if plan["required_stage"] != stage:
                continue
            primary_metric = spec.get("primary_metric")
            if plan.get("role") == "primary" and primary_metric and metric != primary_metric:
                issues.append({
                    "field": path,
                    "reason": f"primary 科学主张必须由当前阶段实验主指标 {primary_metric} 测量",
                })
            if plan.get("role") == "guardrail" and primary_metric and metric == primary_metric:
                issues.append({
                    "field": path,
                    "reason": "guardrail 主张不能与实验主指标共用同一指标",
                })
            if metric not in declared:
                issues.append({"field": path,
                               "reason": f"当前阶段 {stage} 的实验没有声明指标 {metric}"})
            if rule["type"] == "significance":
                requirement = rule["statistical_requirement"]
                planned_test, planned_alternative = frozen_statistics.get("test"), frozen_statistics.get("alternative")
                if "comparisons" in frozen_statistics and spec.get("comparisons"):
                    main = next((item for item in spec["comparisons"] if item.get("role") == "primary"),
                                spec["comparisons"][0])
                    row = next((item for item in frozen_statistics["comparisons"]
                                if item["comparison_id"] == main["comparison_id"]), None)
                    if row:
                        planned_test = row["test"]
                        planned_alternative = row.get("alternative", planned_alternative)
                mismatch = (planned_test != requirement["test"]
                            or planned_alternative != requirement["alternative"]
                            or abs(float(frozen_statistics.get("alpha", 0)) - float(requirement["alpha"])) > 1e-9)
                if mismatch:
                    issues.append({"field": f"{path}.decision_rule.statistical_requirement",
                                   "reason": "显著性规则与冻结的 statistical_plan 不一致"})
            issues.extend(_producer_execution_issues(claim_id, index, plan, procedure))
        aggregation = claim["aggregation_rule"]
        if aggregation["type"] == "any_supporting_evidence" and not aggregation.get("preregistration_reason"):
            issues.append({"field": f"claims.{claim_id}.aggregation_rule",
                           "reason": "任一证据即可支持的规则必须在结果可见前登记理由"})
        required = set(aggregation["required_plan_indexes"])
        if required and max(required) >= len(plans):
            issues.append({"field": f"claims.{claim_id}.aggregation_rule",
                           "reason": "必需的测量方案索引越界"})
    return issues
