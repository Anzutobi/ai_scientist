"""Claim Evidence Evaluator：用已核验结果确定性地判定测量与主张状态。

只消费冻结的 Claim Registry、ExperimentSpec、Supervisor 核验结果与统计摘要，
不调用模型、不重算统计。Measurement Plan 状态与 Claim 状态分开存储：
前者回答"有没有完成合格测量"，后者回答"这些测量对主张说明了什么"。
"""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Mapping

from ..contracts.loader import (ContractError, now_iso, read_json, sha256_file,
                                validate_artifact, write_json_atomic)
from .claims import (CLAIM_MODE_LEGACY, CLAIM_MODE_NOT_APPLICABLE, CLAIM_MODE_REQUIRED,
                     CLAIM_MODES, LEGACY_HISTORICAL, build_registry, digest,
                     hypothesis_registration, registry_entry)
from .layout import experiment_directory

TERMINAL_HYPOTHESIS = {"CONTRADICTED", "INCONCLUSIVE", "FAILED_CONDITIONS", "UNVIABLE",
                       "INFEASIBLE_RESOURCE", "USER_TERMINATED", "DATA_BLOCKED", "PROTOCOL_BLOCKED"}
HEX64 = "0123456789abcdef"
UNEXECUTED_NODE_STATUSES = {"PLANNED", "DRAFT_SUPERSEDED", "RUNNING"}


def _is_hash(value: Any) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(char in HEX64 for char in value)


def _verified_nodes(tree: Mapping, hypothesis_id: str, stage: str | None = None) -> list[dict]:
    """只使用 Supervisor 已核验且带冻结 spec/result 的节点。"""
    nodes = []
    for node in tree.get("nodes", []):
        if (node.get("hypothesis_id") != hypothesis_id or node.get("status") != "VERIFIED"
                or not isinstance(node.get("spec"), Mapping)
                or not isinstance(node.get("result"), Mapping)):
            continue
        if stage and node["spec"].get("experiment_kind") != stage:
            continue
        nodes.append(node)
    return nodes


def _stage_nodes(tree: Mapping, hypothesis_id: str, stage: str) -> list[dict]:
    """返回该阶段所有带冻结 spec 的节点，用于区分未启动、执行失败与已核验。"""
    return [node for node in tree.get("nodes", [])
            if node.get("hypothesis_id") == hypothesis_id
            and isinstance(node.get("spec"), Mapping)
            and node["spec"].get("experiment_kind") == stage]


def _approved_statistical_analysis(root: Path, state: Mapping, node: Mapping
                                   ) -> tuple[Mapping | None, str | None, str | None, str | None]:
    """读取并复核已获 Supervisor 批准的 ErrorAnalysis 统计计划与结果。"""
    summary = node.get("error_analysis")
    if not isinstance(summary, Mapping):
        return None, None, None, "缺少确认性统计分析"
    relative = summary.get("directory")
    if (not isinstance(relative, str) or not relative
            or Path(relative).is_absolute() or ".." in Path(relative).parts):
        return None, None, None, "ErrorAnalysis 产物路径无效"
    directory = experiment_directory(root, state, node)
    folder = (directory / relative).resolve()
    if not folder.is_relative_to(directory.resolve()):
        return None, None, None, "ErrorAnalysis 产物路径越界"
    try:
        from ..supervisor.analysis_artifact_gate import read_approved_analysis

        record, _receipt = read_approved_analysis(
            folder, expected_record_sha256=summary.get("record_sha256"))
    except (ContractError, OSError, ValueError) as error:
        return None, None, None, f"确认性统计分析未通过核验 · {error}"
    if (record.get("experiment_run_id") != node.get("run_id")
            or record.get("hypothesis_id") != node.get("hypothesis_id")):
        return None, None, None, "确认性统计分析不属于当前运行"
    analysis_path = folder / "analysis.json"
    if not analysis_path.is_file():
        return None, None, None, "缺少确认性统计分析报告"
    try:
        analysis = read_json(analysis_path)
    except (OSError, ValueError) as error:
        return None, None, None, f"确认性统计分析报告无效 · {error}"
    spec = node.get("spec") if isinstance(node.get("spec"), Mapping) else {}
    if (analysis.get("run_id") != node.get("run_id")
            or analysis.get("hypothesis_id") != node.get("hypothesis_id")
            or (spec.get("experiment_id")
                and analysis.get("experiment_id") != spec.get("experiment_id"))):
        return None, None, None, "确认性统计分析报告与当前实验不一致"
    stats = analysis.get("metric_diagnostics")
    if not isinstance(stats, Mapping):
        return None, None, None, "确认性统计分析缺少指标诊断"
    return (stats, str(record.get("task_id") or analysis.get("analysis_id")),
            sha256_file(analysis_path), None)


def _finite_number(value: Any) -> bool:
    """只接受有限数值；bool 不是测量值，NaN/Inf 也不能进入回执。"""
    return type(value) in (int, float) and math.isfinite(value)


def _receipt(root: Path, state: Mapping, claim: Mapping, plan: Mapping, index: int, node: Mapping,
             registry_version: int, registry_sha: str, contract_sha: str,
             mode: str = CLAIM_MODE_REQUIRED) -> tuple[dict | None, str]:
    """构造可追溯到 Claim/协议/指标/产物/监督回执的测量回执。"""
    spec, result = node["spec"], node["result"]
    metric = str(plan["metric"])
    binding = spec.get("protocol_binding") or {}
    if binding.get("status") != "ACTIVE" or not isinstance(binding.get("version"), int):
        return None, "实验协议未绑定生效版本"
    if not _is_hash(binding.get("record_sha256")):
        return None, "协议记录缺少稳定哈希"
    claim_fields = ("claim_registry_version", "claim_registry_sha256", "claim_contract_sha256")
    present = [field for field in claim_fields if field in binding]
    if mode == CLAIM_MODE_REQUIRED and len(present) != len(claim_fields):
        return None, "REQUIRED 实验协议缺少完整 Claim Contract 绑定"
    if present:
        if len(present) != len(claim_fields):
            return None, "实验协议 Claim Contract 绑定不完整"
        if binding.get("claim_contract_sha256") != contract_sha:
            return None, "协议绑定的 Claim 契约与当前假设不一致"
        if (binding.get("claim_registry_version") != registry_version
                or binding.get("claim_registry_sha256") != registry_sha):
            return None, "协议绑定的 Claim Registry 版本与首次注册版本不一致"
    if not result.get("evaluation_ids"):
        return None, "缺少 Supervisor 评价记录"
    directory = experiment_directory(root, state, node)
    manifest_path = directory / "manifest.json"
    registration_path = directory / "evaluator_registration.json"
    if not manifest_path.is_file() or not registration_path.is_file():
        return None, "缺少监督回执或评价器登记"
    manifest = read_json(manifest_path)
    registration = read_json(registration_path)
    if manifest.get("run_id") != node.get("run_id"):
        return None, "监督回执与运行编号不一致"
    code_hash = registration.get("implementation_sha256")
    if not _is_hash(code_hash):
        return None, "评价器缺少实现哈希"
    statistical = result.get("confirmation_analysis")
    artifacts = [sha256_file(manifest_path)]
    if ref := spec.get("scientific_protocol_ref"):
        from .scientific_protocol import load_review

        try:
            load_review(root, claim["hypothesis_id"], ref, state["run_id"])
        except (ContractError, OSError, KeyError, ValueError):
            return None, "科学协议版本或审批记录无法核验"
        artifacts.append(sha256_file(root / ref["path"]))
    resources = directory / "resources" / "manifest.json"
    if resources.is_file():
        artifacts.append(sha256_file(resources))
    observations = []
    if (spec.get("generated_plan", {}).get("metrics", {}).get(metric, {}).get("recipe") == "lifecycle"):
        observations = result.get("metric_receipts", {}).get(metric) or []
        if (not observations or observations != manifest.get("metric_receipts", {}).get(metric)
                or len(observations) != len(result.get("cells", []))
                or any(row.get("calculation_status") != "SUCCESS" or not _finite_number(row.get("value"))
                       or row.get("evaluation_id") not in result["evaluation_ids"]
                       or row.get("binding", {}).get("validation_level") != "LLM_REVIEWED"
                       or row.get("binding", {}).get("definition", {}).get("sha256")
                       != spec.get("metric_definition_hashes", {}).get(metric) for row in observations)):
            return None, "指标缺少通过监督核验的完整生命周期回执"
    metrics = result.get("metrics") or {}
    rule = plan["decision_rule"]
    threshold = rule.get("minimum_effect", rule.get("minimum_value"))
    value = metrics.get(f"candidate_{metric}")
    if value is None:
        value = metrics.get(metric)
    if not _finite_number(value):
        return None, "核验结果缺少有效的指标值（不能用 0 代替缺失）"
    return {
        "claim_id": str(claim["claim_id"]),
        "claim_registry_version": registry_version,
        "claim_registry_sha256": registry_sha,
        "claim_contract_sha256": contract_sha,
        "measurement_plan_index": index,
        "metric_id": metric,
        "metric_version": registration.get("evaluator_ref"),
        "metric_code_hash": code_hash,
        **({"metric_observations": observations} if observations else {}),
        "run_id": str(node["run_id"]),
        "evaluation_ids": [str(item) for item in result["evaluation_ids"]],
        "protocol_version": int(binding["version"]),
        "protocol_sha256": str(binding["record_sha256"]),
        "supervisor_receipt_id": str(manifest.get("run_id") or node["run_id"]),
        "supervisor_receipt_sha256": storage_hash(manifest_path),
        "statistical_report_id": f"{node['run_id']}-confirmation" if statistical else None,
        "statistical_report_sha256": digest(statistical) if statistical else None,
        "input_artifact_hashes": artifacts,
        "evidence_tier": str(claim["evidence_tier"]),
        "result_visibility_at_analysis": str(node.get("result_visibility") or "UNKNOWN"),
        "metric_value": float(value),
        "baseline_value": _optional_float(metrics.get(f"baseline_{metric}")),
        "candidate_value": _optional_float(metrics.get(f"candidate_{metric}")),
        "improvement": _optional_float(metrics.get(f"improvement_{metric}")),
        "threshold": _optional_float(threshold),
        "decided_at": now_iso(),
    }, ""


def storage_hash(path: Path) -> str:
    """文件内容哈希；单独命名避免与注册表摘要混淆。"""
    return sha256_file(path)


def _optional_float(value: Any) -> float | None:
    return float(value) if _finite_number(value) else None


def _outcome(rule: Mapping, metrics: Mapping, result: Mapping,
             statistical_analysis: Mapping | None = None) -> tuple[str, str]:
    """按预登记规则给出支持/反驳/不确定；不重算统计量。"""
    kind = rule["type"]
    metric = str(rule["metric"])
    if kind == "descriptive":
        return "INCONCLUSIVE", "描述性规则不产生支持或反驳"
    if kind == "feasibility_threshold":
        value = metrics.get(f"candidate_{metric}", metrics.get(metric))
        threshold = rule.get("minimum_value")
        if not _finite_number(value) or not _finite_number(threshold):
            return "INVALID", "可行性指标或阈值缺失"
        if str(rule["direction"]) == "minimize":
            return ("SUPPORT", "") if value <= threshold else ("CONTRADICTION", "未达到可行性上限")
        return ("SUPPORT", "") if value >= threshold else ("CONTRADICTION", "未达到可行性下限")
    improvement = metrics.get(f"improvement_{metric}")
    if not _finite_number(improvement):
        return "INVALID", "缺少按方向换算的改善量"
    if kind in {"confirmation_threshold", "min_effect"}:
        threshold = rule.get("minimum_effect")
        if not _finite_number(threshold):
            return "INVALID", "阈值规则缺少最小效应量"
        if improvement >= threshold:
            return "SUPPORT", ""
        if improvement <= 0:
            return "CONTRADICTION", "改善量不高于基线"
        return "INCONCLUSIVE", "改善量为正但未达到预登记阈值"
    if kind == "significance":
        analysis = result.get("confirmation_analysis")
        if isinstance(analysis, Mapping):
            if analysis.get("meets_registered_thresholds"):
                return "SUPPORT", ""
            if improvement <= 0:
                return "CONTRADICTION", "方向与预登记假设相反"
            return "INCONCLUSIVE", "未同时满足统计显著性与效应量门槛"
        if not isinstance(statistical_analysis, Mapping):
            return "INVALID", "缺少确认性统计分析"
        plan = statistical_analysis.get("analysis_plan")
        metric_record = (statistical_analysis.get("metrics") or {}).get(metric)
        requirement = rule.get("statistical_requirement")
        if not isinstance(plan, Mapping) or not isinstance(metric_record, Mapping):
            return "INVALID", "确认性统计分析缺少该指标的检验记录"
        if not isinstance(requirement, Mapping):
            return "INVALID", "显著性规则缺少统计要求"
        if (plan.get("test") != requirement.get("test")
                or plan.get("alternative") != requirement.get("alternative")
                or abs(float(plan.get("alpha", 0)) - float(requirement.get("alpha", 0))) > 1e-9):
            return "INVALID", "确认性统计分析未按预登记检验计划执行"
        p_value = metric_record.get("p_adjusted")
        if not _finite_number(p_value):
            p_value = metric_record.get("p_value")
        if not _finite_number(p_value):
            return "INCONCLUSIVE", "统计检验未产生可用 p 值"
        threshold = rule.get("minimum_effect")
        if (improvement > 0 and float(p_value) < float(requirement["alpha"])
                and (threshold is None or improvement >= threshold)):
            return "SUPPORT", ""
        if improvement <= 0:
            return "CONTRADICTION", "方向与预登记假设相反"
        return "INCONCLUSIVE", "未达到预登记统计显著性或最小效应量门槛"
    return "INVALID", f"不支持的决策规则 {kind}"


def _plan_evidence(root: Path, state: Mapping, tree: Mapping, hypothesis: Mapping, claim: Mapping,
                   plan: Mapping, index: int, registry_version: int, registry_sha: str,
                   contract_sha: str, mode: str = CLAIM_MODE_REQUIRED) -> dict:
    """判定单个测量计划的状态并生成回执。"""
    if "observation_id" in plan:
        return {"plan_index": index, "observation_id": plan["observation_id"],
                "evidence_tier": claim["evidence_tier"], "decision_scope": claim["decision_scope"],
                "status": "NOT_EXECUTED", "status_reason": "该观测尚无独立核验的执行回执",
                "outcome": "NONE", "receipt": None}
    stage = plan["required_stage"]
    record = {"plan_index": index, "metric": plan["metric"], "required_stage": stage,
              "evidence_tier": claim["evidence_tier"], "decision_scope": claim["decision_scope"],
              "status": "PLANNED", "status_reason": "", "outcome": "NONE", "receipt": None}
    verified = [node for node in _stage_nodes(tree, hypothesis["hypothesis_id"], stage)
                if node.get("status") == "VERIFIED" and isinstance(node.get("result"), Mapping)]
    if not verified:
        # 确认阶段已经尝试但失败时，不能因为 Pilot 已核验就继续声称"等待确认"。
        attempts = [node for node in _stage_nodes(tree, hypothesis["hypothesis_id"], stage)
                    if node.get("status") not in UNEXECUTED_NODE_STATUSES]
        if attempts and attempts[-1].get("status") == "METRIC_PREPARATION_PENDING":
            record.update(status="PENDING_STAGE", status_reason=str(attempts[-1].get("error") or "等待指标准备"))
            return record
        if attempts:
            status, reason = _failed_measurement(attempts[-1])
            record.update(status=status, status_reason=reason)
            return record
        if (stage == "CONFIRMATION" and _verified_nodes(tree, hypothesis["hypothesis_id"], "PILOT")
                and hypothesis.get("status") not in TERMINAL_HYPOTHESIS):
            record.update(status="PENDING_STAGE", status_reason="已有预实验证据，等待确认实验")
        elif hypothesis.get("status") in TERMINAL_HYPOTHESIS:
            record.update(status="NOT_EXECUTED", status_reason="相关阶段结束时仍未执行该测量")
        else:
            record.update(status="PLANNED", status_reason="尚未进入该测量阶段")
        return record
    node = verified[-1]
    metrics = node["result"].get("metrics") or {}
    metric = plan["metric"]
    if metric not in metrics and f"candidate_{metric}" not in metrics:
        record.update(status="MEASUREMENT_INVALID", status_reason="核验结果缺少该指标")
        return record
    receipt, reason = _receipt(
        root, state, claim, plan, index, node, registry_version, registry_sha, contract_sha, mode)
    if receipt is None:
        record.update(status="MEASUREMENT_INVALID", status_reason=reason)
        return record
    statistical_analysis = None
    if (plan["decision_rule"]["type"] == "significance"
            and not isinstance(node["result"].get("confirmation_analysis"), Mapping)):
        statistical_analysis, report_id, report_sha, reason = _approved_statistical_analysis(
            root, state, node)
        if reason:
            record.update(status="MEASUREMENT_INVALID", status_reason=reason)
            return record
        receipt["statistical_report_id"] = report_id
        receipt["statistical_report_sha256"] = report_sha
    outcome, detail = _outcome(plan["decision_rule"], metrics, node["result"], statistical_analysis)
    if outcome == "INVALID":
        record.update(status="MEASUREMENT_INVALID", status_reason=detail)
        return record
    record.update(status="MEASURED", outcome=outcome, receipt=receipt,
                  status_reason=detail or f"测量完成 · 规则判定 {outcome}")
    return record


def _failed_measurement(node: Mapping) -> tuple[str, str]:
    """按失败类别区分"输入不合规"与"实验没有完成"。"""
    status = str(node.get("status"))
    failure = node.get("failure") if isinstance(node.get("failure"), Mapping) else {}
    reason = str(node.get("error") or node.get("status_reason") or "")
    invalid = (status in {"FAILED_POLICY", "QUARANTINED"}
               or failure.get("category") == "POLICY_BLOCKED"
               or any(marker in reason for marker in ("缺少", "缺失", "不一致", "不能复算", "无法复算")))
    if invalid:
        return "MEASUREMENT_INVALID", f"实验执行未通过输入或产物核验 · {reason or status}"
    return "NOT_EXECUTED", f"实验执行失败，未产生有效测量 · {reason or status}"


def _claim_status(claim: Mapping, plans: list[dict],
                  mode: str = CLAIM_MODE_REQUIRED) -> tuple[str, str]:
    """按 Claim 级聚合规则汇总测量结果。"""
    if mode == CLAIM_MODE_LEGACY or claim.get("legacy_unstructured"):
        return LEGACY_HISTORICAL, "旧运行派生主张，仅作历史展示，不参与新契约判定"
    required = [plans[index] for index in claim["aggregation_rule"]["required_plan_indexes"]]
    statuses = [item["status"] for item in required]
    outcomes = [item["outcome"] for item in required]
    preliminary = (claim["decision_scope"] == "FEASIBILITY_ONLY"
                   or claim["evidence_tier"] == "PILOT")
    if preliminary:
        if any(status in {"NOT_EXECUTED", "MEASUREMENT_INVALID"} for status in statuses):
            return "UNTESTED", "要求的 Pilot 测量未完成或回执无效"
        if any(status != "MEASURED" for status in statuses):
            return "PENDING", "等待 Pilot 测量"
        if any(outcome == "CONTRADICTION" for outcome in outcomes):
            return "PRELIMINARY_CONTRADICTION", "Pilot 证据与可行性主张相反"
        if all(outcome == "SUPPORT" for outcome in outcomes):
            return "PRELIMINARY_SUPPORT", "Pilot 证据支持可行性主张"
        return "INCONCLUSIVE", "Pilot 证据不足以判断"
    if any(status == "PENDING_STAGE" for status in statuses):
        return "PENDING_CONFIRMATION", "已有较低层级测量，等待确认性证据"
    if any(status == "PLANNED" for status in statuses):
        return "PENDING", "尚未进入要求的测量阶段"
    if any(status in {"NOT_EXECUTED", "MEASUREMENT_INVALID"} for status in statuses):
        return "UNTESTED", "要求的测量未执行或回执无效"
    if any(outcome == "CONTRADICTION" for outcome in outcomes):
        return "CONTRADICTED", "确认性测量按预登记规则反驳主张"
    if all(outcome == "SUPPORT" for outcome in outcomes):
        return "SUPPORTED", "确认性测量按预登记规则支持主张"
    return "INCONCLUSIVE", "确认性测量未给出明确支持或反驳"


def _hypothesis_status(entry: Mapping, statuses: Mapping[str, str]) -> tuple[str, str]:
    """假设级汇总：必要主张未检验时，整体为证据不完整，不压成支持/否定。"""
    required = list(entry["claim_aggregation"]["required_claim_ids"])
    values = [statuses.get(claim_id, "PENDING") for claim_id in required]
    if all(value == LEGACY_HISTORICAL for value in values):
        return LEGACY_HISTORICAL, "旧运行派生主张，仅作历史展示"
    if any(value in {"UNTESTED", "PENDING", "PENDING_CONFIRMATION"} for value in values):
        return "INCONCLUSIVE", "必要主张仍有未完成的测量，证据不完整"
    if any(value == "CONTRADICTED" for value in values):
        return "CONTRADICTED", "至少一条必要主张被确认性证据反驳"
    if any(value == "PRELIMINARY_CONTRADICTION" for value in values):
        return "PRELIMINARY_CONTRADICTION", "至少一条必要主张被初步证据反对"
    if all(value == "SUPPORTED" for value in values):
        return "SUPPORTED", "全部必要主张获得确认性支持"
    if all(value in {"SUPPORTED", "PRELIMINARY_SUPPORT"} for value in values):
        return "PRELIMINARY_SUPPORT", "必要主张获得初步支持"
    return "INCONCLUSIVE", "现有证据不足以支持或反驳"


def evaluate_hypothesis(root: Path, state: Mapping, tree: Mapping, hypothesis: Mapping,
                        registry: Mapping, registry_sha: str,
                        *, mode: str = CLAIM_MODE_REQUIRED) -> dict:
    """评估一个假设的 Claim 与 Measurement Plan 状态。"""
    if mode not in CLAIM_MODES:
        raise ContractError(f"未知的 Claim Contract 模式: {mode!r}")
    if mode == CLAIM_MODE_NOT_APPLICABLE:
        raise ContractError("NOT_APPLICABLE 研究不生成 Claim Evidence")
    if registry is None:
        raise ContractError("缺少冻结 Claim Registry，无法评估 Claim Evidence")
    entry = registry_entry(registry, hypothesis["hypothesis_id"])
    if entry is None:
        raise ContractError(f"Claim Registry 缺少假设 {hypothesis['hypothesis_id']}")
    if mode == CLAIM_MODE_REQUIRED and any(
            claim.get("legacy_unstructured") for claim in entry.get("claims", [])):
        raise ContractError(
            f"REQUIRED 研究不能使用 {hypothesis['hypothesis_id']} 的 LEGACY Claim 条目")
    registration = hypothesis_registration(root, registry, hypothesis["hypothesis_id"])
    version = int(registration["version"])
    registration_sha = str(registration["registry_sha256"])
    contract_sha = str(registration["claim_contract_sha256"])
    claim_records, statuses = [], {}
    for claim in entry["claims"]:
        plans = [_plan_evidence(root, state, tree, hypothesis, claim, plan, index, version,
                                registration_sha, contract_sha, mode)
                 for index, plan in enumerate(claim["measurement_plans"])]
        status, reason = _claim_status(claim, plans, mode)
        statuses[str(claim["claim_id"])] = status
        claim_records.append({
            "claim_id": str(claim["claim_id"]), "hypothesis_id": hypothesis["hypothesis_id"],
            "status": status, "status_reason": reason,
            **({"legacy": True} if claim.get("legacy_unstructured") else {}),
            "plans": plans,
        })
    overall, overall_reason = _hypothesis_status(entry, statuses)
    return {"claims": claim_records,
            "hypothesis": {"hypothesis_id": hypothesis["hypothesis_id"], "status": overall,
                           "claim_statuses": statuses, "aggregation_reason": overall_reason}}


def evaluate_tree(root: Path, state: Mapping, tree: Mapping, registry: Mapping | None,
                  *, mode: str = CLAIM_MODE_REQUIRED) -> dict | None:
    """生成全树快照；REQUIRED 必须有完整 Registry，LEGACY 仅由显式模式进入。"""
    if mode not in CLAIM_MODES:
        raise ContractError(f"未知的 Claim Contract 模式: {mode!r}")
    if mode == CLAIM_MODE_NOT_APPLICABLE:
        return None
    if mode == CLAIM_MODE_REQUIRED:
        if registry is None:
            raise ContractError("REQUIRED 研究缺少冻结 Claim Registry，无法生成 Claim Evidence")
    elif registry is None:
        registry = build_registry(tree["research_id"], tree["hypotheses"], source="LEGACY_DERIVED",
                                  allow_legacy=True)
    registry_sha = digest(registry)
    snapshot = {"schema_version": 1, "research_id": tree["research_id"], "generated_at": now_iso(),
                "registry": {"version": int(registry.get("version", 1)), "sha256": registry_sha},
                "claims": [], "hypotheses": []}
    for hypothesis in tree["hypotheses"]:
        result = evaluate_hypothesis(root, state, tree, hypothesis, registry, registry_sha, mode=mode)
        snapshot["claims"].extend(result["claims"])
        snapshot["hypotheses"].append(result["hypothesis"])
    validate_artifact("claim_evidence", snapshot)
    return snapshot


def write_snapshot(root: Path, snapshot: Mapping) -> Path:
    """写入当前快照并追加不可覆盖的历史记录，避免新分析覆盖旧证据。"""
    validate_artifact("claim_evidence", snapshot)
    path = Path(root) / "research" / "claim_evidence.json"
    write_json_atomic(path, dict(snapshot))
    history = Path(root) / "research" / "claim_evidence_history.jsonl"
    with open(history, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(snapshot, ensure_ascii=False, sort_keys=True) + "\n")
    return path
