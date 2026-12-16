
"""验收下载资源、真实解析、归档限制和恢复所依赖的哈希。"""
import hashlib
from io import BytesIO
import time
from urllib.error import HTTPError
from zipfile import ZIP_DEFLATED, ZipFile

import pytest

from scientist_core.research.dataset_formats import format_supported
from scientist_core.research.dataset_sources import _probe
from scientist_core.research.resources import load_rows, prepare_resources
from tests.test_public_dataset_workflow import URL, Response, generated


def prepare(tmp_path, monkeypatch, data, *, file_format="csv", **options):
    """模拟公开下载，仅在全部校验通过后发布资源。"""
    config = generated(URL)
    config["dataset"].update(format=file_format, **options)
    monkeypatch.setattr("scientist_core.research.resources.open_public_dataset",
                        lambda *args, **kwargs: Response(data))
    manifest = prepare_resources(tmp_path, {"generated_plan": config}, deadline=time.monotonic()+10,
                                 byte_limit=200_000, offline=False, pilot=None)
    return config, manifest


@pytest.mark.parametrize(("kind", "data"), [
    ("csv", b"x,label\n" + b"1,a\n2,b\n"*6),
    ("tsv", b"x\tlabel\n" + b"1\ta\n2\tb\n"*6),
    ("json", b"[" + b",".join([b'{"x":1,"label":"a"}', b'{"x":2,"label":"b"}']*6) + b"]"),
    ("jsonl", (b'{"x":1,"label":"a"}\n' + b'{"x":2,"label":"b"}\n')*6),
    ("arff", b"@RELATION test\n@ATTRIBUTE x NUMERIC\n@ATTRIBUTE label {a,b}\n@DATA\n" + b"1,a\n2,b\n"*6),
])
def test_public_formats_produce_loadable_frozen_resources(tmp_path, monkeypatch, kind, data):
    """由资源入口核对真实格式，再由训练入口读取相同数据。"""
    config, manifest = prepare(tmp_path, monkeypatch, data, file_format=kind)
    assert manifest["dataset"]["rows"] == 12
    assert manifest["dataset"]["columns"] == 2
    assert manifest["dataset"]["normalized_sha256"] == hashlib.sha256(data).hexdigest()
    rows, targets, _ = load_rows(tmp_path, config)
    assert len(rows) == 12
    assert len(set(targets)) == 2


def test_parquet_optional(tmp_path, monkeypatch):
    """有依赖时接入训练，没有依赖时保留明确原因。"""
    pa = pytest.importorskip("pyarrow")
    import pyarrow.parquet as pq

    content = BytesIO()
    pq.write_table(pa.table({"x": [1, 2]*6, "label": ["a", "b"]*6}), content)
    ready = tmp_path / "ready"
    config, manifest = prepare(ready, monkeypatch, content.getvalue(), file_format="parquet")
    assert len(load_rows(ready, config)[0]) == manifest["dataset"]["rows"] == 12
    monkeypatch.setattr("scientist_core.research.dataset_formats.importlib.util.find_spec", lambda _: None)
    assert not format_supported("parquet")
    with pytest.raises(ValueError, match="UNSUPPORTED_FORMAT"):
        prepare(tmp_path / "blocked", monkeypatch, content.getvalue(), file_format="parquet")


@pytest.mark.parametrize(("member", "payload", "failure"), [
    ("data.csv", b"x,label\n" + b"1,a\n2,b\n"*6, None),
    ("../data.csv", b"x,label\n1,a\n", "不安全路径"),
    ("C:/data.csv", b"x,label\n1,a\n", "不安全路径"),
    ("data.csv", b"a"*100_000, "压缩比"),
])
def test_zip_validates_all_members_and_only_freezes_selected_file(tmp_path, monkeypatch, member, payload, failure):
    """安全解包并区分归档和表的哈希。"""
    content = BytesIO()
    with ZipFile(content, "w", compression=ZIP_DEFLATED) as archive:
        archive.writestr(member, payload)
        archive.writestr("other.txt", "metadata only")
    data = content.getvalue()
    if failure:
        with pytest.raises(ValueError, match=failure):
            prepare(tmp_path, monkeypatch, data, container_format="zip", container_member=member)
        assert list((tmp_path / "resources").iterdir()) == [tmp_path / "resources/assets"]
        return
    config, manifest = prepare(tmp_path, monkeypatch, data, container_format="zip", container_member=member)
    result = manifest["dataset"]
    assert result["source_sha256"] == hashlib.sha256(data).hexdigest()
    assert result["normalized_sha256"] == hashlib.sha256(payload).hexdigest()
    assert len(load_rows(tmp_path, config)[0]) == 12
    assert not (tmp_path / "resources/other.txt").exists()


def test_masquerading_html_and_interrupted_download_are_cleaned(tmp_path, monkeypatch):
    """内容核验拒绝伪装文本，部分响应不会出现在冻结资源中。"""
    with pytest.raises(ValueError, match="DATA_PARSE_FAILED"):
        prepare(tmp_path / "page", monkeypatch, b"<html>Error</html>")
    class BrokenResponse(Response):
        """首批数据之后模拟网络中断。"""
        def read1(self, limit):
            if self.tell():
                raise OSError("connection lost")
            return super().read1(3)

    monkeypatch.setattr("scientist_core.research.resources.open_public_dataset",
                        lambda *args, **kwargs: BrokenResponse())
    failed = tmp_path / "network"
    with pytest.raises(ValueError, match="connection lost"):
        prepare_resources(failed, {"generated_plan": generated(URL)}, deadline=time.monotonic()+10,
                          byte_limit=200_000, offline=False, pilot=None)
    assert list((failed / "resources").iterdir()) == [failed / "resources/assets"]


@pytest.mark.parametrize("status", [200, 206])
def test_head_fallback_limits_range_read(monkeypatch, status):
    """忽略 Range 的服务也只读取一字节并立即关闭。"""
    response = Response(b"x" * 100)
    response.status = status
    if status == 206:
        response.headers.replace_header("Content-Length", "1")
        response.headers["Content-Range"] = "bytes 0-0/100"
    read_sizes = []
    original = response.read

    def read(size):
        read_sizes.append(size)
        return original(size)

    response.read = read

    def opened(url, deadline, *, method="GET", headers=None):
        if method == "HEAD":
            raise HTTPError(url, 405, "", {}, None)
        assert headers == {"Range": "bytes=0-0"}
        return response

    monkeypatch.setattr("scientist_core.research.dataset_sources.open_public_dataset", opened)
    result = _probe({"url": URL}, "csv", 1000, time.monotonic()+10)
    assert result["status"] == "AVAILABLE"
    assert (result["size_bytes"], result["head_status"], result["probe_method"]) == (100, "HEAD_UNSUPPORTED", "RANGE_GET")
    assert read_sizes == [1]
    assert response.closed
