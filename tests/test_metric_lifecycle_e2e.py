
"""用全新的 MCC 指标穿过 Planner、审查、真实训练和 Supervisor。"""
from copy import deepcopy
import json

import pytest
from sklearn.metrics import matthews_corrcoef

from scientist_core.contracts.loader import now_iso, read_json, sha256_file, write_json_atomic, write_jsonl_atomic
from scientist_core.research.execution import SupervisorAdapter
from scientist_core.research.manager import ExperimentManager
from scientist_core.research.metric_implementation import REVIEW_DIMENSIONS
from scientist_core.research.metric_registry import approved_metric_definitions, executable_metric_bindings
from scientist_core.research.metric_workflow import MetricUnavailable, require_confirmation_metrics
from scientist_core.research.models import ResearchBrief
from scientist_core.research.planner import ResearchPlanner
from scientist_core.research.protocol_management import ProtocolManagement
from scientist_core.research.resources import GENERATED, generated_entry
from scientist_core.research.worker_container import IsolationError
from scientist_core.supervisor.registry import BUNDLED_SUPERVISOR
from tests.test_research_manager import FakePlanner, experiment, plan_fixture

METRIC = "matthews_corrcoef"
MCC_CODE = """from math import sqrt

def compute_metric(inputs):
    pairs = list(zip(inputs["true_labels"], inputs["predicted_labels"], strict=True))
    tp = sum(a == b == 1 for a, b in pairs)
    tn = sum(a == b == 0 for a, b in pairs)
    fp = sum(a == 0 and b == 1 for a, b in pairs)
    fn = sum(a == 1 and b == 0 for a, b in pairs)
    denominator = sqrt((tp + fp) * (tp + fn) * (tn + fp) * (tn + fn))
    return (tp * tn - fp * fn) / denominator if denominator else 0.0
"""


@pytest.mark.parametrize("revision", [None, "reuse", "missing", "limit", "research_defined", "long_metric_id"])
def test_new_metric_resumes_pilot_and_freezes_confirmation(tmp_path, monkeypatch, revision):
    """训练一次，等待计算，再由同一批 Pilot 产物准备正式实验。"""
    research_defined = revision == "research_defined"
    metric = "study_weighted_agreement" if research_defined else METRIC
    if revision == "long_metric_id":
        metric = "matthews_corrcoef_" + "held_out_classification_agreement_" * 9 + "score"
        revision = None
    code = (
        "def compute_metric(inputs):\n"
        "    pairs = list(zip(inputs['true_labels'], inputs['predicted_labels'], strict=True))\n"
        "    return sum((1 + a) * (a == b) for a, b in pairs) / sum(1 + a for a, b in pairs)\n"
    ) if research_defined else MCC_CODE
    root = tmp_path
    monkeypatch.setenv("SCIENTIST_METRIC_REGISTRY", str(root / "registry"))
    inputs = root / "inputs"
    inputs.mkdir()
    (inputs / "test.csv").write_text("x,y\n" + "".join(f"{i},{i % 2}\n" for i in range(60)), encoding="utf-8")
    monkeypatch.setenv("SCIENTIST_RESOURCE_ROOT", str(inputs))
    quote = "MCC is (TP TN - FP FN) divided by the geometric product of the marginal counts."
    config = {
        "task_type": "classification",
        "dataset": {"ref": "test.csv", "source": "local:test.csv", "format": "csv", "target": "y"},
        "metrics": {metric: {"recipe": "lifecycle", "definition_version": "1.0",
                             "construct": "classification_performance", "direction": "maximize"}},
    }
    plan = plan_fixture()
    candidate = plan["hypotheses"][0]
    candidate.update(
        candidate_experiment_id=GENERATED, generated_plan=config, dataset_candidates=["test.csv"],
        baseline_candidates=["constant"], method_candidates=["parity"], metric_candidates=[metric],
        scientific_claims=[{"claim_id": "C1", "metric": metric, "role": "primary", "direction": "maximize",
                            "statement": "Parity rule achieves higher held-out MCC than a constant predictor.",
                            "required_stage": "CONFIRMATION", "minimum_effect": 0.1}],
        metric_needs=[{"need_id": "mcc_need", "related_claim_ids": ["C1"], "construct": "classification_performance",
                       "needed_measurement": "四格表相关性", "why_existing_insufficient": "需要同时使用四格表的计数",
                       "required_observations": ["标签对"], "required_data_acquisition": ["独立留出真值和预测"],
                       "priority": "PRIMARY", "status": "OPEN"}],
        metric_definition_proposals=[{
            "related_metric_need_id": "mcc_need", "metric_id": metric, "version": "1.0", "display_name": "MCC",
            "construct": "classification_performance", "task_types": ["classification"],
            "definition": {"type": "mathematical", "formula": quote, "variables": {"tp": "true positives"}},
            "direction": "maximize", "range": {"min": -1, "max": 1}, "unit": "dimensionless",
            "aggregation": "按每个种子、实验臂的留出样本计算",
            "input_contract": {
                "true_labels": {"type": "array", "semantics": "留出集真值", "observed_as": "reference_values"},
                "predicted_labels": {"type": "array", "semantics": "留出集预测", "observed_as": "predicted_values"},
            },
            "data_acquisition_requirements": [
                {"observation": "reference_values", "requirement": "独立真值", "provenance": "留出折"},
                {"observation": "predicted_values", "requirement": "逐样本预测", "provenance": "同一留出折"},
            ],
            "applicability": ["二分类"], "edge_cases": ["分母为零时返回 0"], "limitations": [],
            "source_evidence": [{"paper_id": "PAPER_A", "quote": quote}],
        }],
    )
    if research_defined:
        proposal = candidate["metric_definition_proposals"][0]
        proposal.update(definition_origin="research_defined", display_name="Study-weighted agreement",
                        derivation="根据本研究的标签风险将阳性样本权重设为 2，最终按总权重归一化。")
        proposal["definition"] = {"type": "mathematical",
            "formula": "sum((1 + true) * (true == predicted)) / sum(1 + true)",
            "variables": {"true": "0/1 真实标签", "predicted": "0/1 预测标签"}}
        proposal["range"] = {"min": 0, "max": 1}
        candidate["scientific_claims"][0]["statement"] = (
            "Parity rule achieves higher held-out study-weighted agreement than a constant predictor."
        )
        proposal.pop("source_evidence")
        revision = None
    plan["hypotheses"] = [ResearchPlanner._validate_hypothesis(candidate, {"PAPER_A", "PAPER_B"},
        ResearchBrief(plan["research_question"], "demo", {}, {}, "允许 local:test.csv"), require_claims=True)]
    write_json_atomic(root / "plan/research_plan.v1.json", plan)
    write_json_atomic(root / "plan/recommendation.json", {"recommended_hypothesis_id": "H1", "reason": "MCC contract"})
    write_jsonl_atomic(root / "literature/paper_evidence.jsonl", [{
        "title": "Binary agreement", "paper_id": "PAPER_A", "source_url": "https://example.org/mcc",
        "fields": {"metrics": [{"quote": quote, "value": "MCC", "locator": "Methods",
                               "evidence_level": "FULLTEXT_QUOTED"}]},
    }])
    roles = []

    def review(messages):
        system, payload = messages[0]["content"], json.loads(messages[-1]["content"])
        if "Metric Validator" in system:
            if research_defined:
                assert payload["definition"]["definition_origin"] == "research_defined"
                assert payload["definition"]["sources"] == []
            roles.append("VALIDATOR")
            return {"verdict": "APPROVED", "issues": [], "reason": "实现符合冻结的公式和输入。",
                    "checks": {key: {"verdict": "PASS", "reason": "已比对"} for key in REVIEW_DIMENSIONS}}
        roles.append(payload["protocol_review_kind"])
        return {"verdict": "APPROVED", "issues": [], "evidence_refs": [], "reason": "协议和绑定完整。"}

    def worker(messages, **kwargs):
        if "Metric Builder" in messages[0]["content"]:
            roles.append("BUILDER")
            payload = json.loads(messages[-1]["content"])
            if revision and isolated and payload["definition"]["version"] == "1.0":
                return {"status": "NEEDS_DEFINITION_REVISION", "reason": "零分母处理不完整。"}
            return {"status": "OK", "code": code}
        arm = json.loads(messages[-1]["content"])["arm"]
        roles.append(arm)
        return {"source": "def predict(training_rows, evaluation_features, seed, assets):\n"
                          + ("    return [0 for row in evaluation_features]\n" if arm == "baseline" else
                             "    return [int(row['x']) % 2 for row in evaluation_features]\n")}

    class Planner(FakePlanner):
        """固定实验设计，其余按真实 Manager 调度和核验。"""

        def revise_metric_definition(self, hypothesis, definition, request):
            assert request["reason"] == "零分母处理不完整。"
            roles.append("definition_revision")
            if revision == "limit":
                return {}
            proposal = deepcopy(hypothesis["metric_definition_proposals"][0])
            proposal.update(version="1.1", parent_version="1.0", edge_cases=["分母零时定义分数为 0.0"])
            if revision == "missing":
                proposal["input_contract"]["features"] = {
                    "type": "array", "semantics": "留出特征", "observed_as": "evaluation_features"}
                proposal["data_acquisition_requirements"].append({
                    "observation": "evaluation_features", "provenance": "同一留出折", "requirement": "冻结实际特征"})
            return {"proposal": proposal}

        def design_pilot(self, brief, selected, research_id, catalog, identifier, kind, previous, **context):
            """只用已冻结的 MCC 指标进行单元评分。"""
            entry = generated_entry(selected)
            spec = experiment(kind, [42] if kind == "PILOT" else [42, 43, 44])
            spec.update({key: entry[key] for key in ("executor_id", "dataset_ref", "task_type", "split_ref",
                                                    "baseline_ref", "evaluator_ref", "metric_directions")})
            spec.update(experiment_id=identifier, method_ref="parity", primary_metric=metric, secondary_metrics=[],
                        generated_plan=selected["generated_plan"], pilot_feasibility="verified_paired_execution",
                        experimental_procedure={arm: {"description": method, "steps": [
                            {"operation": "fit_estimator", "method": method,
                             "input": ["training_fold"], "output": "model"},
                            {"operation": "predict", "method": "predict",
                             "input": ["evaluation_fold", "model"], "output": "predictions"},
                        ]} for arm, method in (("baseline", "constant"), ("candidate", "parity"))})
            spec["resource_budget"]["max_evaluator_calls"] = 1
            return spec

    isolated = False

    def isolated_score(definition, implementation, standard_inputs, deadline):
        """模拟系统隔离边界，检查真实适配输入并用确定性参考值完成测试。"""
        assert implementation["code"] == code
        if not isolated:
            raise IsolationError("fixture: isolated worker unavailable")
        truth, predicted = standard_inputs["true_labels"], standard_inputs["predicted_labels"]
        if research_defined:
            return sum((1 + label) for label, prediction in zip(truth, predicted, strict=True)
                       if label == prediction) / sum(1 + label for label in truth)
        return float(matthews_corrcoef(truth, predicted))

    monkeypatch.setattr("scientist_core.research.metric_workflow.run_metric_implementation", isolated_score)
    monkeypatch.setattr("scientist_core.research.metric_workflow.metric_container", lambda deadline: object())
    state = {"created_at": now_iso(), "output_layout": "by_hypothesis"}
    task = {"question": plan["research_question"], "domain": "demo", "background": "允许 local:test.csv",
            "budget": {"max_wall_minutes": 10, "max_cost_usd": 1, "max_experiment_cells": 12}, "constraints": {}}
    protocol = ProtocolManagement(root, state, task, review, "fixture")
    supervisor = SupervisorAdapter(BUNDLED_SUPERVISOR, worker_chat=worker, offline=True, trusted_generated=True)
    manager = ExperimentManager(root, state, task, Planner(), supervisor, protocol=protocol)

    assert executable_metric_bindings(metric, "1.0") == []
    pending = manager.run()
    assert pending["status"] == "COMPONENT_PAUSED", pending["termination_reason"]
    pilot_node = pending["nodes"][-1]
    assert pilot_node["status"] == "METRIC_PREPARATION_PENDING"
    assert not pilot_node.get("result")
    assert executable_metric_bindings(metric, "1.0") == []
    pilot = root / "H1/runs" / pilot_node["run_id"]
    training_hash = sha256_file(pilot / "cell-01-candidate/worker/training.json")
    fake_confirmation = {**pilot_node["spec"], "experiment_kind": "CONFIRMATION"}
    with pytest.raises(MetricUnavailable, match="IMPLEMENTATION_PENDING"):
        require_confirmation_metrics(fake_confirmation, {})

    isolated = True
    completed = manager.run()
    if revision == "limit":
        assert completed["status"] == "COMPONENT_PAUSED"
        assert roles.count("definition_revision") == 3
        assert completed["nodes"][-1]["metric_revision_request"]["version"] == "1.0"
        assert manager.run()["status"] == "COMPONENT_PAUSED"
        assert roles.count("definition_revision") == 3
        assert executable_metric_bindings(metric, "1.0") == []
        return
    assert completed["status"] == "FEASIBILITY_COMPLETE", completed["termination_reason"]
    runs = [node for node in completed["nodes"] if node.get("spec") and node["status"] == "VERIFIED"]
    if revision:
        original = next(node for node in completed["nodes"] if node.get("metric_revision_approved"))
        assert "result" not in original and original["status"] == "DRAFT_SUPERSEDED"
        revised = root / "H1/runs" / runs[0]["run_id"]
        reuse = read_json(revised / "metric_revision_inputs.json")
        assert reuse["source_run_id"] == original["run_id"]
        assert reuse["disposition"] == ("REUSED_OBSERVATIONS" if revision == "reuse" else "RETRAINED")
        assert executable_metric_bindings(metric, "1.0") == []
    assert [row["spec"]["experiment_kind"] for row in runs] == ["PILOT", "CONFIRMATION"]
    assert roles.count("baseline") == roles.count("candidate") == (2 if revision == "missing" else 1)
    assert sha256_file(pilot / "cell-01-candidate/worker/training.json") == training_hash
    ready = runs[0]["result"]["metric_bindings"]
    assert runs[1]["spec"]["metric_bindings"] == ready
    assert runs[1]["result"]["metrics"][f"candidate_{metric}"] == 1.0
    assert executable_metric_bindings(metric, "1.1" if revision else "1.0") == ready[metric]
    assert metric in {definition["metric_id"] for definition in approved_metric_definitions()}
    assert roles.index("METRIC_DEFINITION_REVIEW") < roles.index("BUILDER") < roles.index("VALIDATOR")
    assert roles.index("VALIDATOR") < roles.index("METRIC_IMPLEMENTATION_REVIEW")
    snapshot = read_json(root / "research/claim_evidence.json")
    assert snapshot["hypotheses"][0]["status"] == "SUPPORTED"
    receipt = snapshot["claims"][0]["plans"][0]["receipt"]
    assert all(row["binding"]["validation_level"] == "LLM_REVIEWED" for row in receipt["metric_observations"])


def test_lifecycle_metric_without_direct_claim_primary_is_not_hard_rejected():
    """新指标可作为另一条 Claim 的机制测量，不再强制 Claim.metric 与指标 ID 相等。"""
    plan = plan_fixture()
    candidate = plan["hypotheses"][0]
    metric = "fidelity_proxy"
    candidate.update(
        candidate_experiment_id=GENERATED,
        generated_plan={
            "task_type": "classification",
            "dataset": {"ref": "test.csv", "source": "local:test.csv", "format": "csv", "target": "y"},
            "metrics": {
                "accuracy": {"recipe": "accuracy", "direction": "maximize"},
                metric: {"recipe": "lifecycle", "definition_version": "1.0",
                         "construct": "synthetic_fidelity", "direction": "maximize"},
            },
        },
        dataset_candidates=["test.csv"], baseline_candidates=["constant"], method_candidates=["parity"],
        metric_candidates=["accuracy", metric],
        scientific_claims=[{
            "claim_id": "C1", "metric": "accuracy", "role": "primary", "direction": "maximize",
            "statement": "Parity rule improves held-out accuracy over a constant predictor.",
            "required_stage": "CONFIRMATION", "minimum_effect": 0.1,
        }],
        metric_needs=[{
            "need_id": "fidelity_need", "related_claim_ids": ["C1"], "construct": "synthetic_fidelity",
            "needed_measurement": "Synthetic sample fidelity to observed minority class.",
            "why_existing_insufficient": "Existing metrics do not measure sample fidelity.",
            "required_observations": ["fidelity scores"],
            "required_data_acquisition": ["per synthetic sample fidelity"],
            "priority": "SECONDARY", "status": "OPEN",
        }],
        metric_definition_proposals=[{
            "related_metric_need_id": "fidelity_need", "metric_id": metric, "version": "1.0",
            "display_name": "Synthetic fidelity proxy", "construct": "synthetic_fidelity",
            "task_types": ["classification"],
            "definition": {
                "type": "mathematical",
                "formula": "mean(nearest_neighbor_distance(synthetic, minority))",
                "variables": {"synthetic": "合成少数类样本", "minority": "训练折少数类样本"},
            },
            "direction": "maximize", "range": {"min": 0, "max": None}, "unit": "distance",
            "aggregation": "按实验单元对合成样本保真度取均值",
            "input_contract": {
                "fidelity_scores": {"type": "array", "semantics": "每个合成样本的保真度代理",
                                    "observed_as": "synthetic_fidelity_scores"},
            },
            "data_acquisition_requirements": [{
                "observation": "synthetic_fidelity_scores",
                "requirement": "逐样本记录合成样本到少数类锚点的距离",
                "provenance": "训练折内生成器",
            }],
            "applicability": ["合成样本过采样"], "edge_cases": ["没有合成样本时不可计算"],
            "limitations": ["仅作为保真度代理"], "definition_origin": "research_defined",
            "derivation": "使用合成样本到训练折少数类最近邻的欧氏距离均值作为分布保真度的单调代理。",
        }],
    )
    validated = ResearchPlanner._validate_hypothesis(
        candidate, {"PAPER_A", "PAPER_B"},
        ResearchBrief(plan["research_question"], "demo", {}, {}, "允许 local:test.csv"),
        require_claims=True,
    )
    assert validated["generated_plan"]["metrics"][metric]["recipe"] == "lifecycle"
