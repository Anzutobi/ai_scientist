"""科学审查、可执行性和数据完整性在 PLAN 与适配边界上的回归。"""
import copy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

import pytest

from scientist_core.contracts.loader import ContractError, read_json, write_json_atomic
from scientist_core.research.models import ResearchBrief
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


def test_incomplete_execution_mapping_gets_one_repair(tmp_path):
    """审稿人声称 SUPPORTED 但缺少逐项映射时，补问一次完整评估。"""
    draft = design_fixture("Does the treatment change accuracy?", "sms messages", ["macro_f1"])
    planner = Mock()
    planner.design_scientific_protocol.return_value = {"scientific_protocol": draft}
    requests = []

    def reviewer(messages):
        system = messages[0]["content"]
        if "执行能力评估器" in system:
            requests.append("repair")
            return {"execution_assessment": {
                "status": "SUPPORTED", "reason": "逐项映射完成。", "executor_id": "python.generated.v1",
                "claims": {"effect": "C1"}, "sources": {"data": "sms messages"},
                "groups": {"A": "baseline", "B": "candidate"},
                "measurements": {"macro_f1": "macro_f1"},
            }}
        payload = json.loads(messages[-1]["content"])
        if payload["protocol_review_kind"] != "scientific":
            return {"verdict": "APPROVED", "reason": "边界或评价通过。", "issues": [], "evidence_refs": []}
        requests.append("review")
        return {"verdict": "APPROVED", "reason": "设计可检验。", "issues": [],
                "execution_assessment": {"status": "SUPPORTED", "reason": "可执行。"}}

    brief = ResearchBrief(draft["research_question"], "ML", {}, {})
    protocol = ProtocolManagement(tmp_path, {"run_id": "research-123"},
                                  {"question": brief.research_question, "budget": {}, "constraints": {}},
                                  reviewer, "fixture")
    record = protocol.scientific(planner, brief, {"hypothesis_id": "H1"}, [], [])
    assert (record["verdict"], record["execution_status"]) == ("APPROVED", "SUPPORTED")
    assert requests == ["review", "repair"]
    assert record["execution_assessment"]["groups"] == {"A": "baseline", "B": "candidate"}


def test_scientific_human_feedback_revises_and_resumes(tmp_path):
    """科学协议人工复核表单写出绑定版本的反馈，并在读回后生成下一版。"""
    from scientist_core.contracts.loader import now_iso
    from scientist_core.research.human_review import load_review_form, save_review_form, submit_review_form

    draft = design_fixture("How does the treatment change held-out accuracy?", "sms messages", ["macro_f1"])
    planner = Mock()
    planner.design_scientific_protocol.side_effect = [
        {"scientific_protocol": draft},
        {"scientific_protocol_patch": {"procedure": [
            "Fit on development samples", "Measure held-out cases", "保留配对流程"]},
         "revision_responses": [{"issue_id": "design_issue", "decision": "adopt",
                                 "reason": "按研究者意见补充配对流程。"}]},
    ]
    scientific_requests = []

    def reviewer(messages):
        payload = json.loads(messages[-1]["content"])
        if payload["protocol_review_kind"] != "scientific":
            return {"verdict": "APPROVED", "reason": "边界或评价通过。", "issues": [], "evidence_refs": []}
        scientific_requests.append(payload)
        if len(scientific_requests) == 1:
            return {
                "verdict": "HUMAN_REVIEW_REQUIRED", "reason": "步骤需研究者确认。",
                "issues": [{"issue_id": "design_issue", "category": "design", "field": "procedure",
                            "reason": "步骤未明确配对流程。", "action": "补充配对流程说明。",
                            "severity": "blocking", "blocking_scope": ["PILOT", "CONFIRMATION"],
                            "human_input": {"question": "确认保留哪种配对流程？", "description": "决定训练与评估步骤。",
                                            "required": True}}],
                "execution_assessment": {"status": "UNSUPPORTED", "reason": "步骤尚无法映射。"},
            }
        assert payload["context"]["scientific_human_feedback"]["answers"]["design_issue"]["value"] == "保留配对流程"
        return {
            "verdict": "APPROVED", "reason": "已落实研究者要求。", "issues": [],
            "resolutions": [{"issue_id": "design_issue", "reason": "已写入研究者指定的配对流程。"}],
            "execution_assessment": {
                "status": "SUPPORTED", "reason": "可执行。", "executor_id": "python.generated.v1",
                "claims": {"effect": "C1"}, "sources": {"data": "sms messages"},
                "groups": {"A": "baseline", "B": "candidate"},
                "measurements": {"macro_f1": "macro_f1"},
            },
        }

    brief = ResearchBrief(draft["research_question"], "ML", {}, {})
    protocol = ProtocolManagement(tmp_path, {"run_id": "research-123"},
                                  {"question": brief.research_question, "budget": {}, "constraints": {}},
                                  reviewer, "fixture")
    with pytest.raises(DesignPending) as blocked:
        protocol.scientific(planner, brief, {"hypothesis_id": "H1"}, [], [])
    assert blocked.value.code == "SCIENTIFIC_REVIEW"
    record = read_json(tmp_path / blocked.value.path)
    assert record["kind"] == "scientific"
    assert blocked.value.review["path"] == record["path"]

    tree = {
        "schema_version": 1, "research_id": "research-123",
        "research_question": draft["research_question"], "status": "WAITING_HUMAN",
        "current_hypothesis_id": None,
        "hypotheses": [{"hypothesis_id": "H1", "claim": draft["research_question"], "status": "BLOCKED_PROTOCOL",
                        "protocol_review": {
                            "reason": "SCIENTIFIC_REVIEW · " + record["reason"],
                            "verdict": "HUMAN_REVIEW_REQUIRED", "path": record["path"],
                            "return_status": "QUEUED", "kind": "scientific", "needs_manual_resolution": True,
                            "issues": record["issues"], "last_review_version": record["version"]}}],
        "nodes": [], "events": [], "budget": {"limits": {}, "cells_used": 0},
        "pending_protocol_review": {"hypothesis_ids": ["H1"], "reason": "候选 H1 待人工复核"},
        "updated_at": now_iso(),
    }
    write_json_atomic(tmp_path / "research/tree.json", tree)
    tree, form = load_review_form(tmp_path)
    candidate = form["candidates"][0]
    assert candidate["kind"] == "scientific"
    assert candidate["review_path"] == record["path"]
    questions = {row["issue_id"] for row in candidate["questions"]}
    assert {"design_issue", "execution_mapping"} <= questions
    form["answers"]["H1"] = {"decision": "continue", "fields": {
        issue_id: {"value": "保留配对流程", "source": "user"} for issue_id in questions}}
    save_review_form(tmp_path, tree)
    resumed = submit_review_form(tmp_path)
    assert resumed["status"] == "RESEARCHING"
    assert resumed["hypotheses"][0]["status"] == "QUEUED"
    assert "pending_protocol_review" not in resumed
    feedback = read_json(tmp_path / "H1/protocols/scientific-feedback-v001.json")
    assert feedback["record_sha256"] == record["record_sha256"]
    assert feedback["answers"]["design_issue"]["value"] == "保留配对流程"

    approved = protocol.scientific(planner, brief, {"hypothesis_id": "H1"}, [], [])
    assert (approved["verdict"], approved["execution_status"]) == ("APPROVED", "SUPPORTED")
    assert planner.design_scientific_protocol.call_count == 2
    assert read_json(tmp_path / approved["path"])["draft"]["procedure"][-1] == "保留配对流程"
    assert scientific_requests[-1]["context"]["scientific_human_feedback"]["feedback"].startswith("研究者人工复核意见")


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
