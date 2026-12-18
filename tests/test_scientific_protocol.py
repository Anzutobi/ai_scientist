"""科学审查、可执行性和数据完整性在 PLAN 与适配边界上的回归。"""
import copy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

import pytest

from scientist_core.contracts.loader import ContractError, read_json, write_json_atomic
from scientist_core.research.models import ResearchBrief
from scientist_core.research.planner import ResearchPlanner
from scientist_core.research.protocol_management import ProtocolManagement
from scientist_core.research.scientific_protocol import (DesignPending, assess_mapping, load_review,
                                                         manifest_mismatch, science_reference)


def design_fixture(question, dataset, metrics):
    """生成开放科学设计，供独立审核与真实 study 流程共用。"""
    return {"research_question": question, "design": "Compare the proposed treatment using matched observations.",
            "claims": [{"id": "effect", "statement": question}],
            "sources": [{"id": "data", "description": dataset}],
            "groups": [{"id": "A", "description": "Original measurements"},
                       {"id": "B", "description": "Transformed measurements"}],
            "measurements": [{"id": m, "name": m, "construct": "classification quality",
                              "operationalization": "Independent scoring on unseen cases",
                              "claim_refs": ["effect"]} for m in metrics],
            "procedure": ["Fit on development samples", "Measure held-out cases"],
            "analysis_plan": {"comparison": "paired differences", "minimum_effect": 0.01}}


def review_fixture(draft, executor):
    """为可执行测试返回逐项映射，供实际适配检查与冻结。"""
    return {"verdict": "APPROVED", "reason": "设计可检验原问题。", "issues": [],
            "execution_assessment": {"status": "SUPPORTED", "reason": "已登记配对比较。",
                "executor_id": executor, "claims": {"effect": "C1"},
                "sources": {"data": draft["sources"][0]["description"]},
                "groups": {"A": "baseline", "B": "candidate"},
                "measurements": {m["id"]: m["id"] for m in draft["measurements"]}}}


@pytest.mark.parametrize("design,groups", [
    ("unpaired randomized comparison", 2), ("factorial combined interventions", 4),
    ("longitudinal repeated measures", 3), ("qualitative observational study", 1),
    ("single-group descriptive study", 1)])
def test_science_review_preserves_unsupported_design(design, groups):
    """开放设计经真实版本、审稿与恢复路径保存，无法执行时零训练。"""
    with TemporaryDirectory() as temp:
        root = Path(temp)
        draft = design_fixture("How do observations change across the entire study?", "planned field notes", ["themes"])
        draft.update(design=design, groups=[{"id": str(i), "description": design} for i in range(groups)],
                     procedure=[{"interview": {"rounds": [1, 2], "coding": "independent coders"}}],
                     analysis_plan="Thematic analysis with discrepant case review", field_notes={"language": "mixed"})
        draft["measurements"][0].update(construct="observed themes", operationalization={"codebook": "v1"})
        planner = Mock()
        planner.design_scientific_protocol.return_value = {"scientific_protocol": draft}
        seen = []

        def reviewer(messages):
            payload = json.loads(messages[-1]["content"])
            seen.append(payload)
            reply = {"verdict": "APPROVED", "reason": "科学设计清楚。", "issues": []}
            if payload["protocol_review_kind"] == "scientific":
                assert "protocol-review" in messages[0]["content"]
                reply["execution_assessment"] = {"status": "UNSUPPORTED", "reason": "无编码分析执行器"}
            return reply

        brief = ResearchBrief(draft["research_question"], "field studies", {}, {})
        protocol = ProtocolManagement(root, {"run_id": "research-001"}, {"question": brief.research_question,
                                      "budget": {}, "constraints": {}}, reviewer, "fixture")
        args = planner, brief, {"hypothesis_id": "H1"}, [], []
        with pytest.raises(DesignPending) as blocked:
            protocol.scientific(*args)
        assert blocked.value.code == "CAPABILITY_UNSUPPORTED"
        record = read_json(root / blocked.value.path)
        assert record["scientific_verdict"] == "APPROVED"
        assert record["draft"]["groups"] == draft["groups"]
        claim = record["claim_registry"]["hypotheses"][0]["claims"][0]
        assert claim["measurement_plans"][0]["observation"]["operationalization"] == {"codebook": "v1"}
        assert seen[-1]["draft"]["field_notes"] == draft["field_notes"]
        assert seen[-1]["draft"]["procedure"] == draft["procedure"]
        with pytest.raises(DesignPending):
            protocol.scientific(*args)
        planner.design_scientific_protocol.assert_called_once()
        ref = science_reference(record)
        changed = copy.deepcopy(record)
        changed["draft"]["groups"].pop()
        write_json_atomic(root / ref["path"], changed)
        with pytest.raises(ContractError):
            load_review(root, "H1", ref, "research-001")


def test_planner_accepts_direct_scientific_draft_and_preserves_revision_replies():
    """模型直接返回草案对象时也能规范化为科学协议响应，并保留退修回复。"""
    draft = design_fixture("Does scaling improve KNN?", "sklearn.iris", ["accuracy"])
    draft["revision_responses"] = [
        {"issue_id": "review", "decision": "adopt", "reason": "Added the requested control."}
    ]
    seen = []

    def chat(messages):
        seen.append(messages)
        return copy.deepcopy(draft)

    planner = ResearchPlanner(chat)
    response = planner.design_scientific_protocol(
        ResearchBrief("Does scaling improve KNN?", "machine-learning", {}, {}),
        {"hypothesis_id": "H1"}, [], {"issues": [{"issue_id": "review"}]},
        identity={"protocol_id": "research-001-H1", "research_id": "research-001",
                  "hypothesis_id": "H1", "version": 1},
    )
    assert response["scientific_protocol"]["design"] == draft["design"]
    assert planner.calls == 1
    assert response["revision_responses"] == [
        {"issue_id": "review", "decision": "adopt", "reason": "Added the requested control."}
    ]
    assert '顶层字段必须是 "scientific_protocol"' in seen[0][0]["content"]


def test_planner_accepts_direct_scientific_draft_on_first_attempt():
    """模型首次只返回草案字段时也能直接进入科学协议校验。"""
    draft = design_fixture("Does scaling improve KNN?", "sklearn.iris", ["accuracy"])
    planner = ResearchPlanner(lambda _: copy.deepcopy(draft))
    response = planner.design_scientific_protocol(
        ResearchBrief("Does scaling improve KNN?", "machine-learning", {}, {}),
        {"hypothesis_id": "H1"}, [],
        identity={"protocol_id": "research-002-H1", "research_id": "research-002",
                  "hypothesis_id": "H1", "version": 1},
    )
    assert response["scientific_protocol"]["design"] == draft["design"]
    assert planner.calls == 1


def test_reviewer_cannot_drop_a_group_or_measurement():
    """即使模型声称可执行，也必须逐项落到实际清单。"""
    draft = design_fixture("Question about a combined intervention", "cohort", ["recall", "precision"])
    assessment = review_fixture(draft, "python.generated.v1")["execution_assessment"]
    supported = assess_mapping(draft, assessment, {"python.generated.v1"})
    spec = {"executor_id": "python.generated.v1", "primary_metric": "recall", "secondary_metrics": [],
            "dataset_ref": "cohort"}
    assert manifest_mismatch(spec, {"scientific_claims": [{"claim_id": "C1", "metric": "recall"}]},
                             supported, draft) == ["measurements"]
    draft["groups"].append({"id": "AB", "description": "Combined intervention"})
    assert assess_mapping(draft, assessment, {"python.generated.v1"})["status"] == "UNSUPPORTED"


def test_review_keeps_science_and_machine_findings_separate(tmp_path):
    """普通发现进入模型上下文，批准科学性也不能授权不合规的执行清单。"""
    chat = Mock(return_value={"verdict": "APPROVED", "reason": "观测能回答研究问题。", "issues": []})
    protocol = ProtocolManagement(tmp_path, {}, {}, chat, "fixture")
    finding = {"category": "execution_finding", "field": "groups", "reason": "当前执行器缺少一组",
               "action": "报告缺少的比较能力"}
    record = protocol._review("experiment", {}, {}, [], [finding], {})
    assert json.loads(chat.call_args.args[0][-1]["content"])["machine_findings"][0]["field"] == "groups"
    assert (record["scientific_verdict"], record["execution_status"], record["verdict"]) == (
        "APPROVED", "BLOCKED", "NEEDS_REVISION")
    chat.reset_mock()
    record = protocol._review("experiment", {}, {}, [], [{**finding, "category": "integrity",
                              "reason": "测试标签进入拟合"}], {})
    chat.assert_not_called()
    assert record["integrity_status"] == "BLOCKED"


def test_protocol_wide_revision_keeps_history(tmp_path):
    """多组间存在混杂、分析方法错误时，可对整个设计退修并冻结新版本。"""
    draft = design_fixture("How do cohort outcomes differ under treatments?", "field observation", ["themes"])
    draft["groups"].append({"id": "C", "description": "A third cohort"})
    second = {**draft, "analysis_plan": "Unpaired model accounting for different recruitment strata"}
    planner = Mock()
    planner.design_scientific_protocol.side_effect = [
        {"scientific_protocol": draft}, {"scientific_protocol": second, "revision_responses": [
            {"issue_id": "sampling", "decision": "adopt", "reason": "Stratify by recruitment source."}]}]
    reviewed = []

    def chat(messages):
        payload = json.loads(messages[1]["content"])
        reply = {"verdict": "APPROVED", "reason": "设计覆盖三个独立队列。", "issues": []}
        if payload["protocol_review_kind"] == "scientific":
            reviewed.append(payload)
            reply["execution_assessment"] = {"status": "UNSUPPORTED", "reason": "需要独立队列推断"}
            if len(reviewed) == 1:
                reply.update(verdict="NEEDS_REVISION", issues=[{"issue_id": "sampling",
                    "reason": "三队列入组来源不同，配对差值无法区分选择偏差。", "action": "调整抽样和分析。"}])
            else:
                reply["resolutions"] = [{"issue_id": "sampling", "reason": "已按入组来源分层。"}]
        return reply

    brief = ResearchBrief(draft["research_question"], "social science", {}, {})
    protocol = ProtocolManagement(tmp_path, {"run_id": "research-123"}, {"question": brief.research_question}, chat, "fixture")
    with pytest.raises(DesignPending):
        protocol.scientific(planner, brief, {"hypothesis_id": "H1"}, [], [])
    assert reviewed[-1]["context"]["previous_issues"][0]["issue_id"] == "sampling"
    final = read_json(tmp_path / "H1/protocols/scientific-v002.json")
    assert final["resolutions"][0]["issue_id"] == "sampling"
    assert read_json(tmp_path / "H1/protocols/scientific-v001.json")["scientific_verdict"] == "NEEDS_REVISION"
