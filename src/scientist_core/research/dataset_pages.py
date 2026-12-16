"""从公开数据说明页提取有边界的证据，不执行页面代码。"""
from __future__ import annotations

from html.parser import HTMLParser
from http.client import HTTPException
import json
from pathlib import PurePosixPath
import time
from urllib.parse import unquote, urljoin, urlsplit

from .dataset_providers import FORMATS, _candidate, _file_format, access_error
from .dataset_sources import open_public_dataset, validate_public_dataset_url

MAX_PAGE_BYTES = 512_000


class DatasetPage(HTMLParser):
    """读取普通链接、页面描述和 Dataset 结构化元数据。"""

    def __init__(self):
        super().__init__()
        self.title = ""
        self.meta = {}
        self.links = []
        self.datasets = []
        self.capture = None
        self.body = []

    def handle_starttag(self, tag, attrs):
        """只保留与数据发布相关的标准 HTML 属性。"""
        attrs = dict(attrs)
        if tag == "title" or tag == "script" and attrs.get("type") == "application/ld+json":
            self.capture = tag
            self.body = []
        if tag == "meta" and (name := attrs.get("name") or attrs.get("property")) and attrs.get("content"):
            self.meta[name.casefold()] = attrs["content"]
        if tag in {"link", "a"} and attrs.get("href"):
            self.links.append(attrs)

    def handle_data(self, data):
        """收集标题或结构化元数据的文本。"""
        if self.capture:
            self.body.append(data)

    def handle_endtag(self, tag):
        """保存声明为 Dataset 的 JSON-LD，忽略其他文献与网页对象。"""
        if self.capture != tag:
            return
        self.capture = None
        value = "".join(self.body).strip()
        if tag == "title":
            self.title = value[:200]
            return
        try:
            data = json.loads(value)
        except (ValueError, RecursionError):
            return
        queue = data if isinstance(data, list) else [data]
        for node in queue[:20]:
            if isinstance(node, dict):
                graph = node.get("@graph") or []
                for entry in [node, *(graph[:20] if isinstance(graph, list) else [])]:
                    if isinstance(entry, dict) and entry.get("@type") in ("Dataset", "https://schema.org/Dataset"):
                        self.datasets.append(entry)


def page_candidates(page: str, query: str, provenance: str, deadline: float, *, required_file=None) -> list[dict]:
    """读取单个安全说明页，只有同主机的文件声明进入后续探测。"""
    name = query
    try:
        host = urlsplit(page).hostname
        with open_public_dataset(page, deadline, allowed_host=host) as response:
            content_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().casefold()
            if content_type not in {"text/html", "application/xhtml+xml"}:
                return [_candidate("web", page, name, landing_page=page, provenance=provenance)]
            body = bytearray()
            while chunk := response.read1(16 * 1024):
                body.extend(chunk)
                if len(body) > MAX_PAGE_BYTES:
                    raise ValueError("SIZE_LIMIT · 数据说明页超过容量上限")
                if time.monotonic() >= deadline:
                    raise TimeoutError("数据说明页读取超时")
        parser = DatasetPage()
        parser.feed(body.decode("utf-8", errors="replace"))
        parser.close()
    except (ValueError, OSError, HTTPException) as exc:
        status = access_error(exc)
        if isinstance(exc, ValueError):
            status = "SIZE_LIMIT" if "SIZE_LIMIT" in str(exc) else "REJECTED_UNSAFE_URL"
        return [_candidate("web", page, name, landing_page=page, provenance=provenance,
                           access_status=status)]
    dataset = parser.datasets[0] if len(parser.datasets) == 1 else {}
    name = str(dataset.get("name") or parser.title or query)[:200]
    license_ref = dataset.get("license")
    doi = parser.meta.get("citation_doi") or parser.meta.get("dc.identifier")
    details = {
        "landing_page": page, "provenance": provenance, "description": str(
            dataset.get("description") or parser.meta.get("description") or "")[:500],
        "doi": doi, "revision": str(dataset["version"]) if isinstance(dataset.get("version"), (str, int)) else None,
        "license": license_ref if isinstance(license_ref, str) else None, "license_evidence": page if license_ref else None,
        "allowed_host": host, "dataset_description": bool(dataset),
    }
    links = [(attrs["href"], attrs.get("download")) for attrs in parser.links
             if attrs.get("rel", "").lower() != "license"]
    distributions = dataset.get("distribution") or []
    if isinstance(distributions, dict):
        distributions = [distributions]
    for distribution in distributions if isinstance(distributions, list) else []:
        if isinstance(distribution, dict) and isinstance(distribution.get("contentUrl"), str):
            links.append((distribution["contentUrl"], distribution.get("name")))
    files = {}
    for href, filename in links[:250]:
        url = urljoin(page, href)
        try:
            validate_public_dataset_url(url, allowed_host=host)
            if urlsplit(url).hostname != host:
                continue
            filename = filename if isinstance(filename, str) and filename else unquote(PurePosixPath(urlsplit(url).path).name)
            kind = _file_format(filename)
            if kind in FORMATS | {"zip"}:
                files[url] = (filename, kind)
        except ValueError:
            continue
    if required_file:
        files = {url: info for url, info in files.items() if info[0] == required_file}
    if len(parser.datasets) > 1 or len(files) > 1:
        return [_candidate("web", page, name, **details, file_options=sorted(info[0] for info in files.values()),
                           access_status="AMBIGUOUS")]
    if not files:
        return [_candidate("web", page, name, **details)]
    (url, (filename, kind)), = files.items()
    return [_candidate("web", page, name, url=url, file_type=kind, file_name=filename, **details)]
