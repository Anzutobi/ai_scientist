
"""独立查询公开数据集平台，把官方元数据转换为解析器候选。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
from http.client import HTTPException
import os
from pathlib import PurePosixPath
import re
import time
from urllib.error import HTTPError
from urllib.parse import quote, urlencode, urlsplit

from .dataset_catalog import DATASETS, dataset_name_key

UCI = "https://archive.ics.uci.edu"
OPENML = "https://www.openml.org"
HUB = "https://huggingface.co"
ZENODO = "https://zenodo.org"
FORMATS = {"csv", "tsv", "json", "jsonl", "arff", "parquet"}
HUB_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
RESULT_LIMIT = 4


def access_error(error: BaseException) -> str:
    """把请求故障转换为可追溯状态。"""
    if isinstance(error, HTTPError):
        return {401: "AUTH_REQUIRED", 403: "FORBIDDEN", 404: "NOT_FOUND",
                408: "TIMEOUT", 429: "RATE_LIMITED"}.get(error.code, "PROBE_FAILED")
    if isinstance(error, TimeoutError) or isinstance(getattr(error, "reason", None), TimeoutError):
        return "TIMEOUT"
    return "PROBE_FAILED"


def _file_format(location: str | None) -> str | None:
    """按文件名识别已知格式，归档的实际数据格式由成员决定。"""
    if not location:
        return None
    suffix = PurePosixPath(urlsplit(location).path).suffix.lower().lstrip(".")
    return {"pq": "parquet", "ndjson": "jsonl"}.get(suffix, suffix or None)


def license_key(name: str | None) -> str:
    """对齐常见许可证标识与官方许可证 URI。"""
    if not isinstance(name, str):
        return ""
    value = name.strip().casefold()
    cc = re.fullmatch(r"https?://creativecommons\.org/(?:licenses/([a-z-]+)|publicdomain/(zero))/(\d\.\d)/?", value)
    if cc:
        return f"cc-{cc[1]}-{cc[3]}" if cc[1] else f"cc0-{cc[3]}"
    return re.sub(r"[\s_]+", "-", value)


def license_status(name: str | None) -> str:
    """按精确的标准标识识别开放或明确受限的许可。"""
    key = license_key(name)
    if (key in {"restricted", "proprietary", "all-rights-reserved", "non-commercial", "noncommercial", "research-only"}
            or re.fullmatch(r"cc-by-(?:nc(?:-sa|-nd)?|nd)(?:-[1-4]\.\d)?", key)):
        return "LICENSE_RESTRICTED"
    if (key in {"public-domain", "cc0", "cc0-1.0", "pddl-1.0", "pddl", "mit", "bsd-2-clause",
                "bsd-3-clause", "apache-2.0", "odc-by-1.0", "odc-by", "odbl-1.0"}
            or re.fullmatch(r"cc-by(?:-sa)?-(?:1\.0|2\.[05]|3\.0|4\.0)", key)):
        return "VERIFIED"
    return "LICENSE_UNVERIFIED"


def _candidate(provider: str, identifier: str, name: str, **info) -> dict:
    """同时提供稳定的文件身份和旧版工作流消费的字段。"""
    canonical = info.get("canonical_dataset_id", f"{provider}:{identifier}")
    url = info.get("url")
    if url:
        parsed = urlsplit(url)
        if parsed.username or parsed.password or any(
            token not in {"download=1", "download=true", "action=download"} for token in parsed.query.split("&") if token
        ):
            url = None
    version = info.get("revision") or info.get("version")
    file_type = info.get("file_type") or _file_format(url)
    evidence = info.get("license_evidence") or (info.get("landing_page") if provider in {"uci", "zenodo", "openml", "huggingface", "sklearn"} else None)
    license_state = license_status(info.get("license"))
    if license_state == "VERIFIED" and not evidence:
        license_state = "LICENSE_UNVERIFIED"
    identity = [provider, identifier, version, url, info.get("container_member")]
    source_id = hashlib.sha256(repr(identity).encode()).hexdigest()[:16]
    return {
        **info, "source_id": source_id, "canonical_dataset_id": canonical, "provider": provider,
        "provider_dataset_id": identifier, "name": name, "url": url, "download_url": url,
        "format": file_type, "file_type": file_type, "version": version,
        "license_status": license_state, "license_evidence": evidence,
        "access_status": info.get("access_status", "METADATA_ONLY"), "status": "METADATA_ONLY",
        "format_status": "SUPPORTED" if file_type in FORMATS else "UNSUPPORTED_FORMAT",
        "identity_status": "UNRESOLVED", "warnings": info.get("warnings", []),
    }


def match_evidence(query: str, row: dict) -> dict:
    """区分官方身份依据、登记别名和仅用于召回的名称相似性。"""
    identity = row.get("canonical_dataset_id")
    provider_identity = row.get("provider_dataset_id")
    provider = row["provider"]
    name = row["name"]
    key = query.strip().casefold()
    exact_provider = f"{'hf' if provider == 'huggingface' else provider}:{provider_identity}"
    registered = [item for item in DATASETS if item["canonical_id"] == identity]
    query_key = dataset_name_key(query)
    if key == exact_provider.casefold() or provider == "huggingface" and key == str(provider_identity).casefold():
        kind, confidence = "EXACT_PROVIDER_ID", 1.0
    elif key == str(identity).casefold() or row.get("doi") and key == "doi:" + row["doi"].casefold():
        kind, confidence = "EXACT_CANONICAL_ID", 1.0
    elif query_key and query_key == dataset_name_key(name.rsplit("/", 1)[-1]):
        kind, confidence = "EXACT_NAME", 0.95
    elif query_key and any(query_key == dataset_name_key(alias)
                           for item in registered for alias in (item["name"], item["dataset_id"], *item["aliases"])):
        kind, confidence = "REGISTERED_ALIAS", 0.9
    elif _match_score(query, name):
        kind, confidence = "TOKEN_RETRIEVAL", 0.5
    else:
        kind, confidence = "UNVERIFIED_MATCH", 0.0
    return {"match_type": kind, "confidence": confidence, "matched_query": query, "matched_name": name,
            "provider_dataset_id": provider_identity, "canonical_dataset_id": identity, "reason": kind}


def _match_score(query: str, name: str) -> int:
    """为目录检索保留符合名称或完整关键词的候选。"""
    target, available = set(dataset_name_key(query)), set(dataset_name_key(name))
    if target == available:
        return 2
    return int(bool(target) and target <= available)


def _field(name: str, role: str, kind: str | None, **details) -> dict:
    """保留官方命名、字段角色、类型及可用描述。"""
    role = {"other": "metadata"}.get(role, role)
    if role not in {"id", "feature", "target", "ignore", "metadata"}:
        role = "unknown"
    return {"name": name, "role": role, "type": kind or "unknown", **details}


def _uci(query: str, deadline: float, get) -> list[dict]:
    """从 UCI 目录发现同名身份，再查每个 ID 的官方变量和下载入口。"""
    precise = re.fullmatch(r"(?:uci(?::|\s+(?:dataset\s+)?id\s*)?)\s*(\d+)", query, re.I)
    if precise:
        ids = [int(precise[1])]
    else:
        catalog = get(UCI + "/api/datasets/list", deadline).get("data", [])
        matches = [row for row in catalog if _match_score(query, str(row.get("name", "")))]
        matches.sort(key=lambda row: -_match_score(query, row["name"]))
        ids = [int(row["id"]) for row in matches[:RESULT_LIMIT]]
    results = []
    for identifier in ids:
        payload = get(UCI + "/api/dataset?" + urlencode({"id": identifier}), deadline)
        row = payload.get("data") or {}
        if payload.get("status") != 200 or str(row.get("uci_id")) != str(identifier):
            continue
        known = next((item for item in DATASETS if item["canonical_id"] == f"uci:{identifier}"
                      and (item.get("doi") or "").casefold() == str(row.get("dataset_doi", "")).casefold()), {})
        # UCI 的 JSON 当前可能省略许可证。已核实的公开目录按精确 DOI 补充。
        fields = [_field(value["name"], str(value.get("role") or "unknown").lower(), value.get("type"),
                         description=value.get("description"), units=value.get("units"),
                         missing=value.get("missing_values"))
                  for value in row.get("variables", []) if isinstance(value.get("name"), str)]
        url = row.get("data_url")
        member = row.get("container_member")
        container = "zip" if _file_format(url) == "zip" else None
        results.append(_candidate(
            "uci", str(identifier), row["name"], url=url, landing_page=row.get("repository_url") or f"{UCI}/dataset/{identifier}",
            file_type=_file_format(member) if container else _file_format(url),
            container_format=container, container_member=member,
            doi=row.get("dataset_doi"), license=row.get("license") or known.get("license"),
            updated_at=row.get("last_updated"), task_types=[x.casefold() for x in row.get("tasks", [])],
            rows=row.get("num_instances"), feature_count=row.get("num_features"),
            fields=fields, target_classes=known.get("upstream_target_classes"),
            domains=known.get("domains", []), modalities=["tabular"],
        ))
    return results


def _openml(query: str, deadline: float, get) -> list[dict]:
    """锁定 OpenML 数据集 ID、版本及官方下载文件。"""
    precise = re.fullmatch(r"openml:\s*(\d+)", query, re.I)
    listing = {}
    api = OPENML + "/api/v1/json/data"
    if precise:
        ids = [precise[1]]
    else:
        name = re.sub(r"\s+", "_", query.strip())
        payload = get(f"{api}/list/data_name/{quote(name, safe='')}/limit/{RESULT_LIMIT}", deadline)
        listing = {str(row["did"]): row for row in payload.get("data", {}).get("dataset", [])[:RESULT_LIMIT]
                   if row.get("status") == "active"}
        ids = list(listing)
    results = []
    for identifier in ids:
        row = get(f"{api}/{identifier}", deadline).get("data_set_description", {})
        if str(row.get("id")) != identifier or not row.get("version"):
            continue
        url = row.get("url")
        try:
            payload = get(f"{api}/features/{identifier}", deadline)
        except (OSError, HTTPException, ValueError):
            payload = {}
        roles = {"is_target": "target", "is_row_identifier": "id", "is_ignore": "ignore"}
        fields = [_field(value["name"],
                         next((role for key, role in roles.items() if str(value.get(key)).lower() == "true"),
                              "feature"), value.get("data_type"))
                  for value in payload.get("data_features", {}).get("feature", []) if "name" in value]
        if not fields and row.get("default_target_attribute"):
            fields = [_field(name.strip(), "target", None) for name in row["default_target_attribute"].split(",")]
        qualities = {entry["name"]: entry.get("value") for entry in listing.get(identifier, {}).get("quality", [])}
        results.append(_candidate(
            "openml", identifier, row["name"], version=str(row["version"]), url=url,
            landing_page=f"{OPENML}/d/{identifier}", file_type=str(row.get("format", "")).lower() or _file_format(url),
            fields=fields, license=row.get("licence") or row.get("license"), md5=row.get("md5_checksum"),
            updated_at=row.get("upload_date"), rows=qualities.get("NumberOfInstances"),
            feature_count=qualities.get("NumberOfFeatures"), quality=qualities, modalities=["tabular"],
        ))
    return results


def _hub(query: str, deadline: float, get) -> list[dict]:
    """解析 Hub 仓库提交及文件清单，保留多文件问题供统一消歧。"""
    name = query.removeprefix("hf:")
    if HUB_REPO.fullmatch(name):
        repos = [name]
    else:
        rows = get(HUB + "/api/datasets?" + urlencode({"search": name, "limit": RESULT_LIMIT}), deadline)
        repos = [row["id"] for row in rows[:RESULT_LIMIT] if isinstance(row.get("id"), str)]
    results = []
    for repo in repos:
        if not HUB_REPO.fullmatch(repo) or any(part in {".", ".."} for part in repo.split("/")):
            continue
        row = get(f"{HUB}/api/datasets/{repo}?blobs=true", deadline)
        revision = row.get("sha")
        card = row.get("cardData") or {}
        common = {"revision": revision, "landing_page": f"{HUB}/datasets/{repo}", "license": card.get("license"),
                  "updated_at": row.get("lastModified")}
        if row.get("private") or row.get("gated") or not re.fullmatch(r"[0-9a-f]{40}", str(revision)):
            candidate = _candidate("huggingface", repo, repo, **common)
            if row.get("private") or row.get("gated"):
                candidate.update(access_status="AUTH_REQUIRED", status="AUTH_REQUIRED")
            results.append(candidate)
            continue
        for file in row.get("siblings", []):
            path = file.get("rfilename")
            if not isinstance(path, str) or any(part in {"", ".", ".."} for part in path.split("/")):
                continue
            file_type = _file_format(path)
            if file_type not in FORMATS | {"zip"}:
                continue
            url = f"{HUB}/datasets/{repo}/resolve/{revision}/{quote(path, safe='/')}"
            checksum = (file.get("lfs") or {}).get("sha256")
            results.append(_candidate(
                "huggingface", repo, repo, url=url, file_type=file_type, file_name=path, size_bytes=file.get("size"),
                sha256=checksum if re.fullmatch(r"[0-9a-fA-F]{64}", str(checksum)) else None,
                **common,
            ))
            if len(results) >= 12:
                return results
    return results


def _zenodo(query: str, deadline: float, get) -> list[dict]:
    """读取 Zenodo 某次发布的 DOI、许可证及公开文件清单。"""
    precise = re.fullmatch(r"zenodo:\s*(\d+)", query, re.I)
    if precise:
        rows = [get(f"{ZENODO}/api/records/{precise[1]}", deadline)]
    else:
        title = query.replace('"', '').replace('\\', '')
        query_string = urlencode({"q": f'resource_type.type:dataset AND title:"{title}"', "size": RESULT_LIMIT})
        rows = get(f"{ZENODO}/api/records?{query_string}", deadline).get("hits", {}).get("hits", [])
    results = []
    for row in rows[:RESULT_LIMIT]:
        metadata = row.get("metadata") or {}
        if not row.get("id") or not metadata.get("title"):
            continue
        identifier = str(row["id"])
        license_data = metadata.get("license")
        if isinstance(license_data, dict):
            license_data = license_data.get("id")
        common = {"version": metadata.get("version") or identifier, "doi": row.get("doi") or metadata.get("doi"),
                  "landing_page": f"{ZENODO}/records/{identifier}", "license": license_data,
                  "published_at": metadata.get("publication_date")}
        files = row.get("files", [])
        for file in files[:12]:
            name = file.get("key") or file.get("filename")
            url = (file.get("links") or {}).get("content") or (file.get("links") or {}).get("self")
            kind = _file_format(name)
            if not url or kind not in FORMATS | {"zip"}:
                continue
            checksum = str(file.get("checksum", ""))
            results.append(_candidate(
                "zenodo", identifier, metadata["title"], url=url, size_bytes=file.get("size"), file_name=name,
                file_type=kind, sha256=checksum.removeprefix("sha256:") if checksum.startswith("sha256:") else None,
                **common,
            ))
        if not any(item["provider_dataset_id"] == identifier for item in results):
            result = _candidate("zenodo", identifier, metadata["title"], **common)
            if metadata.get("access_right") in {"restricted", "closed", "embargoed"}:
                result.update(status="FORBIDDEN", access_status="FORBIDDEN")
            results.append(result)
    return results


class WebSearchProvider:
    """通过可选 Brave Search API 提供落地页线索，候选下载仍由 Resolver 核验。"""

    def search(self, query: str, deadline: float, get, *, suffix: str = " dataset") -> tuple[str, list[dict]]:
        """使用显式部署凭据查找公开索引。"""
        key = os.environ.get("SCIENTIST_DATASET_WEB_SEARCH_API_KEY", "").strip()
        if not key:
            return "NOT_CONFIGURED", []
        url = "https://api.search.brave.com/res/v1/web/search?" + urlencode({"q": query + suffix, "count": 4})
        payload = get(url, deadline, headers={"X-Subscription-Token": key})
        matches = []
        for index, row in enumerate(payload.get("web", {}).get("results", [])[:4], 1):
            page = row.get("url", "")
            parsed = urlsplit(page)
            if parsed.scheme == "https" and parsed.hostname and not (parsed.username or parsed.password or parsed.query):
                matches.append(_candidate("web", str(index), str(row.get("title", ""))[:200], landing_page=page))
        return ("FOUND" if matches else "NOT_FOUND"), matches


def search_providers(query: str, deadline: float, get, *, offline: bool = False,
                     no_paid_apis: bool = False) -> dict:
    """并行查询适用平台，记录独立状态、证据与耗时。"""
    searches = {"uci": _uci, "openml": _openml, "huggingface": _hub, "zenodo": _zenodo,
                "web": WebSearchProvider().search}
    specific = re.match(r"^(uci|openml|hf|zenodo):", query, re.I)
    forced = {"hf": "huggingface"}.get(specific[1].lower(), specific[1].lower()) if specific else None

    def query_provider(name, search):
        started = time.monotonic()
        details = {}
        if offline:
            status, rows = "OFFLINE", []
        elif name == "web" and no_paid_apis:
            status, rows = "DISABLED_BY_POLICY", []
        elif forced and forced != name:
            status, rows = "NOT_REQUESTED", []
        else:
            try:
                provider_deadline = min(deadline, started + 5)
                if provider_deadline <= started:
                    raise TimeoutError
                candidates = search(query, provider_deadline, get)
                status, rows = candidates if name == "web" else ("FOUND" if candidates else "NOT_FOUND", candidates)
            except (HTTPException, OSError, ValueError, TypeError, KeyError, AttributeError) as error:
                status, rows = access_error(error), []
                if isinstance(error, HTTPError):
                    details["http_status"] = error.code
                    if error.headers and (retry := error.headers.get("Retry-After")):
                        details["retry_after"] = str(retry)[:50]
                    error.close()
        return {"status": status, "candidates": [
            {**row, "match_evidence": match_evidence(query, row)} for row in rows
        ], "elapsed_seconds": round(time.monotonic() - started, 4), **details}

    if forced or offline:
        return {name: query_provider(name, search) for name, search in searches.items()}
    with ThreadPoolExecutor(max_workers=len(searches)) as pool:
        futures = {name: pool.submit(query_provider, name, search) for name, search in searches.items()}
        return {name: future.result() for name, future in futures.items()}
