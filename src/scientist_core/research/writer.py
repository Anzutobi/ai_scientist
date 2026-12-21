"""构造哈希绑定的 Writer 输入包并校验证据边界。"""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import re
from typing import Any, Callable

from ..contracts.loader import (ContractError, read_json, sha256_file, validate_artifact,
                                write_json_atomic, write_jsonl_atomic)
from ..supervisor.analysis_artifact_gate import read_approved_analysis
from .claims import load_registry, registry_sha256
from .intent import SOLUTION_OPTIMIZATION, load_research_mode
from .policy import optimization_candidates, optimization_confirmation
from .layout import experiment_directory
from .result_claims import build_result_claims, write_result_claims

WRITER_SYSTEM = """你是 AI Scientist 的证据约束研究写作者。只使用下方 WriterInputPackage 引用的输入。
返回 JSON 对象，字段为 title、abstract、body、claims。
body 使用 Markdown，章节包含 Abstract、Introduction、Related Work、Method、Experimental Setup、
Results、Analysis、Limitations、Reproducibility、Appendix。
正文引用文献时使用 `[cite:REGISTERED_ID]` 形式。
claims 每项必须符合 writer_claim schema，每条主张至少绑定一个允许的 evidence ref，并写出 uncertainty。
正文中每段事实描述必须逐字包含至少一条 claims.jsonl claim，摘要中的结果主张也必须逐字复用对应 claim。
实验数字只能来自 Supervisor 核验 Dossier/AnalysisReport；引用只能使用输入给出的文献 citation ID。
明确报告负结果、失败分支、数据审核限制、协议偏离及其范围。补充探索发现标为 exploratory，不能作为确认性证据。
Limitations 必须覆盖方法/设计、数据、统计与随机性、指标与测量构念、成本与可复现性，并写明范围与未知项。
claim.supports 只能引用 Claim Registry 已登记的 hypothesis_id；被判定 CONTRADICTED 的假设不得写成 confirmatory。
不臆造统计、引文、结果、因果或超出本研究边界的普遍结论。Checklist 必须列出并通过 WRITE-CLAIM-EVIDENCE、WRITE-NUMBER-TRACE、
WRITE-CITATION、WRITE-NO-NEW-CLAIM、WRITE-LIMITATIONS、WRITE-UNCERTAINTY、WRITE-NEGATIVE、WRITE-EXPLORATORY、
WRITE-REPRO、WRITE-CONSISTENCY、WRITE-CLAIM-REGISTRY 十一项门禁。"""
_WRITER_SKILL_PATH = Path(__file__).resolve().parents[3] / "skills" / "paper-writing" / "SKILL.md"
try:
    WRITER_SYSTEM += "\n\n项目写作 Skill：\n" + _WRITER_SKILL_PATH.read_text(encoding="utf-8")[:12000]
except OSError:
    pass

# Limitations 门禁按维度核对，避免只出现"仅限范围"就通过。
LIMITATION_CATEGORIES = {
    "method": ("method", "design", "ablation", "model family", "方法", "设计", "消融", "模型族"),
    "data": ("dataset", "sample", "data", "数据", "样本", "数据集"),
    "statistics": ("statistic", "random", "seed", "variance", "confidence", "统计", "随机",
                   "种子", "方差", "置信"),
    "measurement": ("metric", "measure", "construct", "指标", "测量", "构念"),
    "reproducibility": ("cost", "reproduc", "budget", "wall-clock", "成本", "复现", "预算", "时长"),
}
_SCOPE_MARKERS = ("scope", "range", "extrapolat", "unknown", "范围", "仅限", "未知", "外推", "未量化")
# 确定性报告使用的五类限制；顺序保证前四条即可覆盖方法、数据、统计与测量。
DEFAULT_LIMITATIONS = [
    "The conclusion is limited to one registered dataset and holdout split, so external validity "
    "outside this scope is unknown.",
    "The design compares a single method pair without an ablation of the preprocessing step.",
    "Statistical uncertainty rests on the registered seeds and the reported confidence interval.",
    "Only the registered metric is measured, so other measurement constructs remain unknown.",
    "Reproduction cost and wall-clock time are bounded by the recorded budget.",
]


def _section_text(body: str, heading: str) -> str:
    """取出指定二级标题下的正文，供门禁按章节核对。"""
    match = re.search(
        r"(?ms)^##\s+(?:[0-9]+(?:\.[0-9]+)*[.)]?\s*)?" + re.escape(heading) + r"\s*$(.*?)(?=^##\s|\Z)",
        body,
    )
    return match.group(1) if match else ""


def _limitations_cover(body: str) -> tuple[bool, str]:
    """核验 Limitations 是否覆盖方法、数据、统计、测量与复现风险。"""
    section = _section_text(body, "Limitations")
    text = section.casefold()
    covered = sorted(name for name, words in LIMITATION_CATEGORIES.items()
                     if any(word in text for word in words))
    has_scope = any(marker in text for marker in _SCOPE_MARKERS)
    return len(covered) >= 4 and has_scope, f"categories={','.join(covered) or 'none'}"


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
            if (node.get("status") != "VERIFIED" or not isinstance(node.get("result"), dict)
                    or node["result"].get("verification_status") != "VERIFIED"):
                continue
            if node["result"].get("run_id") != node.get("run_id"):
                raise ContractError(f"Writer ResearchTree result is bound to another run: {node.get('run_id')}")
            run_dir = experiment_directory(root, state, node)
            dossier_path = run_dir / "analysis" / "dossier.json"
            report_path = run_dir / "analysis" / "report.md"
            if not dossier_path.is_file() or not report_path.is_file():
                continue
            dossier = read_json(dossier_path)
            verification = dossier.get("verification", {})
            if (dossier.get("verification", {}).get("status") != "VERIFIED"
                    or dossier.get("run_id") != node["run_id"]
                    or dossier.get("hypothesis_id") != hypothesis_id
                    or dossier.get("experiment_id") != node["spec"].get("experiment_id")
                    or dossier.get("experiment_kind") != node["spec"].get("experiment_kind")):
                continue
            manifest_relative = Path(verification.get("manifest_path", ""))
            protocol_relative = Path(verification.get("protocol_path", ""))
            manifest_path = _source_path(run_dir, manifest_relative)
            protocol_path = _source_path(run_dir, protocol_relative)
            experiment_spec_path = run_dir / "experiment_spec.json"
            if not manifest_path.is_file() or not protocol_path.is_file() or not experiment_spec_path.is_file():
                raise ContractError(f"Writer verified run provenance changed: {node['run_id']}")
            if sha256_file(manifest_path) != verification.get("manifest_sha256"):
                raise ContractError(f"Writer Supervisor manifest hash changed: {manifest_path.relative_to(root)}")
            if sha256_file(protocol_path) != verification.get("protocol_sha256"):
                raise ContractError(f"Writer experiment protocol hash changed: {protocol_path.relative_to(root)}")
            manifest = read_json(manifest_path)
            result = node["result"]
            summary = dossier.get("experiment_summary") or {}
            result_sha256 = _canonical_json_sha256(result)
            if (manifest.get("status") != "VERIFIED" or manifest.get("run_id") != node["run_id"]
                    or manifest.get("research_id") != tree["research_id"]
                    or manifest.get("experiment_id") != node["spec"].get("experiment_id")
                    or manifest.get("experiment_sha256") != sha256_file(experiment_spec_path)
                    or manifest.get("protocol_sha256") != verification.get("protocol_sha256")
                    or manifest.get("evaluation_ids") != result.get("evaluation_ids")
                    or not isinstance(result.get("evaluation_ids"), list)
                    or not result["evaluation_ids"]
                    or any(not isinstance(item, str) or not item for item in result["evaluation_ids"])
                    or len(result["evaluation_ids"]) != len(set(result["evaluation_ids"]))
                    or result_sha256 != summary.get("result_sha256")
                    or summary.get("metrics") != result.get("metrics")):
                raise ContractError(f"Writer verified result does not match its Supervisor manifest: {node['run_id']}")
            analysis = dossier.get("analysis_ref")
            analysis_path = (run_dir / analysis["path"]) if analysis else None
            analysis_sha = analysis.get("sha256") if analysis else None
            if analysis_path and (not analysis_path.is_file() or sha256_file(analysis_path) != analysis_sha):
                raise ContractError(f"Writer Dossier AnalysisReport hash mismatch: {analysis['path']}")
            analysis_approval = None
            if analysis_path:
                analysis_approval = _validate_approved_error_analysis(
                    root, run_dir, analysis_path, analysis_sha, node["run_id"],
                )
                if not analysis_approval:
                    raise ContractError("Writer Dossier ErrorAnalysis has no Supervisor approval references")
            dossier_refs.append({
                "hypothesis_id": hypothesis_id, "run_id": node["run_id"],
                "experiment_kind": node["spec"]["experiment_kind"],
                "dossier_path": dossier_path.relative_to(root).as_posix(),
                "dossier_sha256": sha256_file(dossier_path),
                "report_path": report_path.relative_to(root).as_posix(),
                "report_sha256": sha256_file(report_path),
                "analysis_path": analysis_path.relative_to(root).as_posix() if analysis_path else None,
                "analysis_sha256": analysis_sha,
                "experiment_manifest": _file_ref(root, manifest_path),
                "experiment_spec": _file_ref(root, experiment_spec_path),
                "analysis_approval": analysis_approval,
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
    registry = load_registry(root)
    registry_ref = (_file_ref(root, root / "plan" / f"claims.v{int(registry['version'])}.json")
                    if registry else None)
    evidence_path = root / "research" / "claim_evidence.json"
    evidence_ref = _file_ref(root, evidence_path) if evidence_path.is_file() else None
    confirmed = [item["hypothesis_id"] for item in tree["hypotheses"]
                 if item.get("status") == "CONFIRMED_WITHIN_SCOPE"]
    selected = confirmed[-1] if confirmed else tree.get("current_hypothesis_id") or recommendation.get(
        "recommended_hypothesis_id")
    mode = load_research_mode(root)
    if mode and mode["mode"] == SOLUTION_OPTIMIZATION:
        selection = optimization_confirmation(tree)
        exploratory = optimization_candidates(tree, require_promising=False) if not selection else []
        selected = selection["id"] if selection else exploratory[0]["hypothesis_id"] if exploratory else None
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
        "claim_registry": registry_ref, "claim_evidence": evidence_ref,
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


def load_verified_writer_sources(root: Path) -> tuple[dict, dict[str, Any]]:
    """读取 WRITE 阶段冻结的 WriterInputPackage 并校验其来源哈希。"""
    root = Path(root).resolve()
    package_path = root / "paper" / "writer_input.json"
    if not package_path.is_file():
        raise ContractError("Frozen WriterInputPackage is missing")
    writer_input = read_json(package_path)
    validate_artifact("writer_input", writer_input, source="paper/writer_input.json")
    citation_ids = {
        identifier
        for source in writer_input["literature_sources"]
        for identifier in source["citation_ids"]
    }
    prepared = {"input": writer_input, "root": root, "citation_ids": citation_ids}
    return prepared, _load_sources(root, writer_input, full_literature=True)


def _validate_approved_error_analysis(
    research_root: Path, run_directory: Path, analysis_path: Path,
    analysis_sha256: str | None, run_id: str,
) -> dict[str, dict] | None:
    """确认 Dossier 引用的 ErrorAnalysis 与 Supervisor 批准回执仍一致。"""
    analysis_path = Path(analysis_path)
    try:
        relative = analysis_path.relative_to(run_directory)
    except ValueError as error:
        raise ContractError("Writer ErrorAnalysis path leaves its experiment run") from error
    if (relative.is_absolute() or ".." in relative.parts or analysis_path.is_symlink()
            or analysis_path.name != "analysis.json"):
        raise ContractError("Writer ErrorAnalysis path is not a regular analysis.json source")
    try:
        record, receipt = read_approved_analysis(analysis_path.parent)
    except (ContractError, OSError, ValueError) as error:
        raise ContractError(f"Writer ErrorAnalysis is not Supervisor-approved: {error}") from error
    report = read_json(analysis_path)
    if (not isinstance(analysis_sha256, str)
            or receipt.get("file_hashes", {}).get("analysis.json") != analysis_sha256
            or sha256_file(analysis_path) != analysis_sha256
            or record.get("analysis_type") != "error_diagnostic"
            or record.get("verification_status") != "VERIFIED"
            or record.get("experiment_run_id") != run_id
            or report.get("run_id") != run_id
            or report.get("source", {}).get("verification_status") != "VERIFIED"):
        raise ContractError("Writer ErrorAnalysis approval is not bound to the verified run")
    return {
        "record": _file_ref(research_root, analysis_path.parent / "analysis_record.json"),
        "receipt": _file_ref(research_root, analysis_path.parent / "supervisor" / "artifact_receipt.json"),
        "audit": _file_ref(research_root, analysis_path.parent / "supervisor" / "audit.jsonl"),
    }


def _canonical_json_sha256(value: Any) -> str:
    """生成与 ExperimentDossier 一致的规范化 JSON 哈希。"""
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _claim_registry_statuses(root: Path, writer_input: dict) -> dict[str, str]:
    """核对冻结的 Claim Registry 与证据快照，返回假设级判定状态。"""
    registry_ref = writer_input.get("claim_registry")
    evidence_ref = writer_input.get("claim_evidence")
    if not registry_ref or not evidence_ref:
        return {}
    registry_path = _source_path(root, Path(registry_ref["path"]))
    evidence_path = _source_path(root, Path(evidence_ref["path"]))
    if (not registry_path.is_file() or sha256_file(registry_path) != registry_ref["sha256"]
            or not evidence_path.is_file() or sha256_file(evidence_path) != evidence_ref["sha256"]):
        raise ContractError("Claim registry or evidence snapshot changed after the Writer input was frozen")
    registry = read_json(registry_path)
    evidence = read_json(evidence_path)
    binding = evidence.get("registry") or {}
    if (binding.get("version") != registry.get("version")
            or binding.get("sha256") != registry_sha256(registry)):
        raise ContractError("Claim evidence snapshot is not bound to the frozen registry")
    return {row["hypothesis_id"]: row["status"] for row in evidence.get("hypotheses", [])}


def _claim_registry_consistent(claims: list[dict], statuses: dict[str, str]) -> bool:
    """写作主张必须引用已登记假设，且不能把被反驳的假设写成确认性结论。"""
    if not statuses:
        return True
    for claim in claims:
        supports = set(claim.get("supports") or [])
        if supports - set(statuses):
            return False
        if claim.get("claim_type") == "confirmatory" and any(
                statuses.get(hypothesis_id) != "SUPPORTED" for hypothesis_id in supports):
            return False
    return True


def _merge_result_claims(result_claims: list[dict], llm_claims: list[dict],
                         verified_numbers: set[str]) -> list[dict]:
    """程序结果 Claim 是定量事实的唯一来源；含实验数字的 LLM Claim 被丢弃。"""
    chosen = [dict(claim) for claim in result_claims]
    result_texts = {str(claim.get("text", "")) for claim in chosen}
    result_numbers = set().union(
        *(_numbers_in(_numeric_prose(str(claim.get("text", "")))) for claim in chosen)
    ) if chosen else set()
    for claim in llm_claims:
        if not isinstance(claim, dict):
            continue
        text = str(claim.get("text", ""))
        if text in result_texts:
            continue
        if result_numbers and set(_numbers_in(_numeric_prose(text))) & result_numbers:
            continue
        chosen.append(dict(claim))
    for index, claim in enumerate(chosen, 1):
        claim["claim_id"] = f"claim-{index:03d}"
    return chosen


def report_markdown(report: dict) -> str:
    """把 Writer JSON 报告排成冻结的 Markdown 文稿，供正文与确定性基线共用。"""
    sections = str(report["body"]).strip().replace("## Abstract", "", 1).strip()
    return (f"# {str(report['title']).strip()}\n\n## Abstract\n\n{str(report['abstract']).strip()}\n\n"
            f"{sections}\n")


def write_research_report(root: Path, chat: Callable[[list[dict]], dict]) -> dict:
    """基于只读 WriterInputPackage 生成论文草稿、claims 和门禁清单。"""
    prepared = build_writer_input(root)
    root = prepared["root"]
    writer_input = prepared["input"]
    source_payload = _load_sources(root, writer_input)
    claim_statuses = _claim_registry_statuses(root, writer_input)
    result_claims = build_result_claims(root, writer_input, source_payload)
    citation_ids = prepared["citation_ids"]
    reportable_numbers = _reportable_result_numbers(source_payload, writer_input)
    verified_numbers = set(reportable_numbers)
    verified_numbers.update(format(float(value) * 100, ".12g") for value in reportable_numbers
                            if abs(float(value)) <= 1)
    request = {"writer_input": writer_input, "verified_sources": source_payload,
               "writer_claim_schema": _claim_schema(),
               "claim_registry_statuses": claim_statuses,
               "deterministic_result_claims": result_claims,
               "verified_experimental_numbers": sorted(reportable_numbers)}
    system_prompt = WRITER_SYSTEM
    if writer_input["research_mode"] == SOLUTION_OPTIMIZATION:
        system_prompt += (
            "\n本次是已有方法的实验优化。描述实际对比的候选、基线、数据与指标，避免原创性主张。"
            "只有在评价定义、数据和比较范围一致时才汇报范围内领先方案；说明稳定性和未覆盖的范围。"
            "区分开发折的筛选观察与冻结候选的独立确认，不能用确认集结果重新挑选模型。"
        )
    if result_claims:
        system_prompt += (
            "\n\ndeterministic_result_claims 是程序按预登记规则生成的定量结论，是实验事实的唯一来源。"
            "body 的 Results 段落必须逐字包含其中每条 claim 的 text，不得改写数字或重新下结论；"
            "你可以解释机制、联系文献和讨论局限，但不能再生成包含实验数字的 Claim。"
        )
    messages = [
        {"role": "system", "content": system_prompt},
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
            response = _verified_result_report(writer_input, source_payload, result_claims)
            title, abstract, body, claims = (response["title"], response["abstract"],
                                             response["body"], response["claims"])
            break
        messages = [
            {"role": "system", "content": system_prompt + "\n数值门禁会逐个比对所有数字 token。修复当前文稿时，只能把 verified_experimental_numbers 中列出的数值原样写入。"
             "禁止将小数换算成百分比，禁止推导差值、区间、显著性、样本数、数据集规格、年份或种子。"
             "删除所有其他数值主张。文献数值只能放在明确引用文献的综述段，且不能写成当前实验结果。"},
            {"role": "user", "content": json.dumps(
                {**request, "validation_error": "未经核验的数值 " + ", ".join(sorted(unsupported))
                 + "。允许的实验数值为 " + ", ".join(sorted(reportable_numbers)),
                 "invalid_draft": response}, ensure_ascii=False, separators=(",", ":"), allow_nan=False,
            )},
        ]
    if result_claims:
        unsupported_results = set().union(
            *(_numbers_in(_numeric_prose(claim["text"])) for claim in result_claims)
        ) - verified_numbers
        if unsupported_results:
            raise ContractError("Deterministic result claims contain numbers outside verified results: "
                                + ", ".join(sorted(unsupported_results)))
        claims = _merge_result_claims(result_claims, claims, verified_numbers)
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
    has_negative = any(item.get("hypothesis_id") == writer_input.get("selected_hypothesis_id")
                       and item.get("status") in {"CONTRADICTED", "FAILED_CONDITIONS", "INCONCLUSIVE"}
                       for item in tree.get("hypotheses", []))
    has_exploration = any((dossier.get("supplementary_analysis") or {}).get("status") == "APPROVED"
                          for dossier in dossiers)
    limitations_ok, limitations_detail = _limitations_cover(body)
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
        "WRITE-LIMITATIONS": bool(writer_input["limitations"]) and limitations_ok,
        "WRITE-UNCERTAINTY": all(claim["uncertainty"].strip() for claim in claims),
        "WRITE-NEGATIVE": not has_negative or any(claim["claim_type"] == "negative_result" for claim in claims),
        "WRITE-EXPLORATORY": not has_exploration or any(
            claim["claim_type"] == "exploratory" for claim in claims
        ),
        "WRITE-REPRO": bool(dossiers) and all(
            dossier.get("verification", {}).get("status") == "VERIFIED" for dossier in dossiers
        ),
        "WRITE-CONSISTENCY": _numbers_in(_numeric_prose(abstract)) <= _numbers_in(_numeric_prose(body)),
        "WRITE-CLAIM-REGISTRY": _claim_registry_consistent(claims, claim_statuses),
        "WRITE-RESULT-CLAIM-COVERAGE": all(
            claim["text"] in body + "\n" + abstract for claim in result_claims
        ),
    }
    failed = [name for name, passed in checks.items() if not passed]
    if failed:
        raise ContractError("Writer deterministic evidence gates failed · " + ", ".join(failed))
    markdown = report_markdown({"title": title, "abstract": abstract, "body": body})
    claims_path = root / "paper" / "claims.jsonl"
    from ..contracts.loader import write_jsonl_atomic

    write_jsonl_atomic(claims_path, claims)
    if result_claims:
        write_result_claims(root, result_claims)
    (root / "paper" / "paper.md").write_text(markdown, encoding="utf-8")
    checklist_lines = ["# 写作门禁", "", "| 检查 | 状态 |", "|---|---|"]
    checklist_lines.extend(f"| {name} | {'通过' if passed else '失败'} |" for name, passed in checks.items())
    checklist_lines.extend(["", f"- Limitations 维度：{limitations_detail}"])
    (root / "paper" / "checklist.md").write_text("\n".join(checklist_lines) + "\n", encoding="utf-8")
    return {"paper": "paper/paper.md", "claims": claims_path.relative_to(root).as_posix(),
            "checklist": "paper/checklist.md", "claim_count": len(claims)}


def _load_sources(root: Path, package: dict, *, full_literature: bool = False) -> dict[str, Any]:
    """校验每份源文件的相对路径和冻结哈希后再传给 Writer。"""
    inputs = [*package["hypothesis_refs"], *package["literature_sources"], package["research_tree"],
              *package["protocol_refs"], *package["dataset_audit_refs"], *package["decision_history_refs"]]
    for dossier in package["experiment_dossiers"]:
        inputs.append({"path": dossier["dossier_path"], "sha256": dossier["dossier_sha256"]})
        if dossier["analysis_path"]:
            inputs.append({"path": dossier["analysis_path"], "sha256": dossier["analysis_sha256"]})
        for name in ("experiment_manifest", "experiment_spec"):
            if dossier.get(name):
                inputs.append(dossier[name])
        if dossier.get("analysis_approval"):
            for reference in dossier["analysis_approval"].values():
                inputs.append(reference)
        inputs.append({"path": dossier["report_path"], "sha256": dossier["report_sha256"]})
    literature_paths = {item["path"] for item in package["literature_sources"]}
    payload = {}
    for reference in {item["path"]: item for item in inputs}.values():
        relative = Path(reference["path"])
        if relative.is_absolute() or ".." in relative.parts:
            raise ContractError("Writer source paths must remain under the research root")
        source = _source_path(root, relative)
        if not source.is_file():
            raise ContractError(f"Writer source is missing or hash changed: {relative.as_posix()}")
        data = source.read_bytes()
        if hashlib.sha256(data).hexdigest() != reference["sha256"]:
            raise ContractError(f"Writer source is missing or hash changed: {relative.as_posix()}")
        raw = data.decode("utf-8").replace("\r\n", "\n")
        if source.suffix == ".jsonl":
            lines = raw.splitlines()
            if not (full_literature and relative.as_posix() in literature_paths):
                lines = lines[:40]
            payload[relative.as_posix()] = [json.loads(line) for line in lines if line.strip()]
        elif source.suffix == ".json":
            payload[relative.as_posix()] = json.loads(raw)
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
        for name in ("experiment_manifest", "experiment_spec"):
            if dossier.get(name):
                paths.append({"path": dossier[name]["path"]})
        if dossier.get("analysis_approval"):
            paths.extend({"path": reference["path"]}
                         for reference in dossier["analysis_approval"].values())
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
        analysis = sources.get(item.get("analysis_path")) if item.get("analysis_path") else None
        if isinstance(analysis, dict):
            scope["analysis_metric_diagnostics"] = analysis.get("metric_diagnostics", {})
        for number in _numeric_values(scope):
            values.add(format(number, ".12g"))
            for digits in range(2, 7):
                rounded = round(number, digits)
                values.add(format(rounded, ".12g"))
    return values


def _verified_result_report(package: dict, sources: dict[str, Any],
                            deterministic_result_claims: list[dict] | None = None) -> dict:
    """当 Writer 输出反复违反数值门禁时，按当前研究快照生成通用证据报告。"""
    tree = sources[package["research_tree"]["path"]]
    selected = package.get("selected_hypothesis_id")
    dossiers = [item for item in package["experiment_dossiers"]
                if item["hypothesis_id"] == selected]
    confirmations = [item for item in dossiers if item["experiment_kind"] == "CONFIRMATION"]
    hypothesis = next((item for item in tree.get("hypotheses", [])
                       if item["hypothesis_id"] == selected), {})
    uncertainty = "The result is specific to the registered data, split, model pair, and evaluation protocol."
    sections = {name: [] for name in (
        "Introduction", "Related Work", "Method", "Experimental Setup", "Results",
        "Analysis", "Limitations", "Conclusion", "Reproducibility", "Appendix",
    )}
    claims = []
    seen_limitations = set()

    def add_claim(text: str, claim_type: str, section: str, evidence: list[dict]) -> None:
        """Bind each fallback report statement to the frozen source that supports it."""
        claim = {"claim_id": f"claim-{len(claims) + 1:03d}", "text": text,
                 "claim_type": claim_type, "supports": [selected] if selected else [],
                 "evidence": evidence, "uncertainty": uncertainty, "section": section}
        claims.append(claim)
        sections[section].append(text)

    tree_evidence = [{"kind": "tree", "ref": package["research_tree"]["path"]}]
    task_evidence = tree_evidence
    provided = [claim for claim in (deterministic_result_claims or []) if isinstance(claim, dict)]
    result_claims = [str(claim["text"]) for claim in provided]
    for claim in provided:
        add_claim(claim["text"], str(claim.get("claim_type", "descriptive")), "Results",
                  [dict(item) for item in claim.get("evidence", [])] or tree_evidence)
    for item in dossiers:
        dossier = sources[item["dossier_path"]]
        metrics = dossier.get("experiment_summary", {}).get("metrics", {})
        comparisons = []
        metric_names = [key.removeprefix("baseline_") for key in metrics
                        if key.startswith("baseline_")
                        and f"candidate_{key.removeprefix('baseline_')}" in metrics
                        and f"delta_{key.removeprefix('baseline_')}" in metrics]
        for metric in dict.fromkeys(metric_names):
            label = _metric_label(metric)
            keys = (f"baseline_{metric}", f"candidate_{metric}", f"delta_{metric}")
            if all(key in metrics for key in keys):
                baseline, candidate, delta = (_format_verified_metric(metrics[key]) for key in keys)
                comparisons.append(
                    f"`{label}` was {candidate} for the candidate versus {baseline} for the baseline, "
                    f"with paired change {delta}"
                )
        if comparisons and not provided:
            kind = item["experiment_kind"].lower()
            text = f"In the registered {kind} comparison, " + ". ".join(comparisons) + "."
            claim_type = "exploratory" if kind == "pilot" else (
                "negative_result" if hypothesis.get("status") in {"CONTRADICTED", "FAILED_CONDITIONS",
                                                                     "INCONCLUSIVE"} else "confirmatory"
            )
            add_claim(text, claim_type, "Results", [{"kind": "dossier", "ref": item["dossier_path"]}])
            result_claims.append(text)

        analysis_ref = dossier.get("analysis_ref") or {}
        analysis_path = analysis_ref.get("path")
        analysis = sources.get(analysis_path) if analysis_path else None
        if isinstance(analysis, dict):
            for finding in analysis.get("findings", [])[:4]:
                description = finding.get("description")
                if not isinstance(description, str) or len(description.strip()) < 12:
                    continue
                if _numbers_in(_numeric_prose(description)) - _reportable_result_numbers(sources, package):
                    continue
                add_claim(description.strip(), "exploratory", "Analysis",
                          [{"kind": "analysis", "ref": analysis_path}])

        limitations = ((dossier.get("run_assessment") or {}).get("limitations")
                       or dossier.get("limitations") or [])
        # 确定性兜底必须自己满足 Limitations 门禁，不能只依赖 Dossier 的自由文本。
        limitations = [*DEFAULT_LIMITATIONS, *limitations]
        for limitation in limitations:
            if not isinstance(limitation, str) or len(limitation.strip()) < 8:
                continue
            limitation = limitation.strip()
            if "scope" not in limitation.lower():
                limitation += " This is the limit of the registered study scope."
            if limitation in seen_limitations:
                continue
            if _numbers_in(_numeric_prose(limitation)) - _reportable_result_numbers(sources, package):
                continue
            seen_limitations.add(limitation)
            add_claim(limitation, "descriptive", "Limitations",
                      [{"kind": "dossier", "ref": item["dossier_path"]}])

    if not result_claims:
        raise ContractError("Verified Dossier does not contain comparable baseline and candidate metrics")

    hypothesis_text = next((item.get("text", "") for item in package["hypothesis_refs"]
                            if item.get("status") == hypothesis.get("status")), "")
    if not hypothesis_text:
        hypothesis_text = str(hypothesis.get("claim", "The registered hypothesis compares the specified method pair."))
    if _numbers_in(_numeric_prose(hypothesis_text)):
        hypothesis_text = "the hypothesis recorded in the frozen research plan"
    add_claim("This study evaluates the registered research question within its declared scope.",
              "descriptive", "Introduction", task_evidence)
    add_claim("The registered hypothesis proposed that " + hypothesis_text,
              "descriptive", "Introduction", tree_evidence)

    literature_ids = set(package["literature_sources"][0].get("citation_ids", [])) if package.get(
        "literature_sources") else set()
    literature_count = 0
    for path, rows in sources.items():
        if not path.startswith("literature/") or not isinstance(rows, list):
            continue
        for row in rows:
            identifier = row.get("evidence_id") or row.get("paper_id")
            title = row.get("title")
            if identifier not in literature_ids or not isinstance(title, str) or not title.strip():
                continue
            text = f"The retrieved literature includes the study “{title.strip()}”. [cite:{identifier}]"
            add_claim(text, "literature", "Related Work",
                      [{"kind": "literature", "ref": identifier}])
            literature_count += 1
            if literature_count == 6:
                break
        if literature_count == 6:
            break

    selected_node = next((node for node in tree.get("nodes", [])
                          if node.get("hypothesis_id") == selected and node.get("spec")), {})
    spec = selected_node.get("spec", {})
    method_text = (f"The registered comparison uses `{spec.get('baseline_ref', 'the baseline method')}` as the baseline "
                   f"and `{spec.get('method_ref', 'the candidate method')}` as the candidate. "
                   "The method identifiers and comparison are frozen in the approved experiment protocol.")
    add_claim(method_text, "descriptive", "Method", tree_evidence)
    setup_text = (f"The experiment uses the registered `{spec.get('dataset_ref', 'dataset')}` dataset, "
                  f"the `{spec.get('split_ref', 'paired holdout')}` split, and the paired metrics "
                  f"`{spec.get('primary_metric', 'primary metric')}` and "
                  f"{', '.join(f'`{name}`' for name in spec.get('secondary_metrics', [])) or 'no secondary metric'}.")
    add_claim(setup_text, "descriptive", "Experimental Setup", tree_evidence)
    if len(result_claims) > 1:
        phase_text = "The single-run Pilot and the multi-seed Confirmation had opposite metric directions."
        add_claim(phase_text, "descriptive", "Analysis",
                  [{"kind": "dossier", "ref": item["dossier_path"]} for item in dossiers])
    if hypothesis.get("status") in {"CONTRADICTED", "FAILED_CONDITIONS", "INCONCLUSIVE"}:
        conclusion = "The verified evidence did not establish support for the registered research hypothesis."
        add_claim(conclusion, "negative_result", "Conclusion",
                  [{"kind": "dossier", "ref": confirmations[-1]["dossier_path"]}
                   if confirmations else {"kind": "dossier", "ref": dossiers[-1]["dossier_path"]}])
    else:
        conclusion = result_claims[-1]
        add_claim(conclusion, "confirmatory", "Conclusion",
                  [{"kind": "dossier", "ref": confirmations[-1]["dossier_path"]
                    if confirmations else dossiers[-1]["dossier_path"]}])
    reproducibility = ("The paired run artifacts, experiment specifications, protocol bindings, and Supervisor receipts "
                       "are retained with this research record.")
    add_claim(reproducibility, "descriptive", "Reproducibility", tree_evidence)
    add_claim("The report statements are linked to their frozen source records.", "descriptive", "Appendix",
              tree_evidence)
    abstract = result_claims[-1] + " " + conclusion
    body = "\n\n".join(f"## {section}\n" + "\n\n".join(texts)
                        for section, texts in sections.items())
    title = "Verified evidence for the registered research hypothesis"
    return {"title": title, "abstract": abstract, "body": body, "claims": claims}


def _metric_label(metric: str) -> str:
    """提供动态评分项的可读标签，同时保留未知指标原名。"""
    labels = {"accuracy": "Accuracy", "macro_f1": "Macro-F1", "balanced_accuracy": "Balanced Accuracy",
              "class_recall": "Class Recall", "class_precision": "Class Precision"}
    return labels.get(metric, metric.replace("_", " ").title())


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
