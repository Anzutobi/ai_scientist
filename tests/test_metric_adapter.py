
"""检查同一标准化契约的两种表示以及无法采集时的状态。"""
import json

import pytest

from scientist_core.contracts.loader import ContractError, sha256_file, write_json_atomic
from scientist_core.research.metric_adapter import adapt_metric_input, build_metric_adapter, readiness
from scientist_core.research.metric_artifacts import MANIFEST_NAME, artifact_schema_id


def test_json_and_csv_produce_same_aligned_inputs(tmp_path):
    """两个不同字段名、不同格式的产物可使用同一个计算输入契约。"""
    contract = {"scores": {"type": "array", "semantics": "配对评分", "observed_as": "predicted_values"}}
    definition = {"input_contract": contract}
    split = tmp_path / "split.json"
    write_json_atomic(split, {"kind": "PILOT"})
    adapters = []
    for format_name, field, payload in (("json", "predictions", json.dumps({"predictions": [1, 0]})),
                                        ("csv", "y_hat", "y_hat\n1\n0\n")):
        artifact = tmp_path / f"observed.{format_name}"
        artifact.write_text(payload, encoding="utf-8")
        manifest = {
            "artifact_id": artifact.stem, "artifact_type": "predictions",
            "schema_version": "1.0", "path": artifact.name, "format": format_name, "sha256": sha256_file(artifact),
            "row_count": 2, "producer": "fixture",
            "fields": {field: {"semantic": "predicted_values", "type": "array", "shape": [2]}},
            "provenance": {"experiment_id": "E1", "dataset_split": "PILOT", "seed": 1,
                           "arm": "candidate", "method": "classifier", "split_sha256": sha256_file(split)},
        }
        manifest["artifact_schema_id"] = artifact_schema_id(manifest)
        path = tmp_path / MANIFEST_NAME
        write_json_atomic(path, manifest)
        assert readiness(definition, [manifest])["status"] == "IMPLEMENTATION_PENDING"
        adapter = build_metric_adapter(definition, manifest, adapters)
        assert readiness(definition, [manifest], implementation={"id": "metric"})["status"] == "ADAPTER_PENDING"
        assert readiness(definition, [manifest], implementation={"id": "metric"}, adapter=adapter)["status"] == "READY"
        adapters.append(adapter)
        assert build_metric_adapter(definition, manifest, adapters) is adapter
        assert adapt_metric_input(adapter, definition, path) == {"scores": [1, 0]}
        artifact.write_text("tampered", encoding="utf-8")
        with pytest.raises(ContractError):
            adapt_metric_input(adapter, definition, path)
    assert adapters[0]["input_contract_sha256"] == adapters[1]["input_contract_sha256"]
    assert adapters[0]["artifact_schema_id"] != adapters[1]["artifact_schema_id"]


def test_missing_semantics_never_default():
    """同类型的错误语义不会被误认为所需的科学观测。"""
    definition = {"input_contract": {"targets": {"type": "array", "observed_as": "reference_values"}}}
    manifest = {"fields": {"label": {"type": "array", "semantic": "predicted_values"}}}
    assert readiness(definition, [manifest]) == {"status": "BLOCKED_MISSING_DATA", "missing_inputs": ["targets"]}
    with pytest.raises(ContractError, match="MISSING_REQUIRED_INPUT"):
        build_metric_adapter(definition, manifest, [])
