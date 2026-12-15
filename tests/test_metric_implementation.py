
"""验证 Builder、独立 Validator 和 Reviewer 分别处理同一实现。"""
import json

import pytest

from scientist_core.contracts.loader import ContractError
from scientist_core.research.metric_definition import METRIC_DEFINITION_REVIEW, METRIC_IMPLEMENTATION_REVIEW
from scientist_core.research.metric_implementation import (
    REVIEW_DIMENSIONS, assert_validation_approval, build_metric_implementation, check_metric_source,
    validate_metric_implementation,
)
from scientist_core.research.metric_artifacts import artifact_schema_id
from scientist_core.research.metric_adapter import build_metric_adapter
from scientist_core.research.metric_registry import (
    get_metric_definition, load_executable_metric, publish_executable_metric, resolve_executable_metric,
)
from scientist_core.research.protocol_management import ProtocolManagement
from tests.test_metric_definition import definition_case


def test_review_stages_are_independent(tmp_path, monkeypatch, definition_case):
    """用分开的模型调用确保审核顺序及报告的内容绑定。"""
    monkeypatch.setenv("SCIENTIST_METRIC_REGISTRY", str(tmp_path / "registry"))
    calls = []

    def review(messages):
        request = json.loads(messages[-1]["content"])
        calls.append(request["protocol_review_kind"])
        return {"verdict": "APPROVED", "reason": "已独立审核", "issues": [], "evidence_refs": []}

    def builder(_):
        calls.append("builder")
        return {"status": "OK", "code": "def compute_metric(inputs):\n    return sum(a == b for a, b in inputs['pairs']) / len(inputs['pairs'])"}

    def validator(_):
        calls.append("validator")
        return {"verdict": "APPROVED", "reason": "按定义审查了代码", "issues": [],
                "checks": {key: {"verdict": "PASS", "reason": "已核对"} for key in REVIEW_DIMENSIONS}}

    hypothesis, proposal, evidence = definition_case
    protocol = ProtocolManagement(tmp_path, {}, {"question": "分类一致性"}, review, "fixture")
    protocol.review_metric_definition(hypothesis, proposal, evidence,
                                      {"task_type": "classification", "dataset_ref": "input"})
    definition = get_metric_definition("agreement", "1.0")["snapshot"]
    manifest = {"artifact_type": "aligned_labels", "format": "json", "schema_version": "1.0",
                "fields": {"labels": {"type": "array", "semantic": "label_pairs"}}}
    manifest["artifact_schema_id"] = artifact_schema_id(manifest)
    adapter = build_metric_adapter(definition, manifest, [])
    implementation = build_metric_implementation(definition, manifest, adapter, builder)
    report = validate_metric_implementation(definition, implementation, adapter, manifest, validator)
    assert report["validation_level"] == "LLM_REVIEWED"
    assert "未运行独立数值" in report["limitations"][0]
    with pytest.raises(ContractError, match="VALIDATION_FAILED"):
        assert_validation_approval(report, definition, implementation, {}, manifest)
    with pytest.raises(ContractError, match="VALIDATION_FAILED"):
        protocol.review_metric_implementation("H1", definition, implementation, adapter, manifest,
                                              {**report, "checks": {}})
    approved = protocol.review_metric_implementation("H1", definition, implementation, adapter, manifest, report)
    assert approved["verdict"] == "APPROVED"
    assert calls == ["charter", METRIC_DEFINITION_REVIEW, "builder", "validator", METRIC_IMPLEMENTATION_REVIEW]
    assert resolve_executable_metric("agreement", "1.0", manifest) is None
    with pytest.raises(ValueError):
        publish_executable_metric({**approved, "verdict": "REJECTED"})
    binding = publish_executable_metric(approved)
    assert publish_executable_metric(approved) == binding
    assert binding["status"] == "READY"
    assert binding["validation_level"] == "LLM_REVIEWED"
    assert resolve_executable_metric("agreement", "1.0", manifest) == binding
    assert resolve_executable_metric("agreement", "1.0", {**manifest, "artifact_schema_id": "a" * 64}) is None
    assert load_executable_metric(binding) == {"definition": definition, "implementation": implementation, "adapter": adapter}
    with pytest.raises(ValueError, match="摘要"):
        load_executable_metric({**binding, "artifact_schema_id": "a" * 64})



@pytest.mark.parametrize("code", [
    "import os\ndef compute_metric(inputs):\n    return 1",
    "def compute_metric(inputs):\n    return open('data').read()",
    "def compute_metric(inputs):\n    return inputs.__class__",
    "def compute_metric():\n    return 1",
])
def test_invalid_code_stops_before_execution(code):
    """确定性检查拒绝未经授权的依赖、文件和错误入口。"""
    with pytest.raises(ContractError):
        check_metric_source(code)
