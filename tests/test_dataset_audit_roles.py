
"""贯通模拟 UCI 元数据、资源下载、DA Worker 统计及冻结复用。"""
import time
from urllib.error import HTTPError

import pytest

from scientist_core.contracts.loader import read_json
from scientist_core.research.dataset_sources import discover_sources
from scientist_core.research.dataset_resolver import freeze_dataset_source
from scientist_core.research.execution import SupervisorAdapter
from scientist_core.research.resources import load_rows, prepare_resources, verify_resources
from tests.test_dataset_resolver import WDBC, hypothesis
from tests.test_public_dataset_workflow import DatasetGate, Response


def test_official_role_id_cannot_enter_training(tmp_path, monkeypatch):
    """用官方角色排除非标准命名的 ID，保留标签和同一份审核数据。"""
    data = b"record_code,mean radius,Diagnosis\n" + b"".join(
        f"{index},{100 + index},{'M' if index & 1 else 'B'}\n".encode() for index in range(20)
    )
    def metadata(url, deadline):
        if not url.endswith("id=17"):
            raise HTTPError(url, 404, "", {}, None)
        return {"status": 200, "data": {
            "uci_id": 17, "name": "Breast Cancer Wisconsin (Diagnostic)",
            "dataset_doi": "10.24432/C5DW2B", "data_url": WDBC,
            "variables": [{"name": "record_code", "role": "ID"}, {"name": "Diagnosis", "role": "Target"},
                          {"name": "mean radius", "role": "Feature"}],
        }}

    monkeypatch.setattr("scientist_core.research.dataset_sources.get_dataset_metadata", metadata)
    monkeypatch.setattr("scientist_core.research.dataset_sources.open_public_dataset", lambda *a, **k: Response(data))
    monkeypatch.setattr("scientist_core.research.resources.open_public_dataset", lambda *a, **k: Response(data))
    idea = hypothesis("uci:17")
    sources = discover_sources(idea, [], {}, deadline=time.monotonic()+10, byte_limit=4096,
                               task={"question": "必须使用 UCI Dataset ID 17"})
    source = next(row for row in sources if row["provider"] == "uci" and row["status"] == "AVAILABLE")
    freeze_dataset_source(idea, source)
    spec = {"generated_plan": idea["generated_plan"], "dataset_ref": "uci:17", "hypothesis_id": "H1",
            "task_type": "classification", "research_question": "Can the selected field classify both labels?",
            "baseline_ref": "baseline", "method_ref": "candidate", "primary_metric": "accuracy", "secondary_metrics": []}
    pilot = tmp_path / "pilot"
    deadline = time.monotonic()+15
    manifest = prepare_resources(pilot, spec, deadline=deadline, byte_limit=4096, offline=False, pilot=None)
    dataset = manifest["dataset"]
    assert dataset["canonical_dataset_id"] == "uci:17"
    assert dataset["id_columns"] == ["record_code"]
    assert dataset["target_column"] == "Diagnosis"
    assert dataset["feature_columns"] == ["mean radius"]
    assert dataset["target_classes"] == {"B": "benign", "M": "malignant"}
    features, _, _ = load_rows(pilot, spec["generated_plan"])
    assert all(set(row) == {"mean radius"} for row in features)
    invalid = {**spec["generated_plan"], "dataset": {**spec["generated_plan"]["dataset"], "features": ["record_code"]}}
    with pytest.raises(ValueError, match="ID"):
        load_rows(pilot, invalid)

    adapter = object.__new__(SupervisorAdapter)
    adapter.create_analysis_gateway = lambda **_: DatasetGate()
    adapter.analysis_protocol_review = lambda task, sha: {"verdict": "APPROVED",
                                                        "draft": {"task": task, "dataset_sha256": sha}}

    def assess(frozen, stats, resource):
        assert stats["excluded_id_columns"] == ["record_code"]
        assert stats["class_counts_by_encoded_id"] == [10, 10]
        assert stats["dataset_identity"]["canonical_dataset_id"] == "uci:17"
        assert resource["dataset"]["normalized_sha256"] == resource["sha256"]
        return {"verdict": "SUITABLE", "reason": "冻结特征和标签通过检查"}

    adapter.dataset_feasibility_review = assess
    adapter._audit_dataset("research-1", spec, pilot, manifest, deadline)
    assert read_json(pilot / "resources/manifest.json")["dataset_audit"]["artifact_state"] == "APPROVED"
    confirmation = tmp_path / "confirmation"
    reused = prepare_resources(confirmation, spec, deadline=deadline, byte_limit=4096, offline=True, pilot=pilot)
    assert reused["dataset"] == dataset
    adapter._verify_dataset_audit(confirmation, reused)
    (confirmation / "resources/dataset").write_bytes(data + b"tampering")
    with pytest.raises(ValueError, match="已更改"):
        verify_resources(confirmation, reused)
