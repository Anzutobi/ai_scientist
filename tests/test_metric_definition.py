"""验证独立定义审核及其共享 Registry 边界。"""
from io import BytesIO
import json
from urllib.error import HTTPError

import pytest

from scientist_core.contracts.loader import ContractError, now_iso, validate_artifact
from scientist_core.research.metric_definition import METRIC_DEFINITION_REVIEW
from scientist_core.research.metric_registry import get_metric_definition, registered_metrics
from scientist_core.research.protocol_management import ProtocolManagement, digest


@pytest.fixture
def definition_case():
    """提供一个普通分类指标的发现与来源材料。"""
    quote = "The agreement rate is the mean of sample-wise equalities."
    need = {"need_id": "agreement_need", "related_claim_ids": ["C1"], "construct": "label_agreement",
            "needed_measurement": "按样本测量一致性", "why_existing_insufficient": "当前候选缺少该构念",
            "required_observations": ["样本级标签对"], "required_data_acquisition": ["保留独立参考标签"],
            "priority": "PRIMARY", "status": "OPEN"}
    proposal = {
        "related_metric_need_id": "agreement_need", "metric_id": "agreement", "version": "1.0",
        "display_name": "Agreement rate", "construct": "label_agreement", "task_types": ["classification"],
        "definition": {"type": "mathematical", "formula": "mean(label_1 == label_2)", "variables": {}},
        "direction": "maximize", "range": {"min": 0, "max": 1}, "unit": "dimensionless",
        "aggregation": "单个种子和实验臂内对样本取平均",
        "input_contract": {"pairs": {"type": "array", "semantics": "样本对齐的标签", "observed_as": "label_pairs"}},
        "data_acquisition_requirements": [
            {"observation": "label_pairs", "requirement": "保留预测和参考标签", "provenance": "独立留出折"}
        ],
        "applicability": ["样本有配对标签"], "edge_cases": ["空样本不可计算"], "limitations": [],
        "source_evidence": [{"paper_id": "PAPER", "quote": quote}],
    }
    hypothesis = {"hypothesis_id": "H1", "scientific_claims": [{"claim_id": "C1"}],
                  "metric_needs": [need], "metric_definition_proposals": [proposal],
                  "metric_gaps": [{"construct": "label_agreement"}]}
    evidence = [{"paper_id": "PAPER", "source_url": "https://example.org/metric",
                 "fields": {"metrics": [{"quote": quote, "locator": "Methods", "evidence_level": "FULLTEXT_QUOTED"}]}}]
    return hypothesis, proposal, evidence


def test_definition_review_approves_definition_without_registering_evaluator(tmp_path, monkeypatch, definition_case):
    """真实协议审查入口持久化定义，重复调用复用原有审核。"""
    monkeypatch.setenv("SCIENTIST_METRIC_REGISTRY", str(tmp_path / "registry"))
    calls = []

    def chat(messages):
        request = json.loads(messages[-1]["content"])
        calls.append(request["protocol_review_kind"])
        return {"verdict": "APPROVED", "reason": "来源与构念一致", "issues": [], "evidence_refs": []}

    protocol = ProtocolManagement(tmp_path, {}, {"question": "分类标签一致性", "constraints": {"offline": True}}, chat, "review-fixture")
    hypothesis, proposal, evidence = definition_case
    entry = {"task_type": "classification", "dataset_ref": "test"}
    record = protocol.review_metric_definition(hypothesis, proposal, evidence, entry)
    assert protocol.review_metric_definition(hypothesis, proposal, evidence, entry) == record
    assert calls == ["charter", METRIC_DEFINITION_REVIEW]
    assert record["record_sha256"] == digest({k: v for k, v in record.items() if k != "record_sha256"})
    registered = get_metric_definition("agreement", "1.0")
    assert registered["definition_status"] == "APPROVED"
    assert registered["executable_status"] == "NOT_IMPLEMENTED"
    assert registered_metrics() == {}
    assert hypothesis["metric_gaps"]


@pytest.mark.parametrize("classification, expected", [
    (True, "NEEDS_EVIDENCE"),
    (False, "NEEDS_REVISION"),
])
def test_definition_hard_gate(tmp_path, monkeypatch, definition_case, classification, expected):
    """未经证据绑定或不适用的定义无资格注册。"""
    monkeypatch.setenv("SCIENTIST_METRIC_REGISTRY", str(tmp_path / "registry"))
    calls = []

    def chat(messages):
        calls.append(json.loads(messages[-1]["content"])["protocol_review_kind"])
        return {"verdict": "APPROVED", "reason": "任务边界有效", "issues": [], "evidence_refs": []}

    protocol = ProtocolManagement(tmp_path, {}, {"question": "分类标签一致性", "constraints": {"offline": True}}, chat, "review-fixture")
    hypothesis, proposal, evidence = definition_case
    entry = {"task_type": "classification" if classification else "regression", "dataset_ref": "test"}
    record = protocol.review_metric_definition(hypothesis, proposal, [] if classification else evidence, entry)
    assert record["verdict"] == expected
    assert calls == ["charter"]
    assert get_metric_definition("agreement", "1.0") is None


def test_research_defined_requires_math_and_derivation(definition_case):
    """原创定义必须有数学公式和推导，历史文献定义保持原契约。"""
    _, proposal, _ = definition_case
    original = {**proposal, "definition_origin": "research_defined",
                "derivation": "将逐样本正确度按预声明的研究权重归一化。"}
    original.pop("source_evidence")
    validate_artifact("metric_definition_proposal", original)
    for broken in ({k: v for k, v in original.items() if k != "derivation"},
                   {**original, "source_evidence": proposal["source_evidence"]},
                   {**original, "definition": {"type": "algorithmic", "variables": {},
                                              "algorithm_description": "Return a constant."}}):
        with pytest.raises(ContractError):
            validate_artifact("metric_definition_proposal", broken)


@pytest.mark.parametrize("available", [False, True])
def test_literature_fallback_requires_downloaded_quote(tmp_path, monkeypatch, definition_case, available):
    """搜索摘要不构成证据。下载正文时保存原句，并独立审核后发布。"""
    monkeypatch.setenv("SCIENTIST_METRIC_REGISTRY", str(tmp_path / "registry"))
    hypothesis, proposal, _ = definition_case
    proposal["definition_origin"] = "literature_derived"
    proposal.pop("source_evidence")
    proposal["display_name"] = "Weighted label agreement"
    url = "https://en.wikipedia.org/wiki/Agreement"
    excerpt = "Weighted label agreement is the sum of normalized weights for pairs with equal labels."
    def indexed(url_used, deadline):
        assert "/w/api.php?" in url_used
        return [proposal["display_name"], ["Agreement"], ["this search snippet cannot be evidence"], [url]]

    class Response(BytesIO):
        status = 200
        headers = {"Content-Type": "text/html"}

    def opened(url_used, deadline, **kwargs):
        assert url_used == url
        if not available:
            raise HTTPError(url, 404, "Missing", {}, None)
        return Response(f"<article><p>{excerpt}</p></article>".encode())

    monkeypatch.setattr("scientist_core.capabilities.metric_source_search.get_dataset_metadata", indexed)
    monkeypatch.setattr("scientist_core.capabilities.metric_source_search.open_public_dataset", opened)
    calls = []

    def chat(messages):
        payload = json.loads(messages[-1]["content"])
        calls.append(payload["protocol_review_kind"])
        return {"verdict": "APPROVED", "reason": "长段公式与推导经独立核对", "issues": [], "evidence_refs": []}

    task = {"question": "分类标签一致性", "constraints": {"no_paid_apis": True},
            "budget": {"max_wall_minutes": 10, "max_cost_usd": 0}}
    protocol = ProtocolManagement(tmp_path, {"created_at": now_iso()}, task, chat, "review-fixture")
    monkeypatch.setattr(protocol, "_metric_source_candidates", lambda *args: [])
    record = protocol.review_metric_definition(hypothesis, proposal, [], {"task_type": "classification", "dataset_ref": "test"})
    assert record["verdict"] == ("APPROVED" if available else "NEEDS_EVIDENCE")
    registered = get_metric_definition("agreement", "1.0")
    if available:
        source, = registered["snapshot"]["sources"]
        assert source["source_url"] == url and source["quote"] == excerpt
        assert source["retrieval_method"] == "WIKIMEDIA_OPEN_SEARCH_PAGE"
        assert calls == ["charter", METRIC_DEFINITION_REVIEW]
    else:
        assert calls == ["charter"]
        assert registered is None
