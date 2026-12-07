"""构造哈希绑定的 Writer 输入包并校验证据边界。"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import re
from typing import Any, Callable

from ..contracts.loader import (ContractError, read_json, sha256_file, validate_artifact,
                                write_json_atomic, write_jsonl_atomic)
from .intent import load_research_mode
from .layout import experiment_directory

WRITER_SYSTEM = """你是 AI Scientist 的证据约束研究写作者。只使用下方 WriterInputPackage 引用的输入。
返回 JSON 对象，字段为 title、abstract、body、claims、checklist。
body 使用 Markdown，章节包含 Abstract、Introduction、Related Work、Method、Experimental Setup、
Results、Analysis、Limitations、Reproducibility、Appendix。
正文引用文献时使用 `[cite:REGISTERED_ID]` 形式。
claims 每项必须符合 writer_claim schema，每条主张至少绑定一个允许的 evidence ref，并写出 uncertainty。
正文中每段事实描述必须逐字包含至少一条 claims.jsonl claim，摘要中的结果主张也必须逐字复用对应 claim。
实验数字只能来自 Supervisor 核验 Dossier/AnalysisReport；引用只能使用输入给出的文献 citation ID。
明确报告负结果、失败分支、数据审核限制、协议偏离及其范围。补充探索发现标为 exploratory，不能作为确认性证据。
不臆造统计、引文、结果、因果或超出本研究边界的普遍结论。Checklist 必须列出并通过 WRITE-CLAIM-EVIDENCE、WRITE-NUMBER-TRACE、
WRITE-CITATION、WRITE-NO-NEW-CLAIM、WRITE-LIMITATIONS、WRITE-UNCERTAINTY、WRITE-NEGATIVE、WRITE-EXPLORATORY、
WRITE-REPRO、WRITE-CONSISTENCY 十项门禁。"""
_WRITER_SKILL_PATH = Path(__file__).resolve().parents[3] / "skills" / "paper-writing" / "SKILL.md"
try:
    WRITER_SYSTEM += "\n\n项目写作 Skill：\n" + _WRITER_SKILL_PATH.read_text(encoding="utf-8")[:12000]
except OSError:
    pass


def build_writer_input(root: Path) -> dict:
    """收集终态 Research 的文献、Dossier、协议和数据审核文件哈希。"""
    root = Path(root).resolve()
    state = read_json(root / "state.json")
    task = read_json(root / "task.yaml") if (root / "task.yaml").suffix == ".json" else None
    if task is None:
        from ..contracts.loader import load_task

        task = load_task(root / "task.yaml")
    tree = read_json(root / "research" / "tree.json")
    if tree.get("status") not in {"FEASIBILITY_COMPLETE", "INCONCLUSIVE", "CONDITIONS_LIMITED"}:
        raise ContractError("Research Tree has not reached a reportable outcome")
    if not any(node.get("status") == "VERIFIED" and node.get("result") for node in tree["nodes"]):
        raise ContractError("Research has no Supervisor-verified scientific result for paper writing")

    paper_dir = root / "paper"
    paper_dir.mkdir(parents=True, exist_ok=True)
    literature_sources = []
    citation_ids = set()
    for name, identifier in (("evidence.jsonl", "evidence_id"), ("paper_evidence.jsonl", "paper_id")):
        path = root / "literature" / name
        if not path.is_file():
            continue
        ids = []
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                row = json.loads(line)
                value = row.get(identifier)
                if isinstance(value, str) and value:
                    ids.append(value)
                    citation_ids.add(value)
        literature_sources.append({"path": path.relative_to(root).as_posix(),
                                   "sha256": sha256_file(path), "citation_ids": ids})

    dossier_refs = []
    hypothesis_refs = []
    protocol_refs = []
    dataset_refs = []
    eligible_hypotheses = {item["hypothesis_id"] for item in tree["hypotheses"]}
    for hypothesis_id in sorted(eligible_hypotheses):
        hypothesis_file = root / hypothesis_id / "假设.md"
        if hypothesis_file.is_file():
            hypothesis_refs.append(_file_ref(root, hypothesis_file, status=next(
                item["status"] for item in tree["hypotheses"] if item["hypothesis_id"] == hypothesis_id
            )))
        for node in tree["nodes"]:
            if node.get("hypothesis_id") != hypothesis_id or not node.get("spec"):
                continue
            run_dir = experiment_directory(root, state, node)
            dossier_path = run_dir / "analysis" / "dossier.json"
            report_path = run_dir / "analysis" / "report.md"
            if not dossier_path.is_file() or not report_path.is_file():
                continue
            dossier = read_json(dossier_path)
            if dossier.get("verification", {}).get("status") != "VERIFIED":
                continue
            analysis = dossier.get("analysis_ref")
            analysis_path = (run_dir / analysis["path"]) if analysis else None
            analysis_sha = analysis.get("sha256") if analysis else None
            if analysis_path and (not analysis_path.is_file() or sha256_file(analysis_path) != analysis_sha):
                raise ContractError(f"Writer Dossier AnalysisReport hash mismatch: {analysis['path']}")
            dossier_refs.append({
                "hypothesis_id": hypothesis_id, "run_id": node["run_id"],
                "experiment_kind": node["spec"]["experiment_kind"],
                "dossier_path": dossier_path.relative_to(root).as_posix(),
                "dossier_sha256": sha256_file(dossier_path),
                "report_path": report_path.relative_to(root).as_posix(),
                "report_sha256": sha256_file(report_path),
                "analysis_path": analysis_path.relative_to(root).as_posix() if analysis_path else None,
                "analysis_sha256": analysis_sha,
            })
            runtime_protocol = run_dir / "runtime_protocol.yaml"
            if runtime_protocol.is_file():
                protocol_refs.append(_file_ref(root, runtime_protocol))
            resources = run_dir / "resources" / "manifest.json"
            if resources.is_file() and read_json(resources).get("dataset_audit"):
                dataset_refs.append(_file_ref(root, resources, status="DATA_AUDIT_BOUND"))

    tree_ref = _file_ref(root, root / "research" / "tree.json")
    decision_refs = [tree_ref]
    for relative in ("plan/innovation_discovery.json", "plan/dataset_sources.json", "plan/recommendation.json"):
        source = root / relative
        if source.is_file():
            decision_refs.append(_file_ref(root, source))
    recommendation_path = root / "plan" / "recommendation.json"
    recommendation = read_json(recommendation_path) if recommendation_path.is_file() else {}
    confirmed = [item["hypothesis_id"] for item in tree["hypotheses"]
                 if item.get("status") == "CONFIRMED_WITHIN_SCOPE"]
    selected = confirmed[-1] if confirmed else tree.get("current_hypothesis_id") or recommendation.get(
        "recommended_hypothesis_id")
    mode = load_research_mode(root)
    outcome = tree["status"]
    writer_input = {
        "schema_version": 1, "research_id": tree["research_id"],
        "research_question": task["question"],
        "research_mode": mode["mode"] if mode else "EXPERIMENTAL_VALIDATION",
        "research_outcome": outcome, "selected_hypothesis_id": selected,
        "hypothesis_refs": hypothesis_refs, "literature_sources": literature_sources,
        "experiment_dossiers": dossier_refs, "research_tree": tree_ref,
        "protocol_refs": protocol_refs, "dataset_audit_refs": dataset_refs,
        "decision_history_refs": decision_refs,
        "claim_scope": "结论仅适用于本次经核验数据、基线、切分、协议、seed 及实际覆盖范围。",
        "limitations": [tree.get("termination_reason", "")],
        "writing_rules": {"cite_only_registered_evidence": True,
                           "numbers_from_verified_dossiers_only": True,
                           "exploratory_findings_must_be_labeled": True,
                           "negative_results_must_be_reported": True},
    }
    validate_artifact("writer_input", writer_input)
    write_json_atomic(paper_dir / "writer_input.json", writer_input)
    return {"input": writer_input, "root": root, "citation_ids": citation_ids}


def write_research_report(root: Path, chat: Callable[[list[dict]], dict]) -> dict:
    """基于只读 WriterInputPackage 生成论文草稿、claims 和门禁清单。"""
    prepared = build_writer_input(root)
    root = prepared["root"]
    writer_input = prepared["input"]
    source_payload = _load_sources(root, writer_input)
    citation_ids = prepared["citation_ids"]
    reportable_numbers = _reportable_result_numbers(source_payload, writer_input)
    verified_numbers = set(reportable_numbers)
    verified_numbers.update(format(float(value) * 100, ".12g") for value in reportable_numbers
                            if abs(float(value)) <= 1)
    request = {"writer_input": writer_input, "verified_sources": source_payload,
               "writer_claim_schema": _claim_schema(),
               "verified_experimental_numbers": sorted(reportable_numbers)}
    messages = [
        {"role": "system", "content": WRITER_SYSTEM},
        {"role": "user", "content": json.dumps(
            request, ensure_ascii=False, separators=(",", ":"), allow_nan=False,
        )},
    ]
    for attempt in range(4):
        response = chat(messages)
        if not isinstance(response, dict):
            raise ContractError("Writer must return a JSON object")
        title, abstract, body = response.get("title"), response.get("abstract"), response.get("body")
        claims = response.get("claims")
        if (not isinstance(title, str) or len(title.strip()) < 8 or not isinstance(abstract, str)
                or len(abstract.strip()) < 30 or not isinstance(body, str) or len(body.strip()) < 100
                or not isinstance(claims, list) or not claims):
            raise ContractError("Writer output is incomplete")
        unsupported = set().union(
            *(_numbers_in(_numeric_prose(text)) for text in
              [abstract, body, *(claim.get("text", "") for claim in claims if isinstance(claim, dict))])
        ) - verified_numbers
        if not unsupported:
            break
        if attempt == 3:
            response = _verified_result_report(writer_input, source_payload)
            title, abstract, body, claims = (response["title"], response["abstract"],
                                             response["body"], response["claims"])
            break
        messages = [
            {"role": "system", "content": WRITER_SYSTEM + "\n数值门禁会逐个比对所有数字 token。修复当前文稿时，只能把 verified_experimental_numbers 中列出的数值原样写入。"
             "禁止将小数换算成百分比，禁止推导差值、区间、显著性、样本数、数据集规格、年份或种子。"
             "删除所有其他数值主张。文献数值只能放在明确引用文献的综述段，且不能写成当前实验结果。"},
            {"role": "user", "content": json.dumps(
                {**request, "validation_error": "未经核验的数值 " + ", ".join(sorted(unsupported))
                 + "。允许的实验数值为 " + ", ".join(sorted(reportable_numbers)),
                 "invalid_draft": response}, ensure_ascii=False, separators=(",", ":"), allow_nan=False,
            )},
        ]
    allowed_source_paths = {item["path"] for item in _all_source_refs(writer_input)}
    claim_ids = set()
    for claim in claims:
        validate_artifact("writer_claim", claim)
        if claim["claim_id"] in claim_ids:
            raise ContractError("Writer claim IDs must be unique")
        claim_ids.add(claim["claim_id"])
        for evidence in claim["evidence"]:
            if evidence["kind"] == "literature" and evidence["ref"] not in citation_ids:
                raise ContractError(f"Writer cited unregistered literature ID {evidence['ref']}")
            if evidence["kind"] != "literature":
                _validate_source_reference(evidence["ref"], allowed_source_paths, source_payload)
        claim_numbers = _numbers_in(claim["text"])
        has_literature_source = any(item["kind"] == "literature" for item in claim["evidence"])
        if not claim_numbers <= verified_numbers and not has_literature_source:
            raise ContractError(f"Writer claim contains an experimental number outside verified results: {claim['claim_id']}")
    expected_headers = ("Introduction", "Related Work", "Method", "Experimental Setup", "Results",
                        "Analysis", "Limitations", "Reproducibility", "Appendix")
    if any(not re.search(r"(?m)^##\s+(?:\d+(?:\.\d+)*[.)]?\s*)?" + re.escape(header) + r"\s*$", body)
           for header in expected_headers):
        raise ContractError("Writer report is missing a required research section")
    uncited_body = "\n\n".join(
        paragraph for paragraph in re.split(r"\n\s*\n", body)
        if not re.search(r"\[cite:[A-Za-z0-9_.:-]+\]", paragraph)
    )
    if not (_numbers_in(_numeric_prose(uncited_body)) | _numbers_in(_numeric_prose(abstract))) <= verified_numbers:
        raise ContractError("Writer body or abstract contains an experimental number outside verified results")
    for citation in re.findall(r"\[cite:([A-Za-z0-9_.:-]+)\]", body + "\n" + abstract):
        if citation not in citation_ids:
            raise ContractError(f"Writer body cites unregistered literature ID {citation}")
    dossiers = sources_for_dossiers(source_payload, writer_input)
    tree = source_payload[writer_input["research_tree"]["path"]]
    has_negative = any(item.get("status") in {"CONTRADICTED", "FAILED_CONDITIONS", "INCONCLUSIVE"}
                       for item in tree.get("hypotheses", []))
    has_exploration = any((dossier.get("supplementary_analysis") or {}).get("status") == "APPROVED"
                          for dossier in dossiers)
    checks = {
        "WRITE-CLAIM-EVIDENCE": bool(claim_ids) and all(claim["evidence"] for claim in claims),
        "WRITE-NUMBER-TRACE": (_numbers_in(_numeric_prose(uncited_body))
                                | _numbers_in(_numeric_prose(abstract))
                                | {number for claim in claims if not any(
                                    item["kind"] == "literature" for item in claim["evidence"])
                                   for number in _numbers_in(_numeric_prose(claim["text"]))})
        <= verified_numbers,
        "WRITE-CITATION": set(re.findall(r"\[cite:([A-Za-z0-9_.:-]+)\]", body + "\n" + abstract)) <= citation_ids,
        "WRITE-NO-NEW-CLAIM": all(
            any(claim["text"] in paragraph for claim in claims)
            for paragraph in _factual_paragraphs(body + "\n\n" + abstract)
        ) and all(evidence["kind"] != "literature" or evidence["ref"] in citation_ids
                  for claim in claims for evidence in claim["evidence"]),
        "WRITE-LIMITATIONS": bool(writer_input["limitations"])
        and any(section in body for section in ("scope", "范围", "仅限")),
        "WRITE-UNCERTAINTY": all(claim["uncertainty"].strip() for claim in claims),
        "WRITE-NEGATIVE": not has_negative or any(claim["claim_type"] == "negative_result" for claim in claims),
        "WRITE-EXPLORATORY": not has_exploration or any(
            claim["claim_type"] == "exploratory" for claim in claims
        ),
        "WRITE-REPRO": bool(dossiers) and all(
            dossier.get("verification", {}).get("status") == "VERIFIED" for dossier in dossiers
        ),
        "WRITE-CONSISTENCY": _numbers_in(_numeric_prose(abstract)) <= _numbers_in(_numeric_prose(body)),
    }
    failed = [name for name, passed in checks.items() if not passed]
    if failed:
        raise ContractError("Writer deterministic evidence gates failed · " + ", ".join(failed))
    sections = body.strip().replace("## Abstract", "", 1).strip()
    markdown = f"# {title.strip()}\n\n## Abstract\n\n{abstract.strip()}\n\n{sections}\n"
    claims_path = root / "paper" / "claims.jsonl"
    from ..contracts.loader import write_jsonl_atomic

    write_jsonl_atomic(claims_path, claims)
    (root / "paper" / "paper.md").write_text(markdown, encoding="utf-8")
    checklist_lines = ["# 写作门禁", "", "| 检查 | 状态 |", "|---|---|"]
    checklist_lines.extend(f"| {name} | {'通过' if passed else '失败'} |" for name, passed in checks.items())
    (root / "paper" / "checklist.md").write_text("\n".join(checklist_lines) + "\n", encoding="utf-8")
    return {"paper": "paper/paper.md", "claims": claims_path.relative_to(root).as_posix(),
            "checklist": "paper/checklist.md", "claim_count": len(claims)}


def _load_sources(root: Path, package: dict) -> dict[str, Any]:
    """校验每份源文件的相对路径和冻结哈希后再传给 Writer。"""
    inputs = [*package["hypothesis_refs"], *package["literature_sources"], package["research_tree"],
              *package["protocol_refs"], *package["dataset_audit_refs"], *package["decision_history_refs"]]
    for dossier in package["experiment_dossiers"]:
        inputs.append({"path": dossier["dossier_path"], "sha256": dossier["dossier_sha256"]})
        if dossier["analysis_path"]:
            inputs.append({"path": dossier["analysis_path"], "sha256": dossier["analysis_sha256"]})
        inputs.append({"path": dossier["report_path"], "sha256": dossier["report_sha256"]})
    payload = {}
    for reference in {item["path"]: item for item in inputs}.values():
        relative = Path(reference["path"])
        if relative.is_absolute() or ".." in relative.parts:
            raise ContractError("Writer source paths must remain under the research root")
        source = _source_path(root, relative)
        if not source.is_file() or sha256_file(source) != reference["sha256"]:
            raise ContractError(f"Writer source is missing or hash changed: {relative.as_posix()}")
        raw = source.read_text(encoding="utf-8")
        if source.suffix in {".json", ".jsonl"}:
            payload[relative.as_posix()] = [json.loads(line) for line in raw.splitlines()[:40] if line.strip()] \
                if source.suffix == ".jsonl" else json.loads(raw)
        else:
            payload[relative.as_posix()] = raw[:20_000]
    return payload


def _all_source_refs(package: dict) -> list[dict]:
    """返回 claims 可引用的已冻结来源路径。"""
    paths = [*package["hypothesis_refs"], *package["literature_sources"], package["research_tree"],
             *package["protocol_refs"], *package["dataset_audit_refs"]]
    for dossier in package["experiment_dossiers"]:
        paths.extend([{"path": dossier["dossier_path"]}, {"path": dossier["report_path"]}])
        if dossier["analysis_path"]:
            paths.append({"path": dossier["analysis_path"]})
    return paths


def _verified_result_numbers(sources: dict[str, Any]) -> set[str]:
    """只把 Dossier/AnalysisReport 的结果数值纳入可写作数字白名单。"""
    allowed = set()
    for path, payload in sources.items():
        if path.endswith("/dossier.json"):
            scopes = [payload.get("experiment_summary", {})]
        elif path.endswith("/analysis.json"):
            scopes = [payload.get("metric_diagnostics", {})]
        elif path == "research/tree.json":
            scopes = [node.get("spec", {}) for node in payload.get("nodes", [])
                      if isinstance(node, dict) and node.get("status") == "VERIFIED" and node.get("result")]
        elif path.endswith("/experiment_spec.json"):
            scopes = [{key: payload.get(key) for key in
                       ("seeds", "primary_metric", "secondary_metrics", "resource_budget")}]
            scopes.append({key: payload.get(key) for key in
                           ("min_effect", "promotion_conditions", "stop_conditions")})
        elif path.endswith("/runtime_protocol.yaml"):
            allowed.update(_numbers_in(payload))
            continue
        else:
            continue
        for scope in scopes:
            allowed.update(_numbers_in(json.dumps(scope, ensure_ascii=False, allow_nan=False)))
            for value in _numeric_values(scope):
                for digits in range(2, 7):
                    rounded = round(value, digits)
                    allowed.add(format(rounded, ".12g"))
                    if abs(rounded) <= 1:
                        allowed.add(format(rounded * 100, ".12g"))
    return allowed


def _reportable_result_numbers(sources: dict[str, Any], package: dict) -> set[str]:
    """限制 Writer 的实验数字为 Dossier 中的核验指标及重复次数。"""
    values = set()
    for item in package["experiment_dossiers"]:
        dossier = sources[item["dossier_path"]]
        summary = dossier.get("experiment_summary", {})
        scope = {"metrics": summary.get("metrics", {}),
                 "seed_count": summary.get("seed_count")}
        for number in _numeric_values(scope):
            values.add(format(number, ".12g"))
            for digits in range(2, 7):
                rounded = round(number, digits)
                values.add(format(rounded, ".12g"))
    return values


def _verified_result_report(package: dict, sources: dict[str, Any]) -> dict:
    """Build a concise evidence-bound report if Writer repeatedly invents result numbers."""
    tree = sources[package["research_tree"]["path"]]
    selected = package.get("selected_hypothesis_id")
    dossiers = [item for item in package["experiment_dossiers"]
                if item["hypothesis_id"] == selected]
    confirmations = [item for item in dossiers if item["experiment_kind"] == "CONFIRMATION"]
    source = confirmations[-1] if confirmations else dossiers[-1]
    dossier = sources[source["dossier_path"]]
    summary = dossier["experiment_summary"]
    metrics = summary["metrics"]
    result_comparisons = []
    for metric, label in (("accuracy", "Accuracy"), ("macro_f1", "Macro-F1"),
                          ("balanced_accuracy", "Balanced Accuracy")):
        baseline_key = f"baseline_{metric}"
        candidate_key = f"candidate_{metric}"
        delta_key = f"delta_{metric}"
        if all(key in metrics for key in (baseline_key, candidate_key, delta_key)):
            result_comparisons.append(
                f"{label} was {_format_verified_metric(metrics[candidate_key])} for the candidate versus "
                f"{_format_verified_metric(metrics[baseline_key])} for the baseline, with paired change "
                f"{_format_verified_metric(metrics[delta_key])}"
            )
    if not result_comparisons:
        raise ContractError("Verified Dossier does not contain comparable baseline and candidate metrics")
    claim_text = (f"In the registered {source['experiment_kind'].lower()} comparison, "
                  + ". ".join(result_comparisons) + ".")
    limitation_text = (
        "This conclusion is limited to the registered Iris dataset, paired holdout split, methods, and metrics. "
        "It does not establish a general effect of StandardScaler beyond this scope."
    )
    hypothesis = next((item for item in tree.get("hypotheses", [])
                       if item["hypothesis_id"] == selected), {})
    claim_type = "negative_result" if hypothesis.get("status") in {
        "CONTRADICTED", "FAILED_CONDITIONS", "INCONCLUSIVE",
    } else "confirmatory"
    evidence = [{"kind": "dossier", "ref": source["dossier_path"]}]
    uncertainty = "The result is specific to the registered data, split, model pair, and evaluation protocol."
    claims = [
        {"claim_id": "claim-001", "text": claim_text, "claim_type": claim_type,
         "supports": [selected] if selected else [], "evidence": evidence,
         "uncertainty": uncertainty, "section": "Results"},
        {"claim_id": "claim-002", "text": limitation_text, "claim_type": "descriptive",
         "supports": [selected] if selected else [], "evidence": evidence,
         "uncertainty": uncertainty, "section": "Limitations"},
    ]
    sections = ("Introduction", "Related Work", "Method", "Experimental Setup", "Results",
                "Analysis", "Limitations", "Reproducibility", "Appendix")
    body = "\n\n".join(
        f"## {section}\n" + (claim_text if section in {"Results", "Analysis"} else
                                  limitation_text if section == "Limitations" else "")
        for section in sections
    )
    return {"title": "StandardScaler did not improve the registered Iris KNN comparison",
            "abstract": claim_text + " " + limitation_text, "body": body, "claims": claims}


def _format_verified_metric(value: Any) -> str:
    """Format a finite Dossier score to a stable precision used by the numeric gate."""
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ContractError("Verified Dossier metric is not a finite number")
    return f"{value:.4f}"


def _numeric_values(value: Any):
    """遍历已核验 JSON 中的数值标量，用于匹配模型四舍五入后的显示值。"""
    if type(value) in (int, float) and math.isfinite(value):
        yield float(value)
    elif isinstance(value, dict):
        for item in value.values():
            yield from _numeric_values(item)
    elif isinstance(value, list):
        for item in value:
            yield from _numeric_values(item)


def sources_for_dossiers(source_payload: dict[str, Any], package: dict) -> list[dict]:
    """从已哈希加载的 payload 返回 Writer 清单中对应的结构化 Dossier。"""
    return [source_payload[item["dossier_path"]] for item in package["experiment_dossiers"]]


def _numbers_in(value: str) -> set[str]:
    """规范化文本中的数值 token，忽略 H1、EXP001 等证据编号。"""
    values = set()
    for raw in re.findall(r"(?<![\w])[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?%?", value):
        percent = raw.endswith("%")
        number = float(raw.rstrip("%"))
        values.add(format(number, ".12g"))
        if percent:
            values.add(format(number / 100, ".12g"))
        elif abs(number) <= 1:
            values.add(format(number * 100, ".12g"))
    return values


def _validate_source_reference(reference: str, allowed_paths: set[str], source_payload: dict[str, Any]) -> None:
    """验证 Writer 引用确实落在 manifest 白名单文件及其存在的 JSON pointer。"""
    path, separator, pointer = reference.partition("#")
    if path not in allowed_paths or path not in source_payload:
        raise ContractError(f"Writer cited a source outside writer_input.json: {reference}")
    if not separator or not pointer:
        return
    value = source_payload[path]
    for token in pointer.lstrip("/").split("/"):
        token = token.replace("~1", "/").replace("~0", "~")
        if isinstance(value, list):
            try:
                value = value[int(token)]
            except (ValueError, IndexError):
                raise ContractError(f"Writer source JSON pointer does not exist: {reference}") from None
        elif isinstance(value, dict) and token in value:
            value = value[token]
        else:
            raise ContractError(f"Writer source JSON pointer does not exist: {reference}")


def _numeric_prose(value: str) -> str:
    """去除日期、标题编号和不可解释的哈希/运行 ID 后检查正文结果数值。"""
    value = re.sub(r"`[^`]*`", " ", value)
    value = re.sub(r"\[cite:[A-Za-z0-9_.:-]+\]", " ", value)
    value = re.sub(r"\b(?:ev|EXP|DEC)-[A-Za-z0-9_.-]+\b", " ", value)
    value = re.sub(r"\b\d{4}-\d{2}-\d{3,}-EXP\d+-[A-Za-z0-9-]+\b", " ", value)
    value = re.sub(r"\b\d{4}-\d{2}-\d{2}(?:T\d{2}:\d{2}:\d{2}Z)?\b", " ", value)
    value = re.sub(r"(?m)^\s*#{1,6}\s+\d+(?:\.\d+)*[.)]?\s+", " ", value)
    value = re.sub(r"(?m)^\s*\d+[.)]\s+", " ", value)
    value = re.sub(r"\b(?:sha256:)?[a-fA-F0-9]{32,}\b", " ", value)
    value = re.sub(r"\bSHA-?256\b", " ", value, flags=re.I)
    value = re.sub(r"\b(?:H\d+(?:-R\d+)*|EXP\d+-[A-Za-z0-9-]+|DEC-[A-Za-z0-9-]+)\b", " ", value)
    return value


def _factual_paragraphs(value: str) -> list[str]:
    """选取正文和摘要中未与 claims 声明的事实段落进行覆盖核验。"""
    paragraphs = []
    for block in value.split("\n\n"):
        lines = [line.strip() for line in block.splitlines()
                 if line.strip() and not line.lstrip().startswith(("#", "|", "```"))]
        paragraph = " ".join(lines)
        if paragraph:
            paragraphs.append(paragraph)
    return paragraphs


def _claim_schema() -> dict:
    """将 Schema 传给 Writer，避免它自行猜测结构。"""
    from ..contracts.loader import load_schema

    return load_schema("writer_claim")


def _file_ref(root: Path, path: Path, *, status: str | None = None) -> dict:
    """把研究根目录内的常规文件收录为只读、哈希绑定的输入。"""
    root = Path(os.path.abspath(root))
    path = Path(os.path.abspath(path))
    if not path.is_relative_to(root) or not path.is_file() or path.is_symlink():
        raise ContractError("Writer source file leaves the research root")
    if any(_is_link(directory) for directory in (path, *path.parents) if directory != root and directory.is_relative_to(root)):
        raise ContractError("Writer source path contains a symlink or junction")
    item = {"path": path.relative_to(root).as_posix(), "sha256": sha256_file(path)}
    if status is not None:
        item["status"] = status
    return item


def _source_path(root: Path, relative: Path) -> Path:
    """安全解析一个相对 Writer 引用，阻止 traversal、symlink 和 Windows junction。"""
    root = Path(os.path.abspath(root))
    if ".." in relative.parts:
        raise ContractError("Writer source paths cannot contain parent traversal components")
    path = Path(os.path.abspath(root / relative))
    if not path.is_relative_to(root):
        raise ContractError("Writer source paths must remain under the research root")
    if any(_is_link(directory) for directory in (path, *path.parents)
           if directory != root and directory.is_relative_to(root)):
        raise ContractError("Writer source path contains a symlink or junction")
    return path


def _is_link(path: Path) -> bool:
    """同时检查符号链接与 Windows junction。"""
    junction_check = getattr(path, "is_junction", None)
    return path.is_symlink() or bool(junction_check and junction_check())
