"""数据约束歧义的人工确认与恢复测试。"""
from pathlib import Path

import pytest

from scientist_core.contracts.loader import ContractError, read_json, write_json_atomic
from scientist_core.research.dataset_clarification import (
    answer_from_text, apply_dataset_answer, clarification_for_fallback, load_clarification,
)
from scientist_core.research.models import ResearchBrief
from scientist_core.stages.research_plan import _innovation_plan


def _write_run(root: Path) -> None:
    ideas = []
    sources = {}
    for index in range(1, 4):
        identifier = f"H{index}"
        ideas.append({
            "idea_id": identifier,
            "hypothesis": {"hypothesis_id": identifier, "candidate_experiment_id": "python.generated.v1",
                           "feasibility": {"score": 0, "reason": "未找到可选数据源 · AMBIGUOUS"}},
            "statement": "A sufficiently long test statement.",
            "proposed_method": ["candidate"],
            "expected_benefit": "A sufficiently long benefit.",
            "related_works": [],
            "novelty_score": 0.5,
            "feasibility_score": 0.8,
            "status": "SOURCE_SEARCHED",
            "revision_count": 0,
            "novelty_reviews": [],
            "dataset_sources": [],
            "data_sources_found": 0,
            "feasibility": {"decision": "FEASIBLE", "score": 0.8, "reason": "CPU sufficient",
                            "expected_cost": {"wall_minutes": 10, "api_cost_usd": 0.0}},
            "selected_dataset_source_id": None,
        })
        sources[identifier] = {
            "request": {"requested_ref": "sklearn.breast_cancer",
                        "requested_source": "builtin:sklearn.breast_cancer",
                        "constraint_status": "AMBIGUOUS", "identities": [], "preferences": []},
            "reason": "AMBIGUOUS：作用域不明确：无法可靠确定数据约束的作用域",
            "candidates": [],
        }
    write_json_atomic(root / "plan/innovation_discovery.json", {
        "schema_version": 1, "research_id": "research-clarify", "source_sha256": "a" * 64,
        "phase": "KNOWLEDGE_FALLBACK", "ideas": ideas,
        "fallback_reason": "可行创意均没有可访问且符合预算的数据源",
    })
    write_json_atomic(root / "plan/dataset_sources.json", sources)
    write_json_atomic(root / "plan/dataset_constraints.json", {
        "version": 1, "task_sha256": "b" * 64,
        "rules": [{"kind": "ambiguity", "value": "无法可靠确定数据约束的作用域",
                   "evidence": "复杂任务原文"}],
        "parser": "DETERMINISTIC_FALLBACK", "parser_error": "ValueError: 复杂作用域",
        "offline": False, "no_paid_apis": False,
    })


def test_pending_ambiguity_pauses_and_confirmation_resumes_discovery(tmp_path):
    """歧义回退时生成确认问题；用户确认后只回退到数据源发现。"""
    _write_run(tmp_path)
    clarification = clarification_for_fallback(tmp_path, "可行创意均没有可访问且符合预算的数据源")
    assert clarification["status"] == "PENDING"
    assert clarification["recommended"]["source"] == "builtin:sklearn.breast_cancer"
    assert clarification["recommended"]["ref"] == "sklearn.breast_cancer"
    assert "是否允许使用" in clarification["question"]
    assert load_clarification(tmp_path)["status"] == "PENDING"

    result = apply_dataset_answer(tmp_path, {"decision": "confirm"})
    assert result["status"] == "CONFIRMED"
    snapshot = read_json(tmp_path / "plan/dataset_constraints.json")
    assert snapshot["user_confirmation"]["source"] == "builtin:sklearn.breast_cancer"
    workflow = read_json(tmp_path / "plan/innovation_discovery.json")
    assert workflow["phase"] == "DATA_DISCOVERY"
    assert all(idea["status"] == "FEASIBLE" for idea in workflow["ideas"])
    assert all(idea["hypothesis"]["candidate_experiment_id"] == "python.generated.v1"
               for idea in workflow["ideas"])
    assert read_json(tmp_path / "plan/dataset_sources.json") == {}
    assert clarification_for_fallback(tmp_path, "可行创意均没有可访问且符合预算的数据源") is None


def test_answer_text_accepts_confirmation_or_known_dataset():
    """交互输入可确认推荐数据源、弃用确定数据源，或指定已知数据集。"""
    recommended = {"source": "builtin:sklearn.breast_cancer", "ref": "sklearn.breast_cancer"}
    assert answer_from_text("y", recommended) == {"decision": "confirm"}
    assert answer_from_text("n", recommended) == {"decision": "decline"}
    assert answer_from_text("sklearn.breast_cancer", recommended)["source"] == "builtin:sklearn.breast_cancer"
    assert answer_from_text("uci:15", recommended)["identity"] == "uci:15"
    with pytest.raises(ContractError):
        answer_from_text("", None)


def test_plan_pauses_for_dataset_clarification_instead_of_knowledge_fallback(tmp_path, monkeypatch):
    """歧义阻断数据源时，PLAN 应停下来提问而不是直接转知识综合。"""
    from types import SimpleNamespace
    from unittest.mock import Mock

    _write_run(tmp_path)
    fake = Mock()
    fake.run.return_value = {"status": "KNOWLEDGE_FALLBACK",
                             "reason": "可行创意均没有可访问且符合预算的数据源"}
    monkeypatch.setattr("scientist_core.stages.research_plan.SupervisorAdapter", Mock())
    monkeypatch.setattr("scientist_core.stages.research_plan.InnovationDiscoveryWorkflow",
                        Mock(return_value=fake))
    ctx = SimpleNamespace(run_dir=tmp_path, state={"run_id": "research-clarify"}, task={"constraints": {}})
    gate = _innovation_plan(
        ctx, tmp_path / "plan",
        ResearchBrief("Can a new mechanism improve outcomes?", "machine-learning",
                      {"max_wall_minutes": 10}, {}),
        Mock(), Mock(), tmp_path, [], [], {}, [], {},
    )
    assert gate.wait_for_human
    assert gate.checks[0].id == "DATASET-AMBIGUITY"
    assert "是否允许使用" in gate.checks[0].detail


def test_selected_source_blocked_before_audit_can_be_clarified(tmp_path):
    """来源已选、审计前才报告歧义时，恢复对应候选并保留已完成的评审。"""
    _write_run(tmp_path)
    path = tmp_path / "plan/innovation_discovery.json"
    workflow = read_json(path)
    workflow["ideas"][0].update(status="DATA_BLOCKED", audit_failure="AMBIGUOUS")
    write_json_atomic(path, workflow)
    question = clarification_for_fallback(tmp_path, "AMBIGUOUS")
    assert "H1" in question["idea_ids"]
    apply_dataset_answer(tmp_path, {"decision": "confirm"})
    restored = read_json(path)["ideas"][0]
    assert restored["status"] == "FEASIBLE"
    assert "audit_failure" not in restored


def test_cli_dialog_confirms_pending_dataset(tmp_path, monkeypatch):
    """交互确认草稿后，CLI 保存答案而不必重新输入任务。"""
    from scientist_core import study_cli

    _write_run(tmp_path)
    clarification_for_fallback(tmp_path, "可行创意均没有可访问且符合预算的数据源")
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _: "y")
    assert study_cli._dataset_clarification_dialog(tmp_path)
    assert read_json(tmp_path / "plan/dataset_clarification.json")["status"] == "CONFIRMED"
