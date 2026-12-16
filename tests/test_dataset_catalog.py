
"""验证数据身份、字段语义和现有加载接口。"""
import numpy as np
import pytest

from scientist_core.research.catalog import DATASET_LOADERS, experiment_entry, load_dataset, load_dataset_bundle
from scientist_core.research.dataset_catalog import dataset_catalog, find_datasets


@pytest.mark.parametrize("key", ["sklearn.breast_cancer", "uci:17", "Breast Cancer Wisconsin Diagnostic", "WDBC"])
def test_resolve_diagnostic_identity(key):
    """精确 ID 与诊断版别名映射到相同身份。"""
    row, = find_datasets(key)
    assert row["canonical_id"] == "uci:17"
    assert row["upstream_target"] == "Diagnosis"
    assert row["feature_count"] == 30
    assert row["target_classes"] == {"0": "malignant", "1": "benign"}
    assert "mean radius" in row["feature_names"]


def test_catalog_preserves_distinct_uci_versions_and_builtins():
    """泛称保留多个身份。五个旧加载器和 Executor 仍可查找。"""
    assert {row["canonical_id"] for row in find_datasets("Wisconsin Breast Cancer")} == {"uci:15", "uci:17"}
    original, = find_datasets("uci:15")
    assert original["feature_count"] == 9
    assert original["builtin_source"] is None
    assert set(DATASET_LOADERS) <= {row["dataset_id"] for row in dataset_catalog()}
    assert experiment_entry("iris_knn")["dataset_ref"] == "sklearn.iris"
    features, target = load_dataset("sklearn.breast_cancer")
    bundle = load_dataset_bundle("sklearn.breast_cancer")
    np.testing.assert_array_equal(features, bundle.data)
    np.testing.assert_array_equal(target, bundle.target)
