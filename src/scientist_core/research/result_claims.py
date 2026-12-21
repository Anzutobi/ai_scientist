"""把冻结的 Claim 证据判定转换为 Writer 可引用的确定性结果主张。

本模块只读取 Claim Registry、Claim 证据快照、已核验 Dossier 与已批准 AnalysisReport，
按预登记状态生成结论事实，不重新计算统计量。LEGACY 主张不会生成结果 Claim。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping

from ..contracts.loader import ContractError, read_json, sha256_file, write_jsonl_atomic
from .claims import registry_sha256

SUPPORT_STATUSES = {"SUPPORTED", "PRELIMINARY_SUPPORT"}
CONTRADICTION_STATUSES = {"CONTRADICTED", "PRELIMINARY_CONTRADICTION"}


def _safe_path(root: Path, relative: str) -> Path:
    """结果 Claim 只允许引用研究根目录内的冻结来源。"""
    path = Path(relative)
    if path.is_absolute() or ".." in path.parts:
        raise ContractError("Result claim source path is outside the research root")
    return Path(root) / path


def load_claim_evidence(root: Path, package: Mapping) -> tuple[dict | None, dict | None]:
    """读取并核对 Writer 冻结的 Claim Registry 与证据快照。"""
    registry_ref = package.get("claim_registry")
    evidence_ref = package.get("claim_evidence")
    if not registry_ref or not evidence_ref:
        return None, None
    registry_path = _safe_path(root, registry_ref["path"])
    evidence_path = _safe_path(root, evidence_ref["path"])
    if (not registry_path.is_file() or sha256_file(registry_path) != registry_ref["sha256"]
            or not evidence_path.is_file() or sha256_file(evidence_path) != evidence_ref["sha256"]):
        raise ContractError("Result claim sources changed after the Writer input was frozen")
    registry = read_json(registry_path)
    evidence = read_json(evidence_path)
    binding = evidence.get("registry") or {}
    if (binding.get("version") != registry.get("version")
            or binding.get("sha256") != registry_sha256(registry)):
        raise ContractError("Result claim evidence is not bound to the frozen registry")
    return registry, evidence


def _fmt(value: Any) -> str:
    """统一结果数值精度，保证与 Writer 数字白名单一致。"""
    return f"{float(value):.4f}"


def _analysis_stats(analysis: Any, metric: str) -> tuple[float, float, float] | None:
    """读取已批准 AnalysisReport 的区间与 p 值，不重新计算。"""
    if not isinstance(analysis, Mapping):
        return None
    values = (analysis.get("metric_diagnostics") or {}).get("metrics") or {}
    record = values.get(metric)
    if not isinstance(record, Mapping):
        return None
    test = record.get("test") or {}
    interval = test.get("confidence_interval", test.get("ci95"))
    p_value = record.get("p_adjusted")
    if (not isinstance(interval, list) or len(interval) != 2
            or any(type(item) not in (int, float) for item in interval)
            or type(p_value) not in (int, float)):
        return None
    return float(interval[0]), float(interval[1]), float(p_value)


def _claim_type(status: str, tier: str, hypothesis_status: str | None = None) -> str:
    """把证据状态映射到 Writer Claim 类型。"""
    if status in SUPPORT_STATUSES:
        if tier == "CONFIRMATORY" and hypothesis_status in (None, "SUPPORTED"):
            return "confirmatory"
        return "descriptive"
    if status in CONTRADICTION_STATUSES:
        return "negative_result"
    return "descriptive"


def _claim_text(claim: Mapping, plan: Mapping, receipt: Mapping, analysis: Any) -> str:
    """生成只引用核验结果的结构化结论句。"""
    metric = str(plan["metric"])
    stage = str(plan["required_stage"])
    segments = []
    baseline = receipt.get("baseline_value")
    candidate = receipt.get("candidate_value")
    if type(baseline) in (int, float) and type(candidate) in (int, float):
        segments.append(f"the candidate `{metric}` was {_fmt(candidate)} versus {_fmt(baseline)} for the baseline")
    improvement = receipt.get("improvement")
    if type(improvement) in (int, float):
        segments.append(f"the paired improvement was {_fmt(improvement)}")
    stats = _analysis_stats(analysis, metric)
    if stats:
        low, high, p_value = stats
        segments.append(f"the confidence interval was [{_fmt(low)}, {_fmt(high)}] with adjusted p {_fmt(p_value)}")
    if not segments:
        return ""
    return (f"In the preregistered {stage} comparison, " + ", ".join(segments)
            + f". The preregistered claim {claim['claim_id']} was {claim['status']}.")


def build_result_claims(root: Path, package: Mapping, sources: Mapping[str, Any]) -> list[dict]:
    """从冻结证据生成确定性结果 Claim；没有结构化测量时返回空列表。"""
    registry, evidence = load_claim_evidence(Path(root), package)
    if not registry or not evidence:
        return []
    dossiers = {item["run_id"]: item for item in package.get("experiment_dossiers", [])}
    registry_claims = {
        entry["hypothesis_id"]: {claim["claim_id"]: claim for claim in entry.get("claims", [])}
        for entry in registry.get("hypotheses", [])
    }
    records = []
    for hypothesis in evidence.get("hypotheses", []):
        if hypothesis.get("status") == "LEGACY_UNSTRUCTURED":
            continue
        hypothesis_id = hypothesis.get("hypothesis_id")
        hypothesis_status = hypothesis.get("status")
        for claim in evidence.get("claims", []):
            if claim.get("hypothesis_id") != hypothesis_id or claim.get("legacy"):
                continue
            definition = registry_claims.get(hypothesis_id, {}).get(claim.get("claim_id"))
            if definition is None:
                continue
            for plan in claim.get("plans", []):
                if plan.get("status") != "MEASURED" or not plan.get("receipt"):
                    continue
                receipt = plan["receipt"]
                dossier = dossiers.get(receipt.get("run_id"))
                if dossier is None:
                    continue
                analysis_path = dossier.get("analysis_path")
                analysis = sources.get(analysis_path) if analysis_path else None
                text = _claim_text(claim, plan, receipt, analysis)
                if not text:
                    continue
                evidence_refs = [{"kind": "dossier", "ref": dossier["dossier_path"]}]
                if analysis_path:
                    evidence_refs.append({"kind": "analysis", "ref": analysis_path})
                records.append({
                    "claim_id": "claim-000",
                    "text": text,
                    "claim_type": _claim_type(str(claim["status"]), str(definition["evidence_tier"]),
                                              str(hypothesis_status or "")),
                    "supports": [hypothesis_id],
                    "evidence": evidence_refs,
                    "uncertainty": "The conclusion is limited to the preregistered metric, protocol version "
                                   "and recorded seed set.",
                    "section": "Results",
                    "scientific_claim_id": str(claim["claim_id"]),
                    "evidence_status": str(claim["status"]),
                    "required_stage": str(plan["required_stage"]),
                })
    for index, record in enumerate(records, 1):
        record["claim_id"] = f"claim-{index:03d}"
    return records


def write_result_claims(root: Path, claims: list[dict]) -> Path:
    """把确定性结果 Claim 写入独立产物，供论文与复盘引用。"""
    path = Path(root) / "paper" / "result_claims.jsonl"
    write_jsonl_atomic(path, claims)
    return path
