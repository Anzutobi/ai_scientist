"""用固定网页内容验证来源关系、页面文件清单和付费策略。"""
from email.message import Message
import hashlib
import io
import time

from scientist_core.research.dataset_pages import page_candidates
from scientist_core.research.dataset_providers import search_providers
from scientist_core.research.dataset_sources import discover_sources
from scientist_core.research.dataset_resolver import freeze_dataset_source
from scientist_core.research.resources import prepare_resources
from tests.test_dataset_resolver import hypothesis


class Response(io.BytesIO):
    def __init__(self, content, kind="text/html"):
        super().__init__(content.encode())
        self.headers = Message()
        self.headers["Content-Type"] = kind
        self.headers["Content-Length"] = str(len(content.encode()))
        self.status = 200


def test_same_host_download_and_structured_license(monkeypatch):
    html = """
    <title>Station records</title><script type="application/ld+json">
    {"@type":"Dataset","name":"Station records","version":4,
    "license":"https://creativecommons.org/licenses/by/4.0/",
    "distribution":{"contentUrl":"/download","name":"readings.csv"}}</script>
    <a href="https://other.example/bad.csv">Untrusted</a>
    """
    monkeypatch.setattr("scientist_core.research.dataset_pages.open_public_dataset", lambda *a, **k: Response(html))
    row, = page_candidates("https://example.org/dataset", "Weather", "PAPER_EVIDENCE",
                           time.monotonic() + 5)
    assert row["file_type"] == "csv"
    assert row["url"] == "https://example.org/download"
    assert row["license_evidence"] == row["landing_page"]
    assert row["provenance"] == "PAPER_EVIDENCE"


def test_multiple_files_and_js_pages_are_unavailable(monkeypatch):
    url = "https://example.org/dataset"
    html = """<a href="train.csv">Train</a><a href="test.csv">Test</a>"""
    monkeypatch.setattr("scientist_core.research.dataset_pages.open_public_dataset", lambda *a, **k: Response(html))
    row, = page_candidates(url, "Weather", "AUTOMATIC_PROVIDER", time.monotonic() + 5)
    assert row["access_status"] == "AMBIGUOUS"
    assert row["file_options"] == ["test.csv", "train.csv"]
    row, = page_candidates(url, "Weather", "AUTOMATIC_PROVIDER", time.monotonic() + 5, required_file="train.csv")
    assert row["url"] == "https://example.org/train.csv"
    html = "<script>window.loadDatasets();</script>"
    row, = page_candidates(url, "Weather", "AUTOMATIC_PROVIDER", time.monotonic() + 5)
    assert row["access_status"] == "METADATA_ONLY"
    assert row["url"] is None


def test_no_paid_apis_skips_search_with_key(monkeypatch):
    monkeypatch.setenv("SCIENTIST_DATASET_WEB_SEARCH_API_KEY", "test")
    calls = []

    def get(url, deadline):
        calls.append(url)
        raise TimeoutError

    results = search_providers("Weather", time.monotonic() + 5, get, no_paid_apis=True)
    assert results["web"]["status"] == "DISABLED_BY_POLICY"
    assert all(results[provider]["status"] == "TIMEOUT" for provider in ("uci", "openml", "huggingface", "zenodo"))
    assert len(calls) == 4
    assert not any("brave.com" in url for url in calls)


def test_paper_landing_page_downloads_and_freezes_under_automatic_license_policy(tmp_path, monkeypatch):
    """以真实探测与资源调用证明论文中的数据页能进入完整文件链。"""
    page = "https://publisher.example/dataset"
    file = "https://publisher.example/files/station.csv"
    data = "reading,class\n3,A\n5,B\n"
    html = """<script type="application/ld+json">
    {"@type":"Dataset","name":"Station records",
     "license":"https://creativecommons.org/licenses/by/4.0/",
     "distribution":{"contentUrl":"/files/station.csv"}}</script>"""
    def unavailable(*args, **kwargs):
        raise TimeoutError
    def open_file(url, deadline, **kwargs):
        assert url == file
        return Response(data, "text/csv")

    monkeypatch.setattr("scientist_core.research.dataset_sources.get_dataset_metadata", unavailable)
    monkeypatch.setattr("scientist_core.research.dataset_pages.open_public_dataset",
                        lambda url, deadline, **kwargs: Response(html))
    monkeypatch.setattr("scientist_core.research.dataset_sources.open_public_dataset", open_file)
    monkeypatch.setattr("scientist_core.research.resources.open_public_dataset", open_file)
    proposed = hypothesis("Station records", target="class")
    proposed["related_evidence_ids"] = ["E1"]
    deadline = time.monotonic() + 5
    result = discover_sources(proposed, [{"evidence_id": "E1", "dataset_link": page}], {},
                              deadline=deadline, byte_limit=1024, include_resolution=True)
    selected, = [row for row in result["candidates"] if row["status"] == "AVAILABLE"]
    freeze_dataset_source(proposed, selected)
    manifest = prepare_resources(tmp_path, proposed, deadline=deadline, byte_limit=1024, offline=False, pilot=None)
    assert manifest["dataset"]["provenance"] == "PAPER_EVIDENCE"
    assert manifest["dataset"]["license_evidence"] == page
    assert manifest["dataset"]["downloaded_artifact_sha256"] == hashlib.sha256(data.encode()).hexdigest()
    assert manifest["dataset"]["target_value_counts"] == {"A": 1, "B": 1}
