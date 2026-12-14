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

from ..contracts.loader import (ContractError, load_schema, now_iso, read_json,
                                validate_artifact, write_json_atomic)

REGISTRY_DIR = "plan"
REGISTRY_GLOB = "claims.v*.json"
LEGACY_HISTORICAL = "LEGACY_UNSTRUCTURED"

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

# 输入来源 -> 生成器契约。名称匹配不够，还要核对作用域、重采样次数、输出与来源。
PRODUCER_CONTRACTS: dict[str, dict[str, Any]] = {
    "metric_value": {"operations": {"metric_only"}, "scopes": None,
                     "outputs": set(), "provenance": set()},
    "predictions": {"operations": {"metric_only", "training_fold_split", "probability_predictions"},
                    "scopes": None, "outputs": {"predictions"}, "provenance": set()},
    "probabilities": {"operations": {"probability_predictions"}, "scopes": None,
                      "outputs": {"probabilities"}, "provenance": set()},
    "features": {"operations": {"training_fold_split", "repeated_subsampling"}, "scopes": None,
                 "outputs": {"features"}, "provenance": set()},
    "selection_sets": {
        "operations": {"repeated_subsampling"}, "scopes": {"training_fold_only"},
        "minimum_resamples": 2,
        "outputs": {"selection_sets", "resample_ids", "source_fold_id"},
        "provenance": {"training_fold_sha256", "selection_method_hash"},
    },
    "pseudo_label_audit": {
        "operations": {"pseudo_label_pool"}, "scopes": {"training_fold_only"},
        "outputs": {"pseudo_label_audit"}, "provenance": {"training_fold_sha256"},
    },
}


def digest(value: Mapping) -> str:
    """对注册表或回执做稳定 JSON 摘要，作为版本身份。"""
    data = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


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


def compile_scientific_claims(hypothesis: Mapping) -> list[dict]:
    """把 Planner 声明的结构化科学主张编译成 Registry Claim；未声明时返回空列表。"""
    claims = []
    for draft in hypothesis.get("scientific_claims") or []:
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
                "metric": draft["metric"], "role": draft.get("role", "primary"),
                "required_for_claim": True, "required_stage": stage, "analysis_unit": "paired_seed",
                "input_source": "metric_value",
                "input_producer": {"operation": "metric_only", "scope": "feature_matrix_only"},
                "aggregation": "paired_improvement", "decision_rule": rule,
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
        claims = list(hypothesis.get("claims") or [])
        if not claims:
            claims = compile_scientific_claims(hypothesis)
        if not claims:
            if not allow_legacy:
                raise ContractError(
                    f"新研究必须为 {hypothesis['hypothesis_id']} 登记结构化科学主张；"
                    "缺少 claims 时不能自动降级为 LEGACY")
            claims = normalize_legacy(hypothesis)
            derived = True
        aggregation = (hypothesis.get("claim_aggregation")
                       or default_claim_aggregation(claims))
        if not aggregation.get("required_claim_ids"):
            aggregation = default_claim_aggregation(claims)
        entries.append({"hypothesis_id": hypothesis["hypothesis_id"],
                        "claim_aggregation": aggregation, "claims": claims})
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


def load_registry(root: Path) -> dict | None:
    """读取最新冻结版本；有多个版本时按版本号排序。"""
    directory = Path(root) / REGISTRY_DIR
    records = []
    for path in directory.glob(REGISTRY_GLOB) if directory.is_dir() else []:
        match = re.fullmatch(r"claims\.v([0-9]+)\.json", path.name)
        if match:
            records.append((int(match.group(1)), path))
    if not records:
        return None
    _, path = max(records)
    registry = read_json(path)
    validate_registry(registry, source=path.as_posix())
    return registry


def ensure_frozen_registry(root: Path, research_id: str, hypotheses: Iterable[Mapping], *,
                           allow_legacy: bool = False,
                           mode: str = CLAIM_MODE_REQUIRED) -> dict | None:
    """读取已冻结注册表；缺失时按规划草案构建并冻结第一版，供协议编译复用。"""
    if mode == CLAIM_MODE_NOT_APPLICABLE:
        return None
    registry = load_registry(root)
    if registry is None:
        registry = build_registry(research_id, hypotheses, allow_legacy=allow_legacy)
        freeze_registry(root, registry)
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
    if source == "metric_value":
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
        if producer["operation"] in blob or (outputs and any(name in blob for name in outputs)):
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
            if metric not in declared:
                issues.append({"field": path,
                               "reason": f"当前阶段 {stage} 的实验没有声明指标 {metric}"})
            if rule["type"] == "significance":
                requirement = rule["statistical_requirement"]
                mismatch = (frozen_statistics.get("test") != requirement["test"]
                            or frozen_statistics.get("alternative") != requirement["alternative"]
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
