
"""按需验证真实服务和 UCI 数据进入原实验资源链。"""
import os
import time

import pytest

from scientist_core.research.dataset_providers import search_providers
from scientist_core.research.dataset_resolver import freeze_dataset_source
from scientist_core.research.dataset_sources import discover_sources, get_dataset_metadata
from scientist_core.research.resources import prepare_resources, load_rows, verify_resources
from tests.test_dataset_resolver import hypothesis

pytestmark = pytest.mark.skipif(os.environ.get("SCIENTIST_DATASET_SMOKE") != "1",
                                reason="公开网络冒烟测试需显式启用")


@pytest.mark.parametrize(("query", "provider"), [
    ("openml:61", "openml"), ("hf:scikit-learn/iris", "huggingface"), ("iris", "zenodo"),
])
def test_provider_metadata_over_network(query, provider):
    """使用生产 API 适配器核对真实查询结果。"""
    status = search_providers(query, time.monotonic() + 25, get_dataset_metadata)[provider]
    assert status["status"] == "FOUND", status["status"]
    assert all(row["canonical_dataset_id"] and row["provider_dataset_id"] for row in status["candidates"])
    print(provider, len(status["candidates"]), "candidates")


def test_uci_diagnostic_downloads_to_existing_experiment_resources(tmp_path):
    """走真实 Resolver、下载、解析和本地快照复用。"""
    requested = hypothesis("uci:17")
    deadline = time.monotonic() + 35
    rows = discover_sources(requested, [], {}, deadline=deadline, byte_limit=1024**2,
                            task={"question": "必须使用 UCI Dataset ID 17"})
    selected = next((row for row in rows if row["status"] == "AVAILABLE" and row["provider"] == "uci"), None)
    assert selected is not None, [(row["provider"], row["status"], row.get("selection_status")) for row in rows]
    freeze_dataset_source(requested, selected)
    pilot = tmp_path / "pilot"
    manifest = prepare_resources(pilot, requested, deadline=deadline, byte_limit=1024**2,
                                 offline=False, pilot=None)
    table = manifest["dataset"]
    assert (table["rows"], table["columns"], table["target_column"], table["id_columns"]) == (
        569, 32, "Diagnosis", ["ID"])
    assert table["target_classes"] == {"B": "benign", "M": "malignant"}
    features, labels, _ = load_rows(pilot, requested["generated_plan"])
    assert len(features[0]) == 30 and len(set(labels)) == 2 and "ID" not in features[0]
    confirmation = tmp_path / "confirmation"
    assert prepare_resources(confirmation, requested, deadline=deadline, byte_limit=1024**2,
                             offline=True, pilot=pilot) == manifest
    verify_resources(confirmation, manifest)
    print("uci:17", table["rows"], table["columns"], table["normalized_sha256"])
