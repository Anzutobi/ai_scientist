"""发现和探测受支持的开放数据文件，提供下载前的来源边界。"""
from __future__ import annotations

from http.client import HTTPException
import ipaddress
import hashlib
import json
import re
import socket
import time
from urllib.parse import parse_qsl, quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

DISCOVER = "discover:public"
_FORMATS = {"csv", "json", "jsonl"}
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
_HF_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_HF_REVISION = re.compile(r"[0-9a-f]{40}")
_URL = re.compile(r"""https://[^\s<>"'，。；）]+""")


def validate_public_dataset_url(url: str, *, redirect: bool = False, metadata: bool = False) -> None:
    """在来源录入及每次联网前限制协议、端口和平台域名。"""
    if any(ord(char) <= 32 or ord(char) == 127 for char in url) or "\\" in url:
        raise ValueError("公开数据集 URL 含无效字符")
    address = urlsplit(url)
    hosts = _HOSTS | _STORAGE_HOSTS if redirect else _HOSTS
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


def _check_endpoint(url: str, *, redirect: bool = False, metadata: bool = False) -> None:
    """连接前拒绝解析到非公网的下载端点。"""
    validate_public_dataset_url(url, redirect=redirect, metadata=metadata)
    addresses = socket.getaddrinfo(urlsplit(url).hostname, 443, type=socket.SOCK_STREAM)
    if not addresses or any(not ipaddress.ip_address(row[4][0]).is_global for row in addresses):
        raise ValueError("公开数据集端点未解析到公网")


class _DatasetRedirect(HTTPRedirectHandler):
    """仅允许有限次数的公开平台及其存储域跳转。"""

    max_redirections = 4
    max_repeats = 1

    def __init__(self, deadline: float) -> None:
        """让重定向共享当前下载或探测时限。"""
        self.deadline = deadline

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        """在发出跳转请求前复查端点，探测请求仍使用 HEAD。"""
        if req.has_header("X-subscription-token"):
            raise ValueError("保护外部搜索的请求凭据")
        _check_endpoint(newurl, redirect=True)
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("公开数据源跳转超过时限")
        req.timeout = min(remaining, 5)
        request = super().redirect_request(req, fp, code, msg, headers, newurl)
        if request is not None and req.get_method() == "HEAD":
            request.method = "HEAD"
        return request


def open_public_dataset(url: str, deadline: float, *, method: str = "GET",
                        metadata: bool = False, headers: dict | None = None):
    """打开匿名数据请求，禁用隐式代理和内容压缩。"""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("公开数据源检查或下载超时")
    _check_endpoint(url, metadata=metadata)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("公开数据源解析超过时限")
    request = Request(url, method=method,
                      headers={"User-Agent": "AI-Scientist/1.0", "Accept-Encoding": "identity"})
    for key, value in (headers or {}).items():
        request.add_unredirected_header(key, value)
    return build_opener(ProxyHandler({}), _DatasetRedirect(deadline)).open(request, timeout=min(remaining, 5))


def dataset_size(headers, byte_limit: int) -> int | None:
    """下载或探测时过滤页面及压缩包，并检查已声明的大小。"""
    if (headers.get_content_type() in {"text/html", "application/xhtml+xml", "application/zip",
                                      "application/gzip", "application/x-gzip", "application/x-tar"}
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
                     byte_limit: int) -> list[dict]:
    """在推荐前探测明确直链、关联文献和 Hub 搜索命中的结构化数据。"""
    dataset = hypothesis["generated_plan"]["dataset"]
    citations = set(hypothesis["related_evidence_ids"])
    references = [row for row in evidence if citations & {row.get("evidence_id"), row.get("paper_id")}]
    # 显式链接优先，其次是相关文献，再搜索文献中有名称的数据集。
    direct = [{"url": url, "license": dataset.get("license"), "version": dataset.get("revision"),
               "sha256": dataset.get("sha256")}
              for url in (dataset["source"], *dataset.get("fallback_sources", []))]
    if dataset["source"] == DISCOVER:
        direct = [
            {"url": found.rstrip(").,]"), "paper_ref": row.get("paper_id") or row.get("evidence_id")}
            for row in references for found in _URL.findall(json.dumps(row, ensure_ascii=False))
        ]
    sources = []
    seen = set()
    for candidate in direct:
        url = candidate["url"]
        if (len(seen) >= 8 or not url.startswith("https://") or url in seen
                or (dataset["source"] == DISCOVER
                    and not url.split("?", 1)[0].lower().endswith("." + dataset["format"]))):
            continue
        seen.add(url)
        sources.append(_probe(candidate, dataset["format"], byte_limit, deadline))
    if dataset["source"] == DISCOVER and not any(item["status"] == "AVAILABLE" for item in sources):
        for candidate in _hub_sources(dataset, references, synthesis, deadline):
            if len(sources) >= 8:
                break
            if candidate["url"] not in seen:
                seen.add(candidate["url"])
                sources.append(_probe(candidate, dataset["format"], byte_limit, deadline))
    return sources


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


def _metadata(path: str, deadline: float):
    """供旧 Hub 发现调用，委托共享元数据入口。"""
    return get_dataset_metadata("https://huggingface.co" + path, deadline)


def _hub_sources(dataset: dict, references: list[dict], synthesis: dict, deadline: float):
    """按候选数据名称检索 Hugging Face，并将文件 URL 固定到仓库提交。"""
    refs = {}
    for row in references:
        for repo in re.findall(r"https://huggingface\.co/datasets/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)",
                               json.dumps(row, ensure_ascii=False)):
            refs.setdefault(repo, row.get("paper_id") or row.get("evidence_id"))
    name = dataset["ref"].strip()
    if _HF_REPO.fullmatch(name):
        refs.setdefault(name, None)
    names = [name, *(item for item in synthesis.get("datasets", []) if isinstance(item, str)
                     and name.casefold() in item.casefold())]
    for name in list(dict.fromkeys(names))[:3]:
        if time.monotonic() >= deadline or len(refs) >= 4:
            break
        try:
            results = _metadata("/api/datasets?" + urlencode({"search": name[:100], "limit": 3}), deadline)
        except (HTTPException, OSError, ValueError):
            continue
        for row in results if isinstance(results, list) else ():
            repo = row.get("id") if isinstance(row, dict) else None
            if isinstance(repo, str) and _HF_REPO.fullmatch(repo):
                refs.setdefault(repo, None)
    for repo, paper_ref in list(refs.items())[:4]:
        if not _HF_REPO.fullmatch(repo) or any(part in {".", ".."} for part in repo.split("/")):
            continue
        try:
            info = _metadata(f"/api/datasets/{repo}?blobs=true", deadline)
        except (HTTPException, OSError, ValueError):
            continue
        if not isinstance(info, dict) or info.get("private") or info.get("gated"):
            continue
        revision = info.get("sha")
        card = info.get("cardData")
        license_id = card.get("license") if isinstance(card, dict) else None
        if (not isinstance(revision, str) or not _HF_REVISION.fullmatch(revision)
                or not isinstance(license_id, str) or not license_id.strip()):
            continue
        siblings = info.get("siblings")
        if not isinstance(siblings, list):
            continue
        for file in siblings:
            path = file.get("rfilename") if isinstance(file, dict) else None
            if (not isinstance(path, str) or not path.lower().endswith("." + dataset["format"])
                    or any(part in {"", ".", ".."} for part in path.split("/"))):
                continue
            lfs = file.get("lfs")
            checksum = lfs.get("sha256") if isinstance(lfs, dict) else None
            yield {"url": f"https://huggingface.co/datasets/{repo}/resolve/{revision}/{quote(path, safe='/')}",
                   "paper_ref": paper_ref, "version": revision, "license": license_id,
                   "size_bytes": file.get("size") if type(file.get("size")) is int else None,
                   "sha256": checksum if isinstance(checksum, str) and
                   re.fullmatch(r"[0-9a-fA-F]{64}", checksum) else None}


def _probe(candidate: dict, file_type: str, byte_limit: int, deadline: float) -> dict:
    """保留轻量 HEAD 核验及可供调度参考的最小来源元数据。"""
    result = {key: value for key, value in candidate.items() if value is not None}
    result.update(source_id=hashlib.sha256(candidate["url"].encode("utf-8")).hexdigest()[:16],
                  file_type=file_type, status="UNAVAILABLE")
    try:
        declared = result.get("size_bytes")
        if type(declared) is int and not 0 < declared <= byte_limit:
            raise ValueError("仓库记录的文件大小超出额度")
        with open_public_dataset(candidate["url"], deadline, method="HEAD") as response:
            if response.status != 200:
                raise ValueError("数据源未返回完整文件")
            size = dataset_size(response.headers, byte_limit)
        if size is not None and type(declared) is int and size != declared:
            raise ValueError("探测大小与仓库元数据不一致")
        result.update(status="AVAILABLE", size_bytes=size if size is not None else declared)
    except (HTTPException, OSError, ValueError) as exc:
        code = getattr(exc, "code", None)
        result["reason"] = ("需要授权或禁止匿名访问" if code in {401, 403} else
                            f"HTTP {code}" if code else str(exc)[:180] if isinstance(exc, ValueError)
                            else "公开数据源暂不可访问")
    return result
