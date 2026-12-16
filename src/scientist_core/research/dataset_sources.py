"""发现和探测受支持的开放数据文件，提供下载前的来源边界。"""
from __future__ import annotations

from http.client import HTTPException
import ipaddress
import hashlib
import json
import re
import socket
import time
from urllib.error import HTTPError
from urllib.parse import parse_qsl, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

DISCOVER = "discover:public"
_HOSTS = {
    "huggingface.co", "raw.githubusercontent.com", "media.githubusercontent.com",
    "zenodo.org", "osf.io", "files.osf.io", "archive.ics.uci.edu",
    "openml.org", "www.openml.org", "data.openml.org",
}
_STORAGE_HOSTS = {
    "cdn-lfs.huggingface.co", "cdn-lfs-us-1.huggingface.co", "cdn-lfs-eu-1.huggingface.co",
    "cdn-lfs.hf.co", "cdn-lfs-us-1.hf.co", "cdn-lfs-eu-1.hf.co", "cas-bridge.xethub.hf.co",
}
_API_QUERIES = {
    ("archive.ics.uci.edu", "/api/dataset"): {"id"},
    ("zenodo.org", "/api/records"): {"q", "size"},
    ("api.search.brave.com", "/res/v1/web/search"): {"q", "count"},
}


def validate_public_dataset_url(url: str, *, redirect: bool = False, metadata: bool = False,
                                allowed_host: str | None = None) -> None:
    """在来源录入及每次联网前限制协议、端口和平台域名。"""
    if any(ord(char) <= 32 or ord(char) == 127 for char in url) or "\\" in url:
        raise ValueError("公开数据集 URL 含无效字符")
    address = urlsplit(url)
    hosts = _HOSTS | _STORAGE_HOSTS if redirect else _HOSTS
    if allowed_host:
        hosts = hosts | {allowed_host}
    if metadata and address.path == "/res/v1/web/search":
        hosts = hosts | {"api.search.brave.com"}
    if (address.scheme != "https" or address.hostname not in hosts or address.username is not None
            or address.password is not None or address.port not in (None, 443) or address.fragment):
        raise ValueError("公开数据集需要来自受支持平台的匿名 HTTPS 文件链接")
    if not redirect:
        options = {("download", "true"), ("download", "1"), ("action", "download")}
        if metadata and (allowed := _API_QUERIES.get((address.hostname, address.path))):
            valid = all(key in allowed and len(value) <= 240
                        for key, value in parse_qsl(address.query, keep_blank_values=True))
        elif address.hostname == "huggingface.co" and address.path == "/api/datasets":
            valid = all(key in {"search", "limit"} for key, _ in parse_qsl(address.query, keep_blank_values=True))
        elif address.hostname == "huggingface.co" and address.path.startswith("/api/datasets/"):
            valid = all(item == ("blobs", "true") for item in parse_qsl(address.query, keep_blank_values=True))
        else:
            valid = all(item in options for item in parse_qsl(address.query, keep_blank_values=True))
        if not valid:
            raise ValueError("公开数据地址不接受鉴权或其他自定义查询参数")


def _check_endpoint(url: str, *, redirect: bool = False, metadata: bool = False, allowed_host=None) -> None:
    """连接前拒绝解析到非公网的下载端点。"""
    validate_public_dataset_url(url, redirect=redirect, metadata=metadata, allowed_host=allowed_host)
    addresses = socket.getaddrinfo(urlsplit(url).hostname, 443, type=socket.SOCK_STREAM)
    if not addresses or any(not ipaddress.ip_address(row[4][0]).is_global for row in addresses):
        raise ValueError("公开数据集端点未解析到公网")


class _DatasetRedirect(HTTPRedirectHandler):
    """仅允许有限次数的公开平台及其存储域跳转。"""

    max_redirections = 4
    max_repeats = 1

    def __init__(self, deadline: float, allowed_host=None) -> None:
        """让重定向共享当前下载或探测时限。"""
        self.deadline = deadline
        self.allowed_host = allowed_host

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        """在发出跳转请求前复查端点，探测请求仍使用 HEAD。"""
        if req.has_header("X-subscription-token"):
            raise ValueError("保护外部搜索的请求凭据")
        _check_endpoint(newurl, redirect=True, allowed_host=self.allowed_host)
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("公开数据源跳转超过时限")
        req.timeout = min(remaining, 5)
        request = super().redirect_request(req, fp, code, msg, headers, newurl)
        if request is not None:
            if req.get_method() == "HEAD":
                request.method = "HEAD"
            if req.has_header("Range"):
                request.add_unredirected_header("Range", req.get_header("Range"))
        return request


def open_public_dataset(url: str, deadline: float, *, method: str = "GET",
                        metadata: bool = False, headers: dict | None = None, allowed_host=None):
    """打开匿名数据请求，禁用隐式代理和内容压缩。"""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("公开数据源检查或下载超时")
    _check_endpoint(url, metadata=metadata, allowed_host=allowed_host)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("公开数据源解析超过时限")
    request = Request(url, method=method,
                      headers={"User-Agent": "AI-Scientist/1.0", "Accept-Encoding": "identity"})
    for key, value in (headers or {}).items():
        request.add_unredirected_header(key, value)
    return build_opener(ProxyHandler({}), _DatasetRedirect(deadline, allowed_host)).open(request, timeout=min(remaining, 5))


def dataset_size(headers, byte_limit: int, *, archive: bool = False) -> int | None:
    """过滤页面和未获明确选择的压缩包，并验证声明大小。"""
    invalid = {"text/html", "application/xhtml+xml", "application/gzip", "application/x-gzip", "application/x-tar"}
    if not archive:
        invalid.add("application/zip")
    if (headers.get_content_type() in invalid
            or headers.get("Content-Encoding", "identity").lower() != "identity"):
        raise ValueError("数据源返回网页、压缩包或不支持的内容编码")
    raw_size = headers.get("Content-Length")
    if raw_size is None:
        return None
    size = int(raw_size)
    if not 0 < size <= byte_limit:
        raise ValueError("公开数据集为空或超过文件容量额度")
    return size


def discover_sources(hypothesis: dict, evidence: list[dict], synthesis: dict, *, deadline: float,
                     byte_limit: int, task: dict | None = None, include_resolution: bool = False,
                     constraints_snapshot: dict | None = None):
    """通过统一解析器提供候选列表，保留旧调用入口。"""
    from .dataset_resolver import resolve_sources

    result = resolve_sources(hypothesis, evidence, task or {}, deadline=deadline, byte_limit=byte_limit,
                             get_metadata=get_dataset_metadata, probe=_probe, constraints_snapshot=constraints_snapshot)
    return result if include_resolution else result["candidates"]


def get_dataset_metadata(url: str, deadline: float, *, headers: dict | None = None):
    """以限定时限和容量读取官方 Provider 的结构化 API 响应。"""
    data = bytearray()
    with open_public_dataset(url, deadline, metadata=True, headers=headers) as response:
        while chunk := response.read1(64 * 1024):
            data.extend(chunk)
            if time.monotonic() >= deadline:
                raise TimeoutError("数据集元数据超过发现时限")
            if len(data) > 2_000_000:
                raise ValueError("数据集元数据超过容量限制")
    return json.loads(data)


def _probe(candidate: dict, file_type: str, byte_limit: int, deadline: float) -> dict:
    """优先 HEAD，在服务端不支持时只读取 Range GET 的一个字节。"""
    result = {key: value for key, value in candidate.items() if value is not None}
    from .dataset_providers import access_error

    result.update(source_id=candidate.get("source_id") or hashlib.sha256(candidate["url"].encode()).hexdigest()[:16],
                  file_type=file_type, status="UNAVAILABLE", access_status="PROBE_FAILED")
    try:
        declared = result.get("size_bytes")
        if type(declared) is int and not 0 < declared <= byte_limit:
            result["access_status"] = "SIZE_LIMIT"
            raise ValueError("仓库记录的文件大小超出额度")
        archive = candidate.get("container_format") == "zip"
        options = {"allowed_host": candidate["allowed_host"]} if candidate.get("allowed_host") else {}
        try:
            with open_public_dataset(candidate["url"], deadline, method="HEAD", **options) as response:
                if response.status != 200:
                    raise HTTPError(candidate["url"], response.status, "HEAD", response.headers, None)
                size = dataset_size(response.headers, byte_limit, archive=archive)
                result["probe_method"] = "HEAD"
        except HTTPError as head:
            if head.code not in {403, 405, 501}:
                raise
            head.close()
            result.update(probe_method="RANGE_GET", head_status="HEAD_UNSUPPORTED")
            with open_public_dataset(candidate["url"], deadline, headers={"Range": "bytes=0-0"}, **options) as response:
                if response.status not in {200, 206}:
                    raise HTTPError(candidate["url"], response.status, "Range GET", response.headers, None)
                size = dataset_size(response.headers, byte_limit, archive=archive)
                if response.status == 206:
                    match = re.fullmatch(r"bytes 0-0/([1-9][0-9]*)", response.headers.get("Content-Range", ""))
                    if not match:
                        raise ValueError("Range GET 返回无效的总文件长度")
                    size = int(match[1])
                    if size > byte_limit:
                        raise ValueError("公开数据集超出容量额度")
                if not response.read(1):
                    raise ValueError("公开数据集为空")
        if size is not None and type(declared) is int and size != declared:
            raise ValueError("探测大小与仓库元数据不一致")
        result.update(status="AVAILABLE", access_status="AVAILABLE", size_bytes=size if size is not None else declared)
    except (HTTPException, OSError, ValueError) as exc:
        code = getattr(exc, "code", None)
        if result["access_status"] != "SIZE_LIMIT":
            result["access_status"] = access_error(exc)
            if isinstance(exc, ValueError):
                if any(word in str(exc) for word in ("端点", "URL", "HTTPS")):
                    result["access_status"] = "REJECTED_UNSAFE_URL"
                elif "容量" in str(exc):
                    result["access_status"] = "SIZE_LIMIT"
        result["reason"] = ("需要授权或禁止匿名访问" if code in {401, 403} else
                            f"HTTP {code}" if code else str(exc)[:180] if isinstance(exc, ValueError)
                            else "公开数据源暂不可访问")
    return result
