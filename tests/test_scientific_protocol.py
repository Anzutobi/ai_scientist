"""科学审查、可执行性和数据完整性在 PLAN 与适配边界上的回归。"""
import copy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

import pytest

from scientist_core.contracts.loader import ContractError, read_json, write_json_atomic
from scientist_core.research.catalog import experiment_entry
from scientist_core.research.models import ResearchBrief
from scientist_core.research.planner import ResearchPlanner
from scientist_core.research.protocol_management import (
    MAX_SCIENTIFIC_REVISIONS, ProtocolManagement, protocol_path_value,
    scientific_inputs, scientific_review_same_inputs, unverified_revision_claims,
)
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
    baseline, candidate = {"sklearn.iris.v1": ("classification.knn", "classification.scaled_knn"),
                           "sklearn.wine.v1": ("classification.logistic", "classification.scaled_logistic")
                           }.get(executor, ("original", "transformed"))
    return {"verdict": "APPROVED", "reason": "设计可检验原问题。", "issues": [],
            "execution_assessment": {"status": "SUPPORTED", "reason": "已登记配对比较。",
                "executor_id": executor, "claims": {"effect": "C1"},
                "sources": {"data": {"role": "primary_dataset", "ref": draft["sources"][0]["description"]}},
                "groups": {"A": {"role": "baseline", "method_ref": baseline, "configuration": {}, "source_refs": ["data"]},
                           "B": {"role": "candidate", "method_ref": candidate, "configuration": {}, "source_refs": ["data"]}},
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


def test_scientific_review_accepts_protocol_source_ids():
    """审稿引用草案 sources 中的来源 ID 时不应让整份审稿回复失效。"""
    with TemporaryDirectory() as temp:
        root = Path(temp)
        draft = design_fixture("Does the transformed treatment change accuracy?",
                               "sklearn.iris", ["accuracy"])
        planner = Mock()
        planner.design_scientific_protocol.return_value = {"scientific_protocol": draft}
        review = review_fixture(draft, "sklearn.iris.v1")
        review["evidence_refs"] = ["data"]

        def reviewer(messages):
            payload = json.loads(messages[-1]["content"])
            if payload["protocol_review_kind"] == "scientific":
                return review
            return {"verdict": "APPROVED", "reason": "Charter 边界清楚。", "issues": [],
                    "evidence_refs": []}

        brief = ResearchBrief(draft["research_question"], "machine-learning", {}, {})
        protocol = ProtocolManagement(
            root, {"run_id": "research-001"},
            {"question": brief.research_question, "budget": {}, "constraints": {}},
            reviewer, "fixture",
        )
        record = protocol.scientific(
            planner, brief, {"hypothesis_id": "H1"}, [],
            [experiment_entry("sklearn.iris.v1")],
        )
        assert record["verdict"] == "APPROVED"
        assert record["evidence_refs"] == ["data"]


def test_scientific_input_identity_ignores_volatile_runtime_capacity():
    """恢复审查时不能因磁盘可用空间等运行期波动而误判科学输入改变。"""
    context = {
        "hypothesis": {"hypothesis_id": "H1", "claim": "A treatment changes accuracy."},
        "hard_constraints": {"offline": False},
        "research_question": "Does the treatment change accuracy?",
        "capabilities": {"registered_reference": [],
                         "runtime_capacity": {"cpu_cores": 32.0, "memory_gb": 31.1,
                                              "disk_free_gb": 300.53, "gpu_count": 0}},
        "resource_budget": {"max_wall_minutes": 900},
    }
    changed_capacity = copy.deepcopy(context)
    changed_capacity["capabilities"]["runtime_capacity"]["disk_free_gb"] = 299.99
    evidence = [{"paper_id": "p1", "claim": "Measured limitation."}]
    review = {"context": {**context, "design_input_sha256": scientific_inputs(context, evidence),
                          "first_version": 1, "previous_issues": [],
                          "unverified_revision_claims": [{"issue_id": "budget"}]},
              "evidence": evidence}

    assert scientific_inputs(context, evidence) == scientific_inputs(changed_capacity, evidence)
    assert scientific_review_same_inputs(review, changed_capacity, evidence)

    changed_hypothesis = copy.deepcopy(changed_capacity)
    changed_hypothesis["hypothesis"]["claim"] = "A different treatment changes accuracy."
    assert not scientific_review_same_inputs(review, changed_hypothesis, evidence)


def test_scientific_review_without_execution_assessment_uses_program_fallback(tmp_path):
    """科学裁决已批准但未附资源评估时，由程序按预算与运行环境标记，不因缺字段卡死。"""
    draft = design_fixture("Does the implementation change accuracy?", "sklearn.iris", ["accuracy"])
    draft.update(protocol_id="research-001-H1", version=1, research_id="research-001", hypothesis_id="H1")
    hypothesis = {
        "hypothesis_id": "H1",
        "generated_plan": {"compute_requirements": {
            "wall_seconds": 60, "memory_gb": 2, "disk_gb": 1, "cpu_cores": 2, "gpu": "none"}},
    }

    def reviewer(messages):
        return {"verdict": "APPROVED", "reason": "科学设计可检验。", "issues": []}

    protocol = ProtocolManagement(
        tmp_path, {"run_id": "research-001"},
        {"question": draft["research_question"], "budget": {}, "constraints": {}},
        reviewer, "fixture",
    )
    record = protocol._review(
        "scientific", draft, {}, [], [],
        {"hypothesis": hypothesis, "resource_budget": {}, "capabilities": {"registered_reference": []}},
    )
    assert record["verdict"] == "APPROVED"
    assert record["execution_status"] == "HIGH_COMPLEXITY"
    assert "程序" in record["execution_assessment"]["reason"]


def test_stale_unreviewed_scientific_draft_is_regenerated():
    """尚无任何版本化审查时，旧待审稿输入失配只重新生成，不阻塞候选。"""
    with TemporaryDirectory() as temp:
        root = Path(temp)
        draft = design_fixture("How do observations change across the study?",
                               "planned field notes", ["themes"])
        draft["measurements"][0].update(construct="observed themes",
                                        operationalization={"codebook": "v1"})
        protocols = root / "H1/protocols"
        protocols.mkdir(parents=True)
        write_json_atomic(protocols / "scientific-draft.json", {
            "version": 1, "input_sha256": "0" * 64, "hash": "0" * 64,
            "response": {"scientific_protocol": draft},
        })
        planner = Mock()
        planner.design_scientific_protocol.return_value = {"scientific_protocol": draft}

        def reviewer(messages):
            payload = json.loads(messages[-1]["content"])
            if payload["protocol_review_kind"] == "scientific":
                return {"verdict": "APPROVED", "reason": "科学设计清楚。", "issues": [],
                        "execution_assessment": {"status": "UNSUPPORTED",
                                                 "reason": "无编码分析执行器"}}
            return {"verdict": "APPROVED", "reason": "Charter 边界清楚。", "issues": [],
                    "evidence_refs": []}

        brief = ResearchBrief(draft["research_question"], "field studies", {}, {})
        protocol = ProtocolManagement(
            root, {"run_id": "research-001"},
            {"question": brief.research_question, "budget": {}, "constraints": {}},
            reviewer, "fixture",
        )
        with pytest.raises(DesignPending) as blocked:
            protocol.scientific(planner, brief, {"hypothesis_id": "H1"}, [], [])
        assert blocked.value.code == "CAPABILITY_UNSUPPORTED"
        planner.design_scientific_protocol.assert_called_once()


def test_revision_claim_checker_reports_fields_not_actually_changed():
    """Planner 声明采纳时，点路径与命名数组选择器可精确识别未变化字段。"""
    review = {
        "draft": {
            "groups": [{"id": "G3_CONFBOUND", "description": "旧说明"}],
            "procedure": {"confirmation_stage": ["旧说明"]},
            "analysis_plan": {"decision_rules": ["旧规则"]},
        },
        "issues": [{"issue_id": "budget",
                    "field": "procedure.confirmation_stage / groups[G3_CONFBOUND].description / "
                             "analysis_plan.decision_rules"}],
    }
    draft = copy.deepcopy(review["draft"])
    draft["groups"][0]["description"] = "新说明"
    findings = unverified_revision_claims(
        review, draft, {"revision_responses": [
            {"issue_id": "budget", "decision": "adopt", "reason": "已更新"}]})
    assert findings[0]["fields"] == ["procedure.confirmation_stage", "analysis_plan.decision_rules"]
    assert protocol_path_value(draft, "groups.G3_CONFBOUND.description") == "新说明"


def test_scientific_revision_reprompts_when_claimed_field_is_unchanged(tmp_path):
    """声明已采纳但字段未变时，先定向退回 Planner，不消耗新的审查版本。"""
    draft = design_fixture("Does the implementation change accuracy?", "sklearn.iris", ["accuracy"])
    draft["procedure"] = {"confirmation_stage": ["初始说明"]}
    unchanged = copy.deepcopy(draft)
    unchanged["design"] = "修改了与审稿问题无关的说明。"
    fixed = copy.deepcopy(unchanged)
    fixed["procedure"]["confirmation_stage"] = ["已经写明候选数"]
    issue = {"issue_id": "budget", "category": "statistical_design",
             "field": "procedure.confirmation_stage", "reason": "需要明确调参预算。",
             "action": "在 procedure.confirmation_stage 写明每个方法的候选数。",
             "severity": "blocking", "blocking_scope": ["PILOT", "CONFIRMATION"]}
    planner = Mock()
    planner.design_scientific_protocol.side_effect = [
        {"scientific_protocol": draft},
        {"scientific_protocol": unchanged, "revision_responses": [
            {"issue_id": "budget", "decision": "adopt",
             "reason": "已在 procedure.confirmation_stage 中写明预算。"}]},
        {"scientific_protocol": fixed, "revision_responses": [
            {"issue_id": "budget", "decision": "adopt",
             "reason": "已在 procedure.confirmation_stage 中写入每个方法的候选数和 G3 联合网格。"}]},
    ]

    def reviewer(messages):
        payload = json.loads(messages[-1]["content"])
        if payload["protocol_review_kind"] != "scientific":
            return {"verdict": "APPROVED", "reason": "Charter 边界清楚。", "issues": [],
                    "evidence_refs": []}
        if payload["draft"]["procedure"]["confirmation_stage"] != ["已经写明候选数"]:
            return {"verdict": "NEEDS_REVISION", "reason": issue["reason"], "issues": [issue]}
        return {"verdict": "APPROVED", "reason": "已明确调参预算。", "issues": [],
                "resolutions": [{"issue_id": "budget",
                                 "reason": "procedure.confirmation_stage 已写明候选数。"}],
                "execution_assessment": {
                    "status": "FEASIBLE", "reason": "CPU 可执行。",
                    "estimates": {"wall_seconds": 120, "memory_gb": 2, "disk_gb": 1,
                                  "cpu_cores": 2, "gpu": "none"}}}

    brief = ResearchBrief(draft["research_question"], "machine-learning", {}, {})
    protocol = ProtocolManagement(
        tmp_path, {"run_id": "research-001"},
        {"question": brief.research_question, "budget": {}, "constraints": {}},
        reviewer, "fixture",
    )
    record = protocol.scientific(planner, brief, {"hypothesis_id": "H1"}, [], [])
    assert record["verdict"] == "APPROVED"
    assert record["version"] == 2
    assert planner.design_scientific_protocol.call_count == 3
    third_feedback = planner.design_scientific_protocol.call_args_list[2].args[3]
    assert third_feedback["unchanged_fields"] == ["procedure.confirmation_stage"]
    assert third_feedback["unverified_revision_claims"][0]["issue_id"] == "budget"


def test_scientific_protocol_allows_four_revisions_before_pausing(tmp_path):
    """科学协议最多允许四轮实质修订，与实验协议的修订上限一致。"""
    draft = design_fixture("Does the implementation change accuracy?", "sklearn.iris", ["accuracy"])
    draft["procedure"] = {"confirmation_stage": ["说明"]}
    issue = {"issue_id": "needs-work", "category": "protocol", "field": "/",
             "reason": "仍未解决。", "action": "继续修订。", "severity": "blocking",
             "blocking_scope": ["PILOT", "CONFIRMATION"]}
    planner = Mock()
    revisions = {
        "scientific_protocol": draft,
        "revision_responses": [{"issue_id": "needs-work", "decision": "adopt",
                                "reason": "继续修改。"}],
    }
    planner.design_scientific_protocol.side_effect = [
        {"scientific_protocol": draft}, *[copy.deepcopy(revisions) for _ in range(MAX_SCIENTIFIC_REVISIONS)],
    ]

    def reviewer(messages):
        payload = json.loads(messages[-1]["content"])
        if payload["protocol_review_kind"] != "scientific":
            return {"verdict": "APPROVED", "reason": "Charter 边界清楚。", "issues": [],
                    "evidence_refs": []}
        return {"verdict": "NEEDS_REVISION", "reason": issue["reason"], "issues": [issue]}

    brief = ResearchBrief(draft["research_question"], "machine-learning", {}, {})
    protocol = ProtocolManagement(
        tmp_path, {"run_id": "research-001"},
        {"question": brief.research_question, "budget": {}, "constraints": {}},
        reviewer, "fixture",
    )
    with pytest.raises(DesignPending) as blocked:
        protocol.scientific(planner, brief, {"hypothesis_id": "H1"}, [], [])
    assert blocked.value.code == "SCIENTIFIC_REVIEW"
    assert planner.design_scientific_protocol.call_count == 1 + MAX_SCIENTIFIC_REVISIONS
    assert (tmp_path / "H1/protocols/scientific-v005.json").is_file()
    assert not (tmp_path / "H1/protocols/scientific-v006.json").exists()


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


def test_scientific_planner_prompt_names_unchanged_fields_and_explains_full_draft_edit():
    """退修时必须直接告诉 Planner 哪个字段没变，以及必须通过完整草案修改。"""
    draft = design_fixture("Does scaling improve KNN?", "sklearn.iris", ["accuracy"])
    seen = []

    def chat(messages):
        seen.append(messages[0]["content"])
        return {"scientific_protocol": draft, "revision_responses": [
            {"issue_id": "budget", "decision": "adopt",
             "reason": "已写入 procedure.confirmation_stage 的候选数。"}]}

    planner = ResearchPlanner(chat)
    feedback = {
        "issues": [{"issue_id": "budget", "field": "procedure.confirmation_stage",
                    "reason": "需要明确调参预算。", "action": "写入候选数。"}],
        "unchanged_fields": ["procedure.confirmation_stage"],
        "unverified_revision_claims": [
            {"issue_id": "budget", "fields": ["procedure.confirmation_stage"]}],
    }
    planner.design_scientific_protocol(
        ResearchBrief("Does scaling improve KNN?", "machine-learning", {}, {}),
        {"hypothesis_id": "H1"}, [], feedback,
        identity={"protocol_id": "research-001-H1", "research_id": "research-001",
                  "hypothesis_id": "H1", "version": 2},
    )
    assert "procedure.confirmation_stage" in seen[0]
    assert "没有单独的 patch" in seen[0]
    assert "完整的 scientific_protocol" in seen[0]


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
            "dataset_ref": "cohort", "generated_plan": {"dataset": {"ref": "cohort"}},
            "baseline_ref": "original", "method_ref": "transformed"}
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


def test_source_roles_group_parameters_and_assets_at_freeze():
    """核对辅助文件的实际挂载名、使用组、方法及参数；文献可以只参与科学审查。"""
    executor = "python.generated.v1"
    draft = design_fixture("How does a pretrained representation affect recall?", "cohort", ["recall"])
    assessment = review_fixture(draft, executor)["execution_assessment"]
    for key, role, ref in [("weights", "external_asset", "model.bin"), ("lexicon", "auxiliary_dataset", "terms.csv"),
                           ("paper", "reference_material", "doi:example")]:
        draft["sources"].append({"id": key, "description": ref, "role": role})
        assessment["sources"][key] = {"role": role, "ref": ref}
    assessment["sources"]["weights"]["revision"] = "v1"
    assessment["groups"]["B"].update(source_refs=["data", "weights", "lexicon", "paper"],
                                       configuration={"features": {"scale": 2}})
    approved = assess_mapping(draft, assessment, {executor})
    assert approved["status"] == "SUPPORTED"
    spec = {"executor_id": executor, "primary_metric": "recall", "secondary_metrics": [], "dataset_ref": "cohort",
            "baseline_ref": "original", "method_ref": "transformed", "generated_plan": {"dataset": {"ref": "cohort"},
                "assets": [{"name": "model.bin", "revision": "v1"}, {"name": "terms.csv"}]},
            "experimental_procedure": {"candidate": {"steps": [{"output": "features", "parameters": {"scale": 2},
                 "input": ["training_fold", "assets/model.bin", "assets/terms.csv"]}]}}}
    hypothesis = {"scientific_claims": [{"claim_id": "C1", "metric": "recall"}]}
    assert not manifest_mismatch(spec, hypothesis, approved, draft)
    altered = copy.deepcopy(spec)
    altered["generated_plan"]["assets"][0]["revision"] = "v2"
    altered["experimental_procedure"]["candidate"]["steps"][0].update(input=["training_fold"], parameters={"scale": 1})
    altered["baseline_ref"] = "other"
    assert set(manifest_mismatch(altered, hypothesis, approved, draft)) == {
        "sources.weights", "groups.A.method_ref", "groups.B.configuration", "groups.B.source_refs"}
    altered["generated_plan"]["assets"].pop()
    assert "sources.lexicon" in manifest_mismatch(altered, hypothesis, approved, draft)
    assert assess_mapping(draft, {**assessment, "executor_id": "sklearn.wine.v1"}, {"sklearn.wine.v1"})["status"] == "UNSUPPORTED"
    assessment["sources"]["lexicon"]["role"] = "primary_dataset"
    assert assess_mapping(draft, assessment, {executor})["status"] == "UNSUPPORTED"


def test_shared_metric_preserves_separate_claim_rules_and_native_parameters():
    """共享一次评分也能独立核对各条门槛，旧版审核继续按原有组别与数据绑定核验。"""
    executor = "sklearn.iris.v1"
    draft = design_fixture("Does scaling change accuracy?", "sklearn.iris", ["overall", "improvement"])
    draft["claims"].append({"id": "larger_effect", "statement": "Gain exceeds the higher threshold."})
    draft["measurements"][1]["claim_refs"] = ["larger_effect"]
    assessment = review_fixture(draft, executor)["execution_assessment"]
    assessment["groups"]["A"]["configuration"] = {"n_neighbors": 5}
    assessment.update(measurements={"overall": "accuracy", "improvement": "accuracy"},
                      claims={"effect": "C1", "larger_effect": "C2"})
    assert assess_mapping(draft, assessment, {executor})["status"] == "UNSUPPORTED"
    assessment["shared_measurement_reasons"] = {"accuracy": "Both claims use the same held-out cases and scorer."}
    assert assess_mapping(draft, assessment, {executor})["status"] == "UNSUPPORTED"
    assessment["claim_rules"] = {key: {"direction": "maximize", "minimum_effect": threshold}
                                 for key, threshold in (("effect", 0.01), ("larger_effect", 0.05))}
    approved = assess_mapping(draft, assessment, {executor})
    assert approved["status"] == "SUPPORTED"
    with_rules = copy.deepcopy(draft)
    for claim in with_rules["claims"]:
        claim["decision_rule"] = assessment["claim_rules"][claim["id"]]
    implicit = {k: v for k, v in assessment.items() if k != "claim_rules"}
    assert assess_mapping(with_rules, implicit, {executor})["claim_rules"] == approved["claim_rules"]
    changed = {**implicit, "claim_rules": {"larger_effect": {"minimum_effect": 0.01}}}
    assert assess_mapping(with_rules, changed, {executor})["status"] == "UNSUPPORTED"
    spec = {"executor_id": executor, "primary_metric": "accuracy", "secondary_metrics": [], "dataset_ref": "sklearn.iris",
            "baseline_ref": "classification.knn", "method_ref": "classification.scaled_knn"}
    hypothesis = {"scientific_claims": [{"claim_id": local, "metric": "accuracy", **assessment["claim_rules"][key]}
                                        for key, local in assessment["claims"].items()]}
    assert not manifest_mismatch(spec, hypothesis, approved, draft)
    hypothesis["scientific_claims"][1]["minimum_effect"] = 0.01
    approved["groups"]["A"]["configuration"]["n_neighbors"] = 7
    assert set(manifest_mismatch(spec, hypothesis, approved, draft)) == {"claims.C2.decision_rule", "groups.A.configuration"}


def test_frozen_legacy_mapping_keeps_its_original_bindings():
    draft = design_fixture("Does scaling change accuracy?", "sklearn.iris", ["accuracy"])
    legacy = {"status": "SUPPORTED", "executor_id": "sklearn.iris.v1", "groups": {"A": "baseline", "B": "candidate"},
              "sources": {"data": "sklearn.iris"}, "claims": {"effect": "C1"}, "measurements": {"accuracy": "accuracy"}}
    hypothesis = {"scientific_claims": [{"claim_id": "C1", "metric": "accuracy"}]}
    spec = {"executor_id": "sklearn.iris.v1", "primary_metric": "accuracy", "secondary_metrics": [], "dataset_ref": "sklearn.iris"}
    assert not manifest_mismatch(spec, hypothesis, legacy, draft)
    assert manifest_mismatch({**spec, "dataset_ref": "another"}, hypothesis, legacy, draft) == ["sources"]


def test_reviewed_mapping_controls_experiment_freeze_and_native_worker(tmp_path):
    """读取真正的科学审查版本；核对绑定、退修以及内置 Worker 的实际源码参数。"""
    from scientist_core.research.worker_agent import WorkerError, prepare_implementation, source_for
    from tests.test_research_manager import experiment, plan_fixture

    executor = "sklearn.iris.v1"
    draft = design_fixture("Does a different tree treatment improve accuracy?", "sklearn.iris", ["accuracy", "macro_f1"])
    planner = Mock()
    planner.design_scientific_protocol.return_value = {"scientific_protocol": draft}
    review = review_fixture(draft, executor)
    mapping = review["execution_assessment"]
    mapping["claims"]["effect"] = "C3"
    del mapping["groups"]["A"]["configuration"], mapping["groups"]["A"]["source_refs"]
    method = "classification.decision_tree"
    config = {"max_depth": 3}
    mapping["groups"]["B"].update(method_ref=method, configuration=config)
    calls = []

    def reviewer(messages):
        payload = json.loads(messages[-1]["content"])
        calls.append(payload)
        if payload["protocol_review_kind"] == "scientific":
            assert "shared_measurement_reasons" in messages[0]["content"]
            return review
        return {"verdict": "APPROVED", "reason": "设计可检验。", "issues": []}

    brief = ResearchBrief(draft["research_question"], "ML", {}, {})
    protocol = ProtocolManagement(tmp_path, {"run_id": "research-001"}, {"question": brief.research_question}, reviewer, "fixture")
    science = protocol.scientific(planner, brief, {"hypothesis_id": "H1"}, [], [experiment_entry(executor)])
    ref = science_reference(science)
    assert science["claim_registry"]["hypotheses"][0]["claims"][0]["claim_id"] == "H1-C3"
    hypothesis = {**plan_fixture()["hypotheses"][0], "scientific_protocol_ref": ref,
                  "scientific_claims": [{"claim_id": "C3", "metric": "accuracy"}]}
    spec = {**experiment("PILOT", [42]), "executor_id": executor, "baseline_ref": "classification.knn",
            "method_ref": method, "scientific_protocol_ref": ref}
    assert protocol.experiment(spec, hypothesis, {}, [], [], None, [])["verdict"] == "APPROVED"
    rejected = protocol.experiment({**spec, "method_ref": "classification.svc"}, hypothesis, {}, [], [], None, [])
    assert rejected["execution_status"] == "BLOCKED"
    assert calls[-1]["machine_findings"][0]["field"] == "groups.B.method_ref"
    with pytest.raises(ContractError):
        protocol.bind({"verdict": "APPROVED"}, {"verdict": "APPROVED"}, {**rejected, "verdict": "APPROVED"})
    locked = {"candidate": config}
    prepare_implementation(tmp_path, spec, locked_parameters=locked)
    actual = read_json(tmp_path / "worker_implementation.json")["arms"]["candidate"]["parameters"]["params"]
    assert actual["max_depth"] == 3
    drift = {"baseline": source_for(spec["baseline_ref"]), "candidate": source_for(method)}
    with pytest.raises(WorkerError, match="锁定的参数"):
        prepare_implementation(tmp_path, spec, frozen_sources=drift, locked_parameters=locked)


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


def test_resource_feasibility_accepts_many_groups_without_role_mapping():
    """四组和未登记方法不再因固定角色或目录缺失而被拒绝。"""
    draft = design_fixture("Does a combined augmentation improve recall?", "sklearn.iris", ["recall"])
    draft["groups"].extend([
        {"id": "C", "description": "Augmentation A"},
        {"id": "D", "description": "Combined augmentation"},
    ])
    assessment = {"status": "FEASIBLE", "reason": "四组共享同一划分，Worker 可自行实现两种增强。",
                  "estimates": {"wall_seconds": 120, "memory_gb": 2, "disk_gb": 1,
                                "cpu_cores": 2, "gpu": "none"}}
    budget = {"max_cpu_cores": 4, "max_memory_gb": 8, "max_disk_gb": 20, "max_gpu_count": 0}
    approved = assess_mapping(draft, assessment, {"python.generated.v1"}, budget=budget)
    assert approved["status"] == "FEASIBLE"
    for status in ("HIGH_COMPLEXITY", "NEEDS_ENVIRONMENT"):
        assert assess_mapping(draft, {**assessment, "status": status},
                              {"python.generated.v1"}, budget=budget)["status"] == status


def test_resource_budget_is_computed_by_program():
    """预算超限由程序按资源数字判定，复杂度判断本身不阻断。"""
    draft = design_fixture("How much memory does the experiment need?", "sklearn.iris", ["accuracy"])
    assessment = {"status": "FEASIBLE", "reason": "实现简单。",
                  "estimates": {"wall_seconds": 60, "memory_gb": 16, "disk_gb": 1,
                                "cpu_cores": 2, "gpu": "none"}}
    budget = {"max_cpu_cores": 4, "max_memory_gb": 8, "max_disk_gb": 20, "max_gpu_count": 0}
    blocked = assess_mapping(draft, assessment, {"python.generated.v1"}, budget=budget)
    assert blocked["status"] == "RESOURCE_BLOCKED"
    assert "内存" in blocked["reason"]
    within = {**assessment, "estimates": {**assessment["estimates"], "memory_gb": 4}}
    assert assess_mapping(draft, within, {"python.generated.v1"}, budget=budget)["status"] == "FEASIBLE"
    missing = {"status": "FEASIBLE", "reason": "尚未估算。"}
    assert assess_mapping(draft, missing, {"python.generated.v1"}, budget=budget)["status"] == "NEEDS_CLARIFICATION"
    downgraded = assess_mapping(draft, {**within, "status": "RESOURCE_BLOCKED"},
                                {"python.generated.v1"}, budget=budget)
    assert downgraded["status"] == "HIGH_COMPLEXITY"


def test_scientific_review_receives_complete_hypothesis_and_resource_status(tmp_path):
    """科学审查依据完整假设，无需固定执行角色映射也能生成 Claim Registry。"""
    draft = design_fixture("What is the model weight norm after training?", "sklearn.iris", ["model_weight_norm"])
    draft["groups"].append({"id": "C", "description": "Second augmentation"})
    planner = Mock()
    planner.design_scientific_protocol.return_value = {"scientific_protocol": draft}
    seen = []

    def reviewer(messages):
        payload = json.loads(messages[-1]["content"])
        seen.append(payload)
        return {"verdict": "APPROVED", "reason": "资源足以尝试四组实验。", "issues": [],
                "execution_assessment": {
                    "status": "FEASIBLE", "reason": "Worker 可生成实现并保存权重张量。",
                    "estimates": {"wall_seconds": 180, "memory_gb": 2, "disk_gb": 2,
                                  "cpu_cores": 2, "gpu": "none"}}}

    hypothesis = {
        "hypothesis_id": "H1",
        "scientific_claims": [{"claim_id": "C1", "metric": "model_weight_norm", "direction": "maximize",
                               "required_stage": "CONFIRMATION", "minimum_effect": 0.01}],
        "metric_needs": [{"need_id": "model_weight_norm_need", "construct": "模型参数规模"}],
        "metric_definition_proposals": [{"metric_id": "model_weight_norm",
                                         "data_acquisition_requirements": [{"observation": "model_parameters"}]}],
        "generated_plan": {"compute_requirements": {"wall_seconds": 180, "memory_gb": 2, "disk_gb": 2,
                                                    "cpu_cores": 2, "gpu": "none"}},
    }
    brief = ResearchBrief(draft["research_question"], "ML",
                          {"max_cpu_cores": 4, "max_memory_gb": 8, "max_disk_gb": 20, "max_gpu_count": 0}, {})
    protocol = ProtocolManagement(tmp_path, {"run_id": "research-001"},
                                  {"question": brief.research_question, "budget": {}, "constraints": {}},
                                  reviewer, "fixture")
    record = protocol.scientific(planner, brief, hypothesis, [], [])
    assert record["execution_status"] == "FEASIBLE"
    assert record["execution_assessment"]["estimates"]["memory_gb"] == 2
    assert seen[-1]["context"]["hypothesis"]["metric_definition_proposals"][0]["metric_id"] == "model_weight_norm"
    assert record["claim_registry"]["hypotheses"][0]["claims"][0]["claim_id"] == "H1-C1"
