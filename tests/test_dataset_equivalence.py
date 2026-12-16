"""使用独立合成数据及权威 WDBC 快照测试同一验证算法。"""
from copy import deepcopy

import pytest

from scientist_core.contracts.loader import sha256_file
from scientist_core.research.dataset_catalog import EQUIVALENCE_CONFIGS
from scientist_core.research.dataset_equivalence import verify_equivalence
from scientist_core.research.dataset_resolver import builtin_equivalence


@pytest.fixture
def paired():
    left = {"canonical_dataset_id": "synthetic:weather", "provider": "test",
            "provider_dataset_id": "humidity", "version": "12"}
    right = {**left, "provider": "mirror", "provider_dataset_id": "mm", "version": "14"}
    config = {"canonical_dataset_id": "synthetic:weather", "config_version": "1",
              "upstream": left, "representation": right,
              "field_mapping": {"humidity": "rh", "class": "encoded"}, "target_column": "class",
              "label_mapping": {"wet": 1, "dry": 0},
              "alignment": {"method": "id", "upstream_column": "unit", "representation_column": "ref"}}
    originals = [{"unit": "A", "humidity": 0.8, "class": "wet"}, {"unit": "B", "humidity": 0.4, "class": "dry"}]
    mirror = [{"encoded": 0, "ref": "B", "rh": 0.4}, {"rh": 0.8, "encoded": 1, "ref": "A"}]
    return config, left, right.copy(), originals, mirror


def test_maps_rows_features_and_labels(paired):
    evidence = verify_equivalence(*paired)
    assert evidence["verification_status"] == "VERIFIED"
    assert evidence["sample_count"] == 2
    assert evidence["normalized_content_sha256"] == evidence["representation_content_sha256"]


@pytest.mark.parametrize("change", ["value", "label", "extra row", "missing row", "extra column", "missing column",
                                    "bad mapping", "duplicate id", "version", "identity", "alignment"])
def test_rejects_unverified_transformations(paired, change):
    config, _, metadata, _, rows = paired
    actions = {"value": lambda: rows[0].update(rh=0.42),
               "label": lambda: rows[0].update(encoded=1),
               "extra row": lambda: rows.append({"ref": "C", "rh": 0.2, "encoded": 0}),
               "missing row": rows.pop,
               "extra column": lambda: rows[0].update(noise=2),
               "missing column": lambda: rows[0].pop("rh"),
               "bad mapping": lambda: config["field_mapping"].update(humidity="unknown"),
               "duplicate id": lambda: rows[0].update(ref="A"),
               "version": lambda: metadata.update(version="15"),
               "identity": lambda: metadata.update(canonical_dataset_id="synthetic:other"),
               "alignment": lambda: config.pop("alignment")}
    actions[change]()
    evidence = verify_equivalence(*paired)
    assert evidence["verification_status"] != "VERIFIED"


def test_tolerance_is_bounded_and_declared(paired):
    config, _, _, _, rows = paired
    config["absolute_tolerance"] = {"humidity": 0.01}
    rows[0]["rh"] = 0.409
    close = verify_equivalence(*paired)
    assert close["verification_status"] == "VERIFIED"
    assert close["normalized_content_sha256"] != close["representation_content_sha256"]
    rows[0]["rh"] = 0.411
    assert verify_equivalence(*paired)["verification_status"] == "NOT_EQUIVALENT"


def test_official_wdbc_data_is_verified_with_all_features():
    ref = "sklearn.breast_cancer"
    config = EQUIVALENCE_CONFIGS[ref]
    assert sha256_file(config["upstream_fixture"]) == config["source_artifact_sha256"]
    evidence = builtin_equivalence(ref)
    assert evidence["verification_status"] == "VERIFIED", evidence
    assert evidence["sample_count"] == 569
    assert len(evidence["field_mapping"]) == 31
    assert evidence["label_mapping"] == {"M": 0, "B": 1}
    assert evidence["omitted_columns"] == ["ID"]
