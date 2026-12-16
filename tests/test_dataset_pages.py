"""用固定网页内容验证来源关系、页面文件清单和付费策略。"""
from email.message import Message
import io
import time

from scientist_core.research.dataset_pages import page_candidates
from scientist_core.research.dataset_providers import search_providers


class Response(io.BytesIO):
    def __init__(self, content):
        super().__init__(content.encode())
        self.headers = Message()
        self.headers["Content-Type"] = "text/html"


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
