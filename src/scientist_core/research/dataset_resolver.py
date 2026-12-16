
"""解析用户数据约束，筛选候选并冻结本次研究的具体数据文件。"""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import PurePosixPath
import re
import time
from urllib.parse import urlsplit, urlunsplit

from .catalog import load_dataset_bundle
from .dataset_constraints import dataset_digest, parse_dataset_constraints, task_dataset_digest, text_urls
from .dataset_catalog import EQUIVALENCE_CONFIGS, dataset_catalog, dataset_name_key, find_datasets
from .dataset_equivalence import verify_equivalence
from .dataset_formats import format_supported, records
from .dataset_pages import page_candidates
from .dataset_providers import FORMATS, _candidate, _file_format, license_key, match_evidence, search_providers

def builtin_equivalence(ref: str) -> dict | None:
    """通过 Catalog 声明和实际数据验证可本地加载的等价表示。"""
    config = EQUIVALENCE_CONFIGS.get(ref)
    if not config:
        return None
    local = load_dataset_bundle(ref)
    names = [*local.feature_names, "target"]
    artifact = config["upstream_fixture"]
    identities = {"canonical_dataset_id": config["canonical_dataset_id"]}
    classes = {str(index): str(label) for index, label in enumerate(local.target_names)}
    result = verify_equivalence(
        config, {**identities, **config["upstream"]}, {**identities, **config["representation"], "target_classes": classes},
        records(artifact, {"format": "csv"}),
        (dict(zip(names, [*row, label], strict=True)) for row, label in
         zip(local.data.tolist(), local.target.tolist(), strict=True)),
        upstream_file=artifact,
    )
    return result


def _url_identity(url: str) -> str | None:
    """从已知官方路径提取数据身份，避免把文件名当作发布号。"""
    parsed = urlsplit(url)
    for provider, pattern, host in (
        ("uci", r"/(?:dataset|static/public)/(\d+)(?:/|$)", "archive.ics.uci.edu"),
        ("openml", r"/(?:d|dataset)/(\d+)(?:/|$)", "openml.org"),
        ("zenodo", r"/(?:api/)?records/(\d+)(?:/|$)", "zenodo.org"),
        ("hf", r"/datasets/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)(?:/|$)", "huggingface.co"),
    ):
        if parsed.hostname in {host, f"www.{host}"} and (match := re.match(pattern, parsed.path)):
            return f"{provider}:{match[1]}"
    return None


def dataset_request(hypothesis: dict, task: dict, snapshot: dict | None = None) -> dict:
    """组合冻结的原始约束与 Planner 的候选检索提示。"""
    config = hypothesis["generated_plan"]
    dataset = config["dataset"]
    snapshot = snapshot or parse_dataset_constraints(task)
    if snapshot["task_sha256"] != task_dataset_digest(task):
        raise ValueError("CONSTRAINT_CONFLICT · 用户约束快照和冻结任务不一致")
    values = {}
    identity_groups = {}
    for rule in snapshot["rules"]:
        kind, value = rule["kind"], rule["value"]
        values.setdefault(kind, set()).add(value)
        if kind == "require_identity":
            identity_groups.setdefault(rule["evidence"], set()).add(value)
    hard = set.intersection(*identity_groups.values()) if identity_groups else set()
    original_hard = set(hard)
    excluded = values.get("exclude_identity", set())
    confirmation = snapshot.get("user_confirmation") or {}
    confirmed_source = confirmation.get("source") if isinstance(confirmation, dict) else None
    confirmed_identity = confirmation.get("identity") if isinstance(confirmation, dict) else None
    confirmed = bool(confirmed_source or confirmed_identity)
    sources = values.get("source", set())
    if confirmed_source:
        sources = {confirmed_source}
    confirmation_conflict = False
    if confirmed_identity:
        confirmation_conflict = bool((hard and confirmed_identity not in hard)
                                     or confirmed_identity in excluded)
        hard = {confirmed_identity}
    ambiguous_group = any(len(group) > 1 and len(re.findall(
        r"\b(?:uci|openml|zenodo|hf)\b", evidence, re.I)) > 1 and
        not re.search(r"或|\bor\b", evidence, re.I) for evidence, group in identity_groups.items())
    singles = ("revision", "sha256", "file", "target", "format", "license", "alternative")
    conflicting = (any(len(values.get(key, ())) > 1 for key in singles)
                    or len(sources) > 1 or (identity_groups and not original_hard - excluded)
                    or confirmation_conflict
                   or bool(values.get("require_provider", set()) and
                           not values["require_provider"] - values.get("exclude_provider", set())))
    source = next(iter(sources)) if len(sources) == 1 else None
    fmt = next(iter(values.get("format", ())), None)
    file_name = next(iter(values.get("file", ())), None)
    revision = next(iter(values.get("revision", ())), None)
    sha256 = next(iter(values.get("sha256", ())), None)
    if task.get("dataset_input"):
        declared = task["dataset_input"]
        conflicting |= fmt not in {None, declared["format"]} or sha256 not in {None, declared["sha256"]}
    return {
        "requested_ref": (str(confirmation.get("ref") or dataset["ref"]).strip()
                          if confirmed else str(dataset["ref"]).strip()),
        "requested_source": dataset["source"],
        "identities": sorted(hard - excluded), "excluded_identities": sorted(excluded),
        "identity_provenance": ("USER_CONFIRMED_IDENTITY" if confirmed_identity
                                else "USER_EXPLICIT_IDENTITY" if hard else None),
        "preferences": sorted(values.get("prefer_identity", set()) - excluded - hard),
        "required_providers": sorted(values.get("require_provider", set())),
        "preferred_providers": sorted(values.get("prefer_provider", set()) - values.get("exclude_provider", set())),
        "excluded_providers": sorted(values.get("exclude_provider", set())),
        "source_lock": source, "url": source if source and source.startswith(("https://", "http://")) else None,
        "url_ambiguous": len(sources) > 1, "revision": revision, "sha256": sha256, "file_name": file_name,
        "target": next(iter(values.get("target", ())), None), "required_format": fmt,
        "license_requirement": next(iter(values.get("license", ())), None),
        "alternative": next(iter(values.get("alternative", ())), None),
        "alternative_domains": sorted(values.get("alternative_domain", ())),
        "alternative_modalities": sorted(values.get("alternative_modality", ())),
        "alternative_license": sorted(values.get("alternative_license", ())),
        "domains": sorted(values.get("domain", ())), "modalities": sorted(values.get("modality", ())),
        "queries": sorted(values.get("query", ())),
        "constraint_status": ("CONSTRAINT_CONFLICT" if conflicting else
                              "AMBIGUOUS" if not confirmed and (ambiguous_group or values.get("ambiguity"))
                              else None),
        "task_type": config["task_type"], "format": dataset["format"], "features": dataset.get("features", []),
        "planned_target": dataset.get("target"), "offline": snapshot["offline"],
        "no_paid_apis": snapshot["no_paid_apis"], "dataset_input": bool(task.get("dataset_input")),
        "constraints_sha256": dataset_digest(snapshot),
    }


def _safe_label(url: str) -> str:
    """日志仅记录公开 URL 的来源和路径部分。"""
    parsed = urlsplit(url)
    return urlunsplit((parsed.scheme, parsed.hostname or "", parsed.path, "", ""))


def _identity_match(row: dict, request: dict, names: set[str]) -> bool:
    """用平台匹配证据核实身份，硬身份仅由强标识和登记目录支持。"""
    if request["identities"]:
        return any(match_evidence(identity, row)["confidence"] == 1.0 for identity in request["identities"])
    if names and row.get("canonical_dataset_id") in names:
        return True
    return row.get("match_evidence", match_evidence(request["requested_ref"], row))["confidence"] >= 0.9


def _search_queries(queries, deadline, get, request):
    """同一平台可为多个约束检索，各查询与故障保留在来源记录。"""
    by_provider = {}
    for query in dict.fromkeys(queries):
        reports = search_providers(query[:120], deadline, get, offline=request["offline"],
                                   no_paid_apis=request["no_paid_apis"])
        for name, report in reports.items():
            if name not in by_provider:
                by_provider[name] = {**report, "candidates": list(report["candidates"]), "queries": {}}
            else:
                group = by_provider[name]
                group["candidates"].extend(report["candidates"])
                group["elapsed_seconds"] += report["elapsed_seconds"]
                if group["status"] == "NOT_REQUESTED" or report["status"] == "FOUND":
                    group["status"] = report["status"]
            by_provider[name]["queries"][query] = {key: val for key, val in report.items() if key != "candidates"}
    return by_provider


def _alternative_allowed(row: dict, request: dict) -> bool:
    """只允许有平台或目录元数据支持的用户替代范围。"""
    if not request["alternative"] or row.get("canonical_dataset_id") in request["preferences"]:
        return False
    for key in ("domains", "modalities"):
        declared = {dataset_name_key(value) for value in row.get(key, [])}
        required = {dataset_name_key(value) for value in request[f"alternative_{key}"]}
        if not required <= declared:
            return False
    return (not request["alternative_license"] or row["license_status"] == "VERIFIED"
            and all(name == "open" or license_key(name) == license_key(row.get("license"))
                    for name in request["alternative_license"]))


def _builtin_candidate(row: dict, request: dict, source: str) -> dict | None:
    """保留输入表示和注册目录的区别，身份回退需要实际等价证明。"""
    if not row["builtin_source"] or request["url"] or request["revision"] or request["sha256"] or request["file_name"]:
        return None
    exact_builtin = source == row["builtin_source"]
    equivalence = builtin_equivalence(row["dataset_id"]) if row["canonical_id"] != row["dataset_id"] else None
    if row["canonical_id"] != row["dataset_id"] and (not equivalence or equivalence["verification_status"] != "VERIFIED"):
        return None
    implementation = _candidate(
        "sklearn", row["dataset_id"], row["name"], url=row["builtin_source"], file_type="csv",
        canonical_dataset_id=row["canonical_id"], landing_page=row["source_page"], doi=row["doi"],
        license=row["license"], fields=[{"name": name, "type": "numeric", "role": "feature"}
                                        for name in row.get("feature_names", [])],
        rows=row["rows"], feature_count=row["feature_count"],
        target_classes=row.get("target_classes"), equivalence=equivalence,
        task_types=row["task_types"], preferred_builtin=exact_builtin, domains=row["domains"], provenance="BUILTIN_CATALOG",
        modalities=[row["modality"]],
    )
    implementation["fields"].append({"name": "target", "role": "target", "type": "unknown"})
    return implementation


def _evaluate(row: dict, request: dict, deadline: float, byte_limit: int, probe,
              *, identity_match: bool = True, explicit: bool = False) -> dict:
    """按身份、文件版本、权限、格式和许可证分别核对候选。"""
    row = deepcopy(row)
    if _file_format(row.get("url")) == "zip":
        row["container_format"] = "zip"
        if request["file_name"] and not row.get("container_member"):
            row["container_member"] = request["file_name"]
        row["file_type"] = row["format"] = _file_format(row.get("container_member"))
    row["identity_status"] = "MATCHED" if identity_match and row.get("canonical_dataset_id") else "UNVERIFIED_IDENTITY"
    row["format_status"] = "SUPPORTED" if format_supported(row.get("file_type")) else "UNSUPPORTED_FORMAT"
    row["user_specified_source"] = explicit
    row.setdefault("provenance", "AUTOMATIC_PROVIDER")
    row["constraints_sha256"] = request["constraints_sha256"]
    if request["target"]:
        row["required_target"] = request["target"]
    reason = None
    fields = row.get("fields", [])
    targets = {field["name"].casefold() for field in fields if field["role"] == "target"}
    requested_target = request["target"] or request["planned_target"]
    if requested_target and row.get("equivalence"):
        mapping = row["equivalence"].get("field_mapping", {})
        requested_target = mapping.get(requested_target, requested_target)
    if row.get("canonical_dataset_id") in request["excluded_identities"]:
        reason = "IDENTITY_EXCLUDED"
    elif (row["provider"] in request["excluded_providers"] or
          request["required_providers"] and row["provider"] not in request["required_providers"]):
        reason = "PROVIDER_MISMATCH"
    elif not identity_match:
        reason = "IDENTITY_MISMATCH"
    elif request["url_ambiguous"] or (row.get("container_format") == "zip" and not row.get("container_member")):
        reason = "AMBIGUOUS"
    elif request["file_name"] and request["file_name"] not in {
        row.get("file_name"), row.get("container_member"), PurePosixPath(urlsplit(row.get("url") or "").path).name,
    }:
        reason = "SOURCE_LOCK_MISMATCH"
    elif targets and requested_target and requested_target.casefold() != "target" and requested_target.casefold() not in targets:
        reason = "TARGET_MISMATCH"
    elif len(targets) > 1 and (not requested_target or requested_target.casefold() not in targets):
        reason = "AMBIGUOUS"
    elif request["revision"] and row.get("version") != request["revision"]:
        reason = "SOURCE_LOCK_MISMATCH"
    elif request["sha256"] and row.get("sha256") not in (None, request["sha256"]):
        reason = "CHECKSUM_MISMATCH"
    elif request["sha256"] and not explicit and row.get("sha256") is None:
        reason = "SOURCE_LOCK_MISMATCH"
    elif row.get("task_types") and request["task_type"] not in row["task_types"]:
        reason = "TASK_TYPE_MISMATCH"
    elif any(not {dataset_name_key(item) for item in request[key]} <=
             {dataset_name_key(item) for item in row.get(key, [])} for key in ("domains", "modalities")):
        reason = "DATA_REQUIREMENT_UNVERIFIED"
    elif request["required_format"] and request["required_format"] != row.get("file_type"):
        reason = "FORMAT_MISMATCH"
    elif not row.get("url"):
        reason = row.get("access_status", "METADATA_ONLY")
    elif row["format_status"] != "SUPPORTED":
        reason = row["format_status"]
    elif row["license_status"] == "LICENSE_RESTRICTED":
        reason = "LICENSE_RESTRICTED"
    elif request["license_requirement"] and (row["license_status"] != "VERIFIED" or
            request["license_requirement"] != "open" and license_key(request["license_requirement"]) != license_key(row.get("license"))):
        reason = "LICENSE_REQUIREMENT_UNMET"
    elif request["offline"] and row["url"].startswith("https://"):
        reason = "OFFLINE"
    elif row["url"].startswith(("builtin:", "local:", "input:")):
        row["access_status"] = "AVAILABLE"
    else:
        checked = probe(row, row["file_type"], byte_limit, deadline)
        row.update(checked)
        row["access_status"] = checked.get("access_status", checked["status"])
    if reason is None and row.get("license_status") == "LICENSE_UNVERIFIED":
        if row["provenance"] in {"USER_EXPLICIT_URL", "USER_LOCAL_FILE"} and explicit:
            row.setdefault("warnings", []).append("LICENSE_UNVERIFIED")
        else:
            reason = "LICENSE_UNVERIFIED"
    row["status"] = "AVAILABLE" if reason is None and row["access_status"] == "AVAILABLE" else "UNAVAILABLE"
    row["selection_status"] = reason or row["access_status"]
    return row


def _rank(row: dict, request: dict) -> tuple:
    """优先选择满足约束、可信且字段信息完整的来源。"""
    return (
        row["status"] != "AVAILABLE", row.get("canonical_dataset_id") not in request["preferences"],
        not row.get("user_specified_source"), row.get("provider") not in request["preferred_providers"],
        row.get("provider") == "sklearn" and not row.get("preferred_builtin"),
        row.get("license_status") != "VERIFIED", not bool(row.get("fields")),
        row.get("file_type") != request["format"], row.get("source_id", ""),
    )


def constraint_problem_detail(snapshot: dict, status: str) -> str:
    """把约束状态还原为可读原因，避免数据源失败只留下状态码。"""
    rules = snapshot.get("rules") or []
    parts = []
    if status == "AMBIGUOUS":
        ambiguous = [rule for rule in rules if rule.get("kind") == "ambiguity"]
        if ambiguous:
            for rule in ambiguous:
                evidence = " ".join(str(rule.get("evidence") or "").split())
                if len(evidence) > 120:
                    evidence = evidence[:117] + "..."
                parts.append(f"作用域不明确：{rule.get('value', '')}（原文片段：{evidence}）")
        else:
            scope = [f"{rule.get('kind')}={rule.get('value')}" for rule in rules
                     if str(rule.get("kind", "")).endswith("_identity")]
            parts.append("多个数据约束作用域无法确定" + ("：" + "；".join(scope[:6]) if scope else ""))
    elif status == "CONSTRAINT_CONFLICT":
        grouped = {}
        for rule in rules:
            grouped.setdefault(str(rule.get("kind")), []).append(str(rule.get("value")))
        conflicts = "；".join(f"{kind}={'、'.join(dict.fromkeys(values))}"
                              for kind, values in grouped.items())
        parts.append("数据约束冲突" + ("：" + conflicts if conflicts else ""))
    else:
        parts.append(status)
    if snapshot.get("parser"):
        parts.append(f"约束解析：{snapshot['parser']}")
    if snapshot.get("parser_error"):
        parts.append(f"模型解析失败：{str(snapshot['parser_error'])[:400]}")
    return "；".join(parts)[:1200]


def resolve_sources(hypothesis: dict, evidence: list[dict], task: dict, *, deadline: float, byte_limit: int,
                    get_metadata, probe, constraints_snapshot: dict | None = None) -> dict:
    """在冻结前按优先级汇总本机目录、官方平台、直链和文献线索。"""
    dataset = hypothesis["generated_plan"]["dataset"]
    snapshot = constraints_snapshot or parse_dataset_constraints(task)
    request = dataset_request(hypothesis, task, snapshot)
    ambiguity_detail = None
    if request["constraint_status"] == "CONSTRAINT_CONFLICT":
        detail = constraint_problem_detail(snapshot, request["constraint_status"])
        return {"request": request, "request_sha256": dataset_digest(request), "providers": {},
                "candidates": [], "selected_source_id": None,
                "reason": f"{request['constraint_status']}：{detail}" if detail else request["constraint_status"]}
    if request["constraint_status"] == "AMBIGUOUS":
        ambiguity_detail = constraint_problem_detail(snapshot, "AMBIGUOUS")
    source = request["source_lock"] or dataset["source"]
    catalog = dataset_catalog()
    named = find_datasets(request["requested_ref"])
    names = {row["canonical_id"] for row in named}
    query = request["requested_ref"]
    if len(request["identities"]) == 1:
        query = request["identities"][0]
    elif len(request["preferences"]) == 1 and not names:
        query = request["preferences"][0]
        names = set(request["preferences"])
    rows, providers = [], {}
    if request["url"]:
        locked_url = request["url"]
        direct = _candidate("explicit", "url", request["requested_ref"], url=locked_url,
                            canonical_dataset_id=None, provenance="USER_EXPLICIT_URL",
                            allowed_host=urlsplit(locked_url).hostname,
                            file_type=_file_format(locked_url) if _file_format(locked_url) in FORMATS else dataset["format"],
                            license=None,
                            sha256=request["sha256"])
        official_id = _url_identity(locked_url)
        if official_id and direct["url"] and not request["offline"]:
            providers = _search_queries([official_id], deadline, get_metadata, request)
            registered = [row for record in providers.values() for row in record["candidates"]]
            verified = next((row for row in registered if row.get("url") == locked_url), None)
            if verified:
                direct.update(verified)
                if request["sha256"] and not direct.get("sha256"):
                    direct["sha256"] = request["sha256"]
            elif any(row["license_status"] == "LICENSE_RESTRICTED" for row in registered):
                direct["license_status"] = "LICENSE_RESTRICTED"
        if not direct["url"]:
            direct.update(url=None, download_url=None, access_status="REJECTED_UNSAFE_URL")
        identities = set(request["identities"])
        matches = not identities or _identity_match(direct, request, set())
        row = _evaluate(direct, request, deadline, byte_limit, probe, explicit=True, identity_match=matches)
        if not matches and direct.get("canonical_dataset_id"):
            row["selection_status"] = "CONSTRAINT_CONFLICT"
        rows.append(row)
    elif source.startswith(("local:", "input:")):
        row = _candidate("local", dataset["ref"], dataset["ref"], url=source, file_type=dataset["format"],
                         canonical_dataset_id=None, provenance="USER_LOCAL_FILE" if request["source_lock"] == source
                         else "PLANNER_PROPOSED", sha256=request["sha256"])
        rows.append(_evaluate(row, request, deadline, byte_limit, probe,
                              explicit=request["source_lock"] == source, identity_match=not request["identities"]))
    else:
        for builtin in catalog:
            candidate = _builtin_candidate(builtin, request, source)
            if candidate and (_identity_match(candidate, request, names)
                              or _alternative_allowed(candidate, request)
                              or not (names or request["identities"]) and source == builtin["builtin_source"]):
                rows.append(_evaluate(candidate, request, deadline, byte_limit, probe))
        should_search = not source.startswith("builtin:") or not any(row["status"] == "AVAILABLE" for row in rows)
        if should_search:
            queries = [*request["identities"], *request["preferences"]] or [query]
            if request["alternative"] or not request["identities"]:
                queries.extend(request["queries"])
                queries.append(request["requested_ref"])
            providers = _search_queries(queries, deadline, get_metadata, request)
        explicit_repo = query.removeprefix("hf:") if re.fullmatch(r"(?:hf:)?[\w.-]+/[\w.-]+", query) else None
        provider_rows = [row for record in providers.values() for row in record["candidates"]]
        seen = set()
        repo_files = {}
        for row in provider_rows:
            if (row.get("url") and format_supported(row.get("file_type"))
                    and row["provider"] in {"huggingface", "zenodo"}):
                repo_files.setdefault((row["provider"], row["provider_dataset_id"], row.get("version")), set()).add(row["url"])
        provider_rows.sort(key=lambda row: -row.get("match_evidence", {}).get("confidence", 0))
        for raw in (item for item in provider_rows[:36] if item["provider"] != "web"):
            row = {**raw}
            group = (row["provider"], row["provider_dataset_id"], row.get("version"))
            key = (*group, row.get("url"), row.get("container_member"))
            if key in seen:
                continue
            seen.add(key)
            alternative = _alternative_allowed(row, request)
            row["alternative_candidate"] = alternative
            match = _identity_match(row, request, names) or alternative or (
                not request["identities"] and explicit_repo == row.get("provider_dataset_id")
            )
            if match and len(repo_files.get(group, ())) > 1 and not request["file_name"]:
                rows.append({**row, "status": "UNAVAILABLE", "identity_status": "MATCHED", "selection_status": "AMBIGUOUS"})
            else:
                rows.append(_evaluate(row, request, deadline, byte_limit, probe, identity_match=match))
        if not request["offline"]:
            citations = set(hypothesis.get("related_evidence_ids", []))
            leads = {row["landing_page"]: "AUTOMATIC_PROVIDER" for row in provider_rows if row["provider"] == "web"}
            for paper in evidence:
                if (paper.get("paper_id") or paper.get("evidence_id")) in citations:
                    leads.update(dict.fromkeys(text_urls(json.dumps(paper, ensure_ascii=False)), "PAPER_EVIDENCE"))
            if source.startswith(("https://", "http://")):
                leads[source] = "PLANNER_PROPOSED"
            for url, provenance in list(leads.items())[:6]:
                previous = next((row for row in rows if row.get("url") == url), None)
                if previous:
                    previous.setdefault("lead_provenance", []).append(provenance)
                    continue
                recognized = _url_identity(url)
                if recognized and recognized not in {row.get("canonical_dataset_id") for row in rows}:
                    found = _search_queries([recognized], deadline, get_metadata, request)
                    for name, report in found.items():
                        if report["status"] == "FOUND":
                            providers.setdefault(name, report)
                            for row in report["candidates"]:
                                if url in {row.get("url"), row.get("landing_page")} or _file_format(url) not in FORMATS:
                                    match = _identity_match(row, request, names)
                                    rows.append(_evaluate({**row, "provenance": provenance}, request, deadline,
                                                          byte_limit, probe, identity_match=match))
                    if any(row.get("url") == url or row.get("landing_page") == url for row in rows):
                        continue
                if _file_format(url) in FORMATS | {"zip"}:
                    clues = [_candidate("web", _safe_label(url), "数据文件线索", url=url,
                                        canonical_dataset_id=None, provenance=provenance,
                                        allowed_host=urlsplit(url).hostname)]
                elif _file_format(url) == "pdf":
                    clues = [_candidate("web", _safe_label(url), "文献", landing_page=_safe_label(url),
                                        canonical_dataset_id=None, provenance=provenance)]
                else:
                    clues = page_candidates(url, query, provenance, deadline, required_file=request["file_name"])
                for row in clues:
                    match = (not request["identities"] and row.get("dataset_description")
                             and match_evidence(query, row)["match_type"] == "EXACT_NAME")
                    # 文件线索仍实际探测，保留访问结果和身份状态。
                    if row.get("url") and not match and format_supported(row.get("file_type")):
                        checked = probe(row, row["file_type"], byte_limit, deadline)
                        row.update(access_status=checked.get("access_status", checked["status"]))
                    rows.append(_evaluate(row, request, deadline, byte_limit, probe, identity_match=bool(
                        match or not row.get("url") and not request["identities"])))
    rows.sort(key=lambda row: _rank({**row, "status": row.get("status", "UNAVAILABLE")}, request))
    usable = [row for row in rows if row.get("status") == "AVAILABLE"]
    identities = {row["canonical_dataset_id"] for row in usable}
    preferred_matches = identities & set(request["preferences"])
    if request["alternative"] and not preferred_matches:
        inaccessible = {"NOT_FOUND", "AUTH_REQUIRED", "FORBIDDEN", "OFFLINE"}
        primary = [row for row in rows if row.get("canonical_dataset_id") in request["preferences"]]
        failed = bool(primary) and all(row.get("selection_status") in inaccessible for row in primary)
        if not primary and request["preferences"]:
            platform = {"hf": "huggingface"}
            failed = all(providers.get(platform.get(pref.split(":")[0], pref.split(":")[0]), {})
                         .get("queries", {}).get(pref, {}).get("status") == "NOT_FOUND" for pref in request["preferences"])
        for row in usable:
            if (not _alternative_allowed(row, request) or
                    request["alternative"] == "inaccessible" and not failed):
                row.update(status="UNAVAILABLE", selection_status="ALTERNATIVE_CONDITION_UNMET")
        usable = [row for row in usable if row["status"] == "AVAILABLE"]
        identities = {row["canonical_dataset_id"] for row in usable}
    if len(preferred_matches) == 1:
        for row in usable:
            if row["canonical_dataset_id"] not in preferred_matches:
                row.update(status="UNAVAILABLE", selection_status="LOWER_PREFERENCE")
        usable = [row for row in usable if row["status"] == "AVAILABLE"]
        identities = preferred_matches
    versions = {(row["canonical_dataset_id"], row.get("version")) for row in usable
                if row.get("provider") in {"openml", "huggingface", "zenodo"}}
    if len(identities) > 1 or any(sum(identity == key for identity, _ in versions) > 1 for key in identities):
        for row in usable:
            row.update(status="UNAVAILABLE", selection_status="AMBIGUOUS")
        usable = []
    recorded = {**request}
    for key in ("url", "requested_source", "source_lock"):
        if isinstance(recorded[key], str) and recorded[key].startswith("https://"):
            recorded[key] = _safe_label(recorded[key])
    warning = f"CONSTRAINT_AMBIGUOUS：{ambiguity_detail}" if ambiguity_detail else None
    if warning:
        for row in rows:
            warnings = row.setdefault("warnings", [])
            if warning not in warnings:
                warnings.append(warning)
    reason = ("已匹配数据身份、来源边界和当前格式" if usable else
              "；".join(dict.fromkeys([*(row.get("selection_status", row["status"]) for row in rows),
                                      *(record["status"] for record in providers.values()
                                        if record["status"] not in {"FOUND", "NOT_REQUESTED", "NOT_FOUND",
                                                                    "DISABLED_BY_POLICY", "NOT_CONFIGURED"})]))
              or "NOT_FOUND")
    if warning and not usable:
        reason = f"{reason}；{warning}"
    result = {"request": recorded, "request_sha256": dataset_digest(request), "providers": providers,
              "candidates": rows, "selected_source_id": usable[0]["source_id"] if usable else None,
              "reason": reason}
    if warning:
        result["warnings"] = [warning]
    return result


def freeze_dataset_source(hypothesis: dict, selected: dict) -> None:
    """把通过解析的来源和字段语义写入现有实验协议。"""
    config = hypothesis["generated_plan"]
    old = config["dataset"]
    dataset = {key: value for key, value in old.items() if key != "fallback_sources"}
    source = selected["url"]
    if not source or selected.get("status", "AVAILABLE") != "AVAILABLE":
        raise ValueError("可执行数据候选必须含有通过核验的具体文件")
    dataset["source"] = source
    for key, field in (("version", "revision"), ("license", "license"), ("sha256", "sha256"),
                       ("size_bytes", "size_bytes"), ("container_format", "container_format"),
                       ("container_member", "container_member")):
        if selected.get(key) is not None:
            dataset[field] = selected[key]
        elif selected.get("provenance") or old.get("source") != source:
            dataset.pop(field, None)
    dataset["format"] = selected.get("file_type") or dataset["format"]
    if source.startswith("builtin:"):
        ref = source.removeprefix("builtin:")
        if ref != old["ref"]:
            hypothesis["dataset_candidates"] = [ref if value == old["ref"] else value
                                                 for value in hypothesis.get("dataset_candidates", [old["ref"]])]
            dataset.update(ref=ref, target="target", delimiter=",")
    if selected.get("source_id") and (selected.get("provenance") or selected.get("canonical_dataset_id")):
        targets = [row["name"] for row in selected.get("fields", []) if row["role"] == "target"]
        if selected.get("required_target") and config["task_type"] != "clustering":
            name = selected["required_target"]
            dataset["target"] = selected.get("equivalence", {}).get("field_mapping", {}).get(name, name)
        if len(targets) == 1 and dataset.get("target") in (None, "target", targets[0]) and config["task_type"] != "clustering":
            dataset["target"] = targets[0]
        supplied_metadata = {
            key: selected[key] for key in ("canonical_dataset_id", "provider", "provider_dataset_id", "landing_page",
                                           "doi", "license_status", "fields", "target_classes", "equivalence",
                                           "updated_at", "published_at", "md5", "warnings", "rows", "feature_count",
                                           "provenance", "allowed_host", "constraints_sha256", "lead_provenance",
                                           "license_evidence", "match_evidence", "identity_status", "file_name")
            if selected.get(key) is not None
        }
        supplied_metadata["canonical_dataset_id"] = selected.get("canonical_dataset_id")
        existing = old.get("source_metadata", {})
        dataset["source_metadata"] = {**supplied_metadata,
            "requested_ref": existing.get("requested_ref", old["ref"]), "source_id": selected["source_id"]}
    config["dataset"] = dataset
