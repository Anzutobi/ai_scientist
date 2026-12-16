
"""从模拟官方 API 验证查询、文件版本与候选状态。"""
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
import time

import pytest

from scientist_core.research.dataset_providers import search_providers
from scientist_core.research.dataset_sources import validate_public_dataset_url


def invoke(query, get, **options):
    """给每个模拟 Provider 独立时限。"""
    return search_providers(query, time.monotonic() + 30, get, **options)


def test_uci_name_and_id_resolve_official_fields(monkeypatch):
    """名称搜索和精确 ID 都保留 UCI 身份、字段和 DOI。"""
    monkeypatch.delenv("SCIENTIST_DATASET_WEB_SEARCH_API_KEY", raising=False)

    def get(url, deadline):
        info = urlsplit(url)
        if info.path == "/api/datasets/list":
            return {"data": [{"id": 15, "name": "Breast Cancer Wisconsin (Original)"},
                             {"id": 17, "name": "Breast Cancer Wisconsin (Diagnostic)"}]}
        if info.path != "/api/dataset":
            raise HTTPError(url, 404, "Missing", {}, None)
        identity = int(parse_qs(info.query)["id"][0])
        if identity == 15:
            return {"status": 200, "data": {"uci_id": 15, "name": "Breast Cancer Wisconsin (Original)",
                    "dataset_doi": "10.24432/C5HP4Z", "data_url": "https://archive.ics.uci.edu/static/public/15/data.csv"}}
        return {"status": 200, "data": {
            "uci_id": 17, "name": "Breast Cancer Wisconsin (Diagnostic)",
            "dataset_doi": "10.24432/C5DW2B", "data_url": "https://archive.ics.uci.edu/static/public/17/data.csv",
            "variables": [{"name": "ID", "role": "ID", "type": "Categorical"},
                          {"name": "Diagnosis", "role": "Target", "type": "Categorical"}],
            "tasks": ["Classification"], "num_instances": 569,
        }}

    result = invoke("Wisconsin Breast Cancer", get)
    assert {row["canonical_dataset_id"] for row in result["uci"]["candidates"]} == {"uci:15", "uci:17"}
    assert result["web"]["status"] == "NOT_CONFIGURED"
    candidate, = invoke("uci:17", get)["uci"]["candidates"]
    assert candidate["license_status"] == "VERIFIED"
    assert candidate["target_classes"] == {"M": "malignant", "B": "benign"}
    assert [x["role"] for x in candidate["fields"]] == ["id", "target"]
    assert candidate["url"].endswith("/17/data.csv")


def test_openml_names_pin_versions():
    """同名不同 ID 和版本都具备独立候选。"""
    def get(url, deadline):
        path = urlsplit(url).path
        if "data_name" in path:
            return {"data": {"dataset": [{"did": 61, "status": "active"}, {"did": 969, "status": "active"}]}}
        if "/features/" in path:
            return {"data_features": {"feature": [{"name": "class", "is_target": "true"}]}}
        if not path.startswith("/api/v1/json/data/"):
            raise TimeoutError
        number = path.rsplit("/", 1)[-1]
        return {"data_set_description": {"id": number, "name": "iris", "version": "1" if number == "61" else "3",
                                         "format": "ARFF", "url": f"https://openml.org/data/{number}/iris.arff"}}

    records = invoke("iris", get)
    assert {(row["provider_dataset_id"], row["version"]) for row in records["openml"]["candidates"]} == {
        ("61", "1"), ("969", "3")}
    assert records["uci"]["status"] == "TIMEOUT"
    assert records["openml"]["candidates"][0]["license_status"] == "LICENSE_UNVERIFIED"


def test_hub_repository_pins_each_file():
    """Hub 带提交哈希和 LFS 字节校验。"""
    def get(url, deadline):
        assert url.endswith("/team/table?blobs=true")
        return {"sha": "a" * 40, "cardData": {"license": "cc-by-4.0"},
                "siblings": [{"rfilename": "train.csv", "size": 20, "lfs": {"sha256": "b" * 64}},
                             {"rfilename": "test.csv"}]}

    rows = invoke("hf:team/table", get)["huggingface"]["candidates"]
    assert len(rows) == 2
    assert rows[0]["sha256"] == "b" * 64
    assert all("/resolve/" + "a" * 40 in row["url"] and row["license_status"] == "VERIFIED" for row in rows)


def test_zenodo_record_and_permissions():
    """Zenodo 发布号、版本、DOI、容量和权限状态保留。"""
    def get(url, deadline):
        return {"id": 811, "doi": "10.5281/zenodo.811",
                "metadata": {"title": "Sensor table", "version": "1.2", "license": {"id": "cc-by-nc-4.0"}},
                "files": [{"key": "readings.tsv", "size": 171, "links": {"self": "https://zenodo.org/records/811/files/readings.tsv"}}]}

    record, = invoke("zenodo:811", get)["zenodo"]["candidates"]
    assert (record["version"], record["file_type"], record["size_bytes"]) == ("1.2", "tsv", 171)
    assert record["license_status"] == "LICENSE_RESTRICTED"

    def forbidden(url, deadline):
        raise HTTPError(url, 403, "Denied", {}, None)

    assert invoke("zenodo:811", forbidden)["zenodo"]["status"] == "FORBIDDEN"
    assert invoke("zenodo:811", forbidden, offline=True)["zenodo"]["status"] == "OFFLINE"


def test_metadata_query_still_rejects_custom_tokens():
    """公开文件路径与元数据接口使用分别限定的参数。"""
    url = "https://archive.ics.uci.edu/api/dataset?id=17"
    validate_public_dataset_url(url, metadata=True)
    with pytest.raises(ValueError):
        validate_public_dataset_url(url)
    with pytest.raises(ValueError):
        validate_public_dataset_url(url + "&token=denied", metadata=True)
