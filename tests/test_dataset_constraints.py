"""检查用户约束如何在 Planner 提议前被解析和冻结。"""
import pytest

from scientist_core.research.dataset_constraints import parse_dataset_constraints
from scientist_core.research.dataset_resolver import dataset_request
from tests.test_dataset_resolver import hypothesis


@pytest.mark.parametrize("question", [
    "必须使用 UCI ID 17，不能使用 UCI ID 15。",
    "不要使用 UCI ID 15，只能使用 UCI ID 17。",
    "Do not use UCI ID 15; use only UCI ID 17.",
])
def test_hard_and_excluded_have_separate_scope(question):
    request = dataset_request(hypothesis("uci:15"), {"question": question})
    assert request["identities"] == ["uci:17"]
    assert request["excluded_identities"] == ["uci:15"]
    assert request["constraint_status"] is None


def test_conditional_alternative_verified_against_original():
    primary = "必须优先尝试 UCI ID 17"
    alternative = "如果无法访问，再选择其他开放数据集"
    task = {"question": f"{primary}，{alternative}。"}
    quote = task["question"]
    snapshot = parse_dataset_constraints(task, lambda _: {"rules": [
        {"kind": "prefer_identity", "value": "uci:17", "evidence": primary},
        {"kind": "alternative", "value": "inaccessible", "evidence": quote},
        {"kind": "alternative_license", "value": "open", "evidence": alternative},
    ]})
    request = dataset_request(hypothesis("uci:15"), task, snapshot)
    assert request["identities"] == []
    assert request["preferences"] == ["uci:17"]
    assert request["alternative"] == "inaccessible"
    assert request["constraint_status"] is None
    assert dataset_request(hypothesis("uci:15"), task)["constraint_status"] == "AMBIGUOUS"


def test_conflicting_anchors_cannot_be_overwritten():
    task = {"question": "必须使用 UCI ID 17。不要使用 UCI ID 17。"}
    request = dataset_request(hypothesis("uci:15"), task)
    assert request["constraint_status"] == "CONSTRAINT_CONFLICT"


@pytest.mark.parametrize("reply", [
    {"rules": [{"kind": "require_identity", "value": "uci:18", "evidence": "必须使用 UCI ID 17"}]},
    {"rules": [{"kind": "prefer_identity", "value": "uci:17", "evidence": "invented text"}]},
    {},
])
def test_invalid_or_ungrounded_model_uses_simple_fallback(reply):
    task = {"question": "必须使用 UCI ID 17"}
    snapshot = parse_dataset_constraints(task, lambda _: reply)
    request = dataset_request(hypothesis("uci:15"), task, snapshot)
    assert snapshot["parser"] == "DETERMINISTIC_FALLBACK"
    assert snapshot["parser_error"]
    assert snapshot["parser_attempts"] == 3
    assert request["identities"] == ["uci:17"]


def test_model_constraint_error_is_fed_back_and_repaired():
    """模型规则未通过校验时，带具体错误做一次定向修复后接受。"""
    task = {"question": "必须使用 UCI ID 17"}
    calls = []
    replies = iter((
        {"rules": [{"kind": "require_identity", "value": "uci:18", "evidence": task["question"]}]},
        {"rules": [{"kind": "require_identity", "value": "uci:17", "evidence": task["question"]}]},
    ))

    def chat(messages):
        calls.append([dict(message) for message in messages])
        return next(replies)

    snapshot = parse_dataset_constraints(task, chat)
    assert snapshot["parser"] == "LLM_GROUNDED"
    assert snapshot["parser_attempts"] == 2
    assert len(calls) == 2
    assert "数据约束引用无法核实" in calls[1][-1]["content"]


def test_complex_scope_records_model_failure_and_ambiguity():
    """复杂作用域降级时保留模型失败原因和歧义规则，供门禁解释。"""
    question = "必须使用 UCI ID 17；如果无法访问，则改用其他数据集。"
    snapshot = parse_dataset_constraints({"question": question}, lambda _: {"rules": []})
    assert snapshot["parser"] == "DETERMINISTIC_FALLBACK"
    assert "模型未解释" in snapshot["parser_error"]
    assert any(rule["kind"] == "ambiguity" for rule in snapshot["rules"])


def test_user_confirmation_clears_ambiguity_and_locks_source():
    """用户确认后清掉阻断歧义，并把确认的数据源写入请求。"""
    task = {"question": "必须使用 UCI ID 17；如果无法访问，则改用其他数据集。"}
    snapshot = parse_dataset_constraints(task, lambda _: {"rules": []})
    snapshot["user_confirmation"] = {
        "source": "builtin:sklearn.breast_cancer", "ref": "sklearn.breast_cancer",
    }
    request = dataset_request(hypothesis("uci:15"), task, snapshot)
    assert request["constraint_status"] is None
    assert request["source_lock"] == "builtin:sklearn.breast_cancer"
    assert request["requested_ref"] == "sklearn.breast_cancer"


def test_user_source_and_planner_draft_are_independent():
    idea = hypothesis("uci:17")
    idea["generated_plan"]["dataset"]["source"] = "https://planner.example/train.csv"
    task = {"background": "使用 https://publisher.example/data.csv；revision 2；文件名 data.csv；SHA256 " + "a" * 64}
    actual = dataset_request(idea, task)
    assert actual["url"] == "https://publisher.example/data.csv"
    assert actual["revision"] == "2"
    assert actual["file_name"] == "data.csv"
    assert actual["sha256"] == "a" * 64
    assert dataset_request(idea, {})["url"] is None


def test_flexible_description_separates_provider_preference_and_search_terms():
    query = "葡萄酒品种识别表格数据"
    pref = "优先考虑 UCI 发布的数据文件"
    task = {"question": f"希望使用带真实标签的{query}。{pref}。"}
    snapshot = parse_dataset_constraints(task, lambda _: {"rules": [
        {"kind": "query", "value": query, "evidence": query},
        {"kind": "prefer_provider", "value": "uci", "evidence": pref},
    ]})
    request = dataset_request(hypothesis("Wine", target="class"), task, snapshot)
    assert request["identities"] == request["required_providers"] == []
    assert request["preferred_providers"] == ["uci"]
    assert request["queries"] == [query]
    assert request["constraint_status"] is None
