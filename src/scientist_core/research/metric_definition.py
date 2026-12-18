
"""校验 Planner 的指标需求，以及提交给科学定义审核的材料。"""
from __future__ import annotations

import math

from ..contracts.loader import ContractError, validate_artifact

METRIC_DEFINITION_REVIEW = "METRIC_DEFINITION_REVIEW"
METRIC_IMPLEMENTATION_REVIEW = "METRIC_IMPLEMENTATION_REVIEW"


def validate_metric_discovery(hypothesis: dict) -> dict:
    """校验需求、候选定义和 Claim 之间的关联，保留未满足的需求。"""
    needs = {}
    claim_ids = {row["claim_id"] for row in hypothesis.get("scientific_claims", [])}
    for need in hypothesis.get("metric_needs", []):
        validate_artifact("metric_need", need, source="Planner MetricNeed")
        need_id = need["need_id"]
        if need_id in needs or set(need["related_claim_ids"]) - claim_ids:
            raise ContractError(f"指标需求 {need_id} 重复或引用了不存在的 Claim", field_path="metric_needs")
        needs[need_id] = need
    seen = set()
    for proposal in hypothesis.get("metric_definition_proposals", []):
        validate_artifact("metric_definition_proposal", proposal, source="Planner MetricDefinitionProposal")
        identity = (proposal["metric_id"], proposal["version"])
        need = needs.get(proposal["related_metric_need_id"])
        if identity in seen or need is None or need["construct"] != proposal["construct"]:
            raise ContractError(f"指标定义 {identity} 重复或与需求的构念不符",
                                field_path="metric_definition_proposals")
        seen.add(identity)
        limits = proposal["range"]
        if (any(value is not None and not math.isfinite(value) for value in limits.values())
                or (limits["min"] is not None and limits["max"] is not None and limits["min"] > limits["max"])):
            raise ContractError(f"指标定义 {identity} 的范围无效", field_path="metric_definition_proposals")
        observations = [row["observation"] for row in proposal["data_acquisition_requirements"]]
        semantics = [row.get("observed_as", row["observation"])
                     for row in proposal["data_acquisition_requirements"]]
        required = {row["observed_as"] for row in proposal["input_contract"].values()}
        if (len(set(observations)) != len(observations) or len(set(semantics)) != len(semantics)
                or required != set(semantics)):
            raise ContractError(f"指标定义 {identity} 的采集要求须逐一覆盖原始输入",
                                field_path="metric_definition_proposals")
    return needs


def verified_definition_sources(proposal: dict, evidence: list[dict]) -> list[dict]:
    """按全文已核实的原句建立来源，并冻结 URL 和原文位置。"""
    if proposal.get("definition_origin") == "research_defined":
        return []
    refs = proposal.get("source_evidence", [])
    if not refs:
        raise ContractError("文献指标缺少可核对的定义原文")
    sources = []
    for reference in refs:
        for row in evidence:
            if row.get("paper_id") != reference["paper_id"] or not row.get("source_url", "").startswith("https://"):
                continue
            field = next((item for item in row.get("fields", {}).get("metrics", [])
                          if item.get("evidence_level") == "FULLTEXT_QUOTED"
                          and item.get("locator") and " ".join(reference["quote"].split()) in
                          " ".join(item.get("quote", "").split())), None)
            if field:
                sources.append({**reference, "source_url": row["source_url"], "locator": field["locator"]})
                break
        else:
            raise ContractError(f"缺少 {reference['paper_id']} 的可核对指标定义原文")
    return sources


def definition_origin_supported(definition: dict) -> bool:
    """复核 Registry 中的来源模式，兼容带全文证据的历史定义。"""
    origin = definition.get("definition_origin", "literature_derived")
    sources = definition.get("sources")
    if origin == "research_defined":
        math_definition = definition.get("definition", {})
        derivation = definition.get("derivation")
        return (sources == [] and isinstance(derivation, str) and len(derivation.strip()) >= 12
                and math_definition.get("type") == "mathematical"
                and isinstance(math_definition.get("formula"), str) and bool(math_definition["formula"].strip()))
    return origin == "literature_derived" and isinstance(sources, list) and bool(sources)


def definition_snapshot(proposal: dict, sources: list[dict]) -> dict:
    """去除研究特定的需求 ID，构成可跨项目复用的科学定义。"""
    return {**{key: value for key, value in proposal.items() if key not in
               {"related_metric_need_id", "source_evidence"}}, "sources": sources}
