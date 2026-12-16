"""发现和探测受支持的开放数据文件，提供下载前的来源边界。"""
from __future__ import annotations

from contextlib import contextmanager
from http.client import HTTPException
import os
import ipaddress
import hashlib
import json
import re
import socket
import ssl
import time
from urllib.error import HTTPError
from urllib.parse import parse_qsl, urljoin, urlsplit

from urllib3.connection import HTTPSConnection
from urllib3.exceptions import HTTPError as TransportError, TimeoutError as TransportTimeout
from urllib3.util import parse_url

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
    ("en.wikipedia.org", "/w/api.php"): {"action", "namespace", "search", "limit", "format", "redirects"},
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
    if metadata and (address.hostname, address.path) in _API_QUERIES:
        hosts = hosts | {address.hostname}
    if (address.scheme != "https" or address.hostname not in hosts or address.username is not None
            or address.password is not None or address.port not in (None, 443) or address.fragment):
        raise ValueError("公开数据集需要来自受支持平台的匿名 HTTPS 文件链接")
    if not redirect or address.hostname not in _STORAGE_HOSTS:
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


def _check_endpoint(url: str, *, redirect=False, metadata=False, allowed_host=None) -> list[str]:
    """获得实际连接使用的公网 IP，拒绝混合公网与非公网的 DNS 结果。"""
    validate_public_dataset_url(url, redirect=redirect, metadata=metadata, allowed_host=allowed_host)
    addresses = {ipaddress.ip_address(row[4][0])
                 for row in socket.getaddrinfo(urlsplit(url).hostname, 443, type=socket.SOCK_STREAM)}
    public_ips = [getattr(ip, "ipv4_mapped", None) or ip for ip in addresses]
    if not public_ips or any(not ip.is_global or ip.is_multicast or ip.is_reserved for ip in public_ips):
        raise ValueError("公开数据集端点未解析到公网")
    return [str(ip) for ip in sorted(addresses, key=lambda ip: (ip.version, int(ip)))]


def _proxy():
    """读取部署者显式配置的匿名 CONNECT 代理。"""
    url = os.environ.get("SCIENTIST_DATASET_PROXY", "").strip()
    if not url:
        return None
    parsed = urlsplit(url)
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.path not in {"", "/"} or parsed.query or parsed.fragment):
        raise ValueError("数据集代理必须使用匿名 HTTP(S) 地址")
    return parse_url(url)


def _redirect_allowed(origin: str, target: str) -> bool:
    """只允许同主机与登记的平台存储关系。"""
    if origin == target:
        return True
    families = ({"openml.org", "www.openml.org", "data.openml.org"},
                {"huggingface.co", *_STORAGE_HOSTS},
                {"raw.githubusercontent.com", "media.githubusercontent.com"}, {"osf.io", "files.osf.io"})
    return any(origin in family and target in family for family in families)


def _connect_dataset(address, ips, proxy, deadline, method, headers):
    """连接已校验 IP，保留目标域名的 TLS 身份及 Host。"""
    path = address.path or "/"
    if address.query:
        path += "?" + address.query
    last_error = None
    for ip in ips:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("公开数据请求超过时限")
        host = address.hostname
        conn = HTTPSConnection(proxy.host if proxy else ip,
                               (proxy.port or (443 if proxy.scheme == "https" else 80)) if proxy else 443,
                               timeout=min(remaining, 5), proxy=proxy, cert_reqs=ssl.CERT_REQUIRED,
                               ssl_context=ssl.create_default_context(), server_hostname=host, assert_hostname=host)
        if proxy:
            conn.set_tunnel(ip, 443, scheme=proxy.scheme)
        try:
            conn.request(method, path, headers={**headers, "Host": address.netloc},
                         preload_content=False, decode_content=False, enforce_content_length=True)
            return conn, conn.getresponse()
        except (OSError, HTTPException, TransportError) as exc:
            conn.close()
            last_error = exc
    if isinstance(last_error, (TimeoutError, TransportTimeout)):
        raise TimeoutError("公开数据端点连接或读取超时") from last_error
    raise OSError("公开数据端点连接失败") from last_error


@contextmanager
def open_public_dataset(url: str, deadline: float, *, method: str = "GET",
                        metadata: bool = False, headers: dict | None = None, allowed_host=None):
    """按同一安全策略处理探测、下载、代理和每次重定向。"""
    original = urlsplit(url).hostname
    proxy = _proxy()
    request_headers = {"User-Agent": "AI-Scientist/1.0", "Accept-Encoding": "identity", "Connection": "close"}
    for name, value in (headers or {}).items():
        if name.casefold() == "range" and value == "bytes=0-0":
            request_headers[name] = value
        elif name.casefold() == "x-subscription-token" and metadata and original == "api.search.brave.com":
            request_headers[name] = value
    seen = set()
    for attempt in range(5):
        if time.monotonic() >= deadline:
            raise TimeoutError("公开数据源检查或下载超时")
        if url in seen:
            raise ValueError("数据 URL 重定向重复")
        seen.add(url)
        ips = _check_endpoint(url, redirect=bool(attempt), metadata=metadata, allowed_host=allowed_host)
        address = urlsplit(url)
        if not _redirect_allowed(original, address.hostname):
            raise ValueError("数据 URL 跳转目标缺少来源关系")
        conn, response = _connect_dataset(address, ips, proxy, deadline, method, request_headers)
        try:
            if response.status in {301, 302, 303, 307, 308}:
                location = response.headers.get("Location")
                if not location or original == "api.search.brave.com":
                    raise ValueError("数据 URL 含不允许的跳转")
                url = urljoin(url, location)
                continue
            if response.status >= 400:
                raise HTTPError(url, response.status, response.reason, response.headers, None)
            yield response
            return
        except TransportTimeout as exc:
            raise TimeoutError("公开数据端点读取超时") from exc
        except TransportError as exc:
            raise OSError("公开数据端点读取中断") from exc
        finally:
            response.close()
            conn.close()
    raise ValueError("数据 URL 重定向次数超限")


def dataset_size(headers, byte_limit: int, *, archive: bool = False) -> int | None:
    """过滤页面和未获明确选择的压缩包，并验证声明大小。"""
    invalid = {"text/html", "application/xhtml+xml", "application/gzip", "application/x-gzip", "application/x-tar"}
    if not archive:
        invalid.add("application/zip")
    content_type = headers.get("Content-Type", "").split(";", 1)[0].strip().casefold()
    if (content_type in invalid | {"application/pdf"}
            or headers.get("Content-Encoding", "identity").lower() != "identity"):
        raise ValueError("UNSUPPORTED_CONTENT_TYPE · 数据源返回网页、归档或不支持的内容编码")
    raw_size = headers.get("Content-Length")
    if raw_size is None:
        return None
    size = int(raw_size)
    if size == 0:
        raise ValueError("DOWNLOAD_FAILED · 公开数据集为空")
    if not 0 < size <= byte_limit:
        raise ValueError("SIZE_LIMIT · 公开数据集超过文件容量额度")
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
                elif "UNSUPPORTED_CONTENT_TYPE" in str(exc):
                    result["access_status"] = "UNSUPPORTED_CONTENT_TYPE"
        result["reason"] = ("需要授权或禁止匿名访问" if code in {401, 403} else
                            f"HTTP {code}" if code else str(exc)[:180] if isinstance(exc, ValueError)
                            else "公开数据源暂不可访问")
    return result
