"""为生成式实验提供可复核的数据质量审核输入。"""
from __future__ import annotations

import json
import re
from pathlib import Path
import shutil
import time

import da_worker

from ..analysis.models import AnalysisTaskSpec
from ..analysis.service import DataAnalysisComponentError, DataAnalysisError, DataAnalysisService
from ..contracts.loader import read_json, sha256_file, write_json_atomic
from ..research.budget import remaining_seconds
from .resources import generated_contract_sha256, matches_audited_resources, prepare_resources, verify_resources
from ..supervisor.analysis_artifact_gate import read_approved_analysis


class DatasetAuditGenerator:
    """驱动 DA Worker 运行一个登记的统计 Skill，并交付机器可读结果。"""

    def __init__(self, dataset: dict, task_type: str, manifest: dict | None = None) -> None:
        """从冻结实验配置选择统计所需的字段。"""
        self.arguments = {name: dataset[name] for name in ("format", "target", "features", "delimiter")
                          if name in dataset}
        self.arguments["task_type"] = task_type
        if manifest:
            keys = ("canonical_dataset_id", "provider", "provider_version", "license_status", "target_column",
                    "id_columns", "feature_columns", "fields", "schema_issues", "target_classes",
                    "normalized_sha256", "rows", "columns")
            self.arguments["dataset_manifest"] = {key: manifest[key] for key in keys if key in manifest}
            if (features := dataset.get("features")) and dataset["source"].startswith("builtin:"):
                columns = manifest.get("feature_columns", [])
                if all(re.fullmatch(r"feature_\d+", name) and int(name[8:]) < len(columns) for name in features):
                    self.arguments["features"] = [columns[int(name[8:])] for name in features]

    def next_action(self, *, request, prepared, skills, history):
        """发出一次统计调用，随后只接受此次成功调用的 JSON。"""
        if not history:
            path = prepared.dataset_path.relative_to(prepared.workspace).as_posix()
            return da_worker.RunSkillAction("统计冻结数据质量", "audit_dataset_quality",
                                           {**self.arguments, "path": path})
        result = history[-1].get("result", {})
        if result.get("ok") is not True:
            # 执行器没有给出统计结果属于组件失败，不能据此判定数据不可用。
            raise DataAnalysisComponentError(
                "DA Worker 数据质量统计未成功 · " + (str(result.get("stderr") or result.get("stdout") or "")[:300]
                                                     or "执行器未返回可用输出"))
        try:
            stats = json.loads(result["stdout"])
        except (KeyError, TypeError, ValueError) as exc:
            raise DataAnalysisComponentError("DA Worker 数据质量报告不是有效 JSON") from exc
        if not isinstance(stats, dict) or not {"rows_checked", "sample_truncated", "blockers"} <= stats.keys():
            raise DataAnalysisComponentError("DA Worker 数据质量报告缺少必需字段")
        return da_worker.AnswerAction("提交数据质量统计供 Supervisor 审核",
                                      json.dumps(stats, ensure_ascii=False, sort_keys=True))


def research_data_fit(brief, hypothesis: dict, stats: dict, resource: dict) -> dict:
    """在质量审核之后，核对可从任务和冻结数据直接判断的适配约束。"""
    text = f"{brief.research_question}\n{brief.background}".lower()
    subject = text.split("第一阶段", 1)[0].split("请开展", 1)[0]
    source = resource.get("source", "")
    config = hypothesis["generated_plan"]
    interventions = config.get("data_interventions", [])
    medical_required = bool(re.search(r"医学表格|临床表格|临床数据|clinical tabular|medical tabular", subject))
    nonmedical_builtin = source in {"builtin:sklearn.digits", "builtin:sklearn.iris", "builtin:sklearn.wine"}
    counts = stats.get("class_counts_by_encoded_id") or []
    balanced = len(counts) >= 2 and min(counts) >= .8 * max(counts) and not stats.get("sample_truncated")
    minority_required = bool(re.search(r"少数类|minority.class|class imbalance", subject))
    constructs_imbalance = any(row["type"] == "class_downsampling" for row in interventions)
    blockers = []
    if medical_required and nonmedical_builtin:
        blockers.append("研究对象要求医学或临床数据，所选内置数据的研究对象不符。")
    if minority_required and balanced and not constructs_imbalance:
        blockers.append("类别近乎均衡，须先冻结目标类别及训练折内的不平衡构造。")
    if config["task_type"] == "classification" and not stats.get("sample_truncated") and counts and min(counts) < 3:
        blockers.append("至少一个类别不足三条样本，无法可靠建立训练、Pilot 与确认留出。")
    return {"verdict": "UNSUITABLE" if blockers else "PENDING_SEMANTIC_REVIEW",
            "reason": " ".join(blockers) or "可执行约束通过，交由 Planner 核对研究语义。",
            "dimensions": {"medical_required": medical_required, "source": source,
                           "minority_required": minority_required, "class_counts": counts,
                           "synthetic_conditions": interventions, "rows_checked": stats.get("rows_checked")},
            "scope": "合成干预结果适用于已冻结的数据和机制设定。" if interventions else
                     "结论仅覆盖已审数据所代表的对象、标签与实验条件。"}


def prepare_innovation_dataset(
    root: Path, hypothesis: dict, task: dict, state: dict, brief, planner, protocol, gateway_factory,
    *, byte_limit: int, offline: bool, research_root: Path | None = None,
) -> dict:
    """在创新模式的 PLAN 阶段冻结数据并审核，成功后才允许 Planner 设计 Pilot。"""
    root = Path(root).resolve()
    config = hypothesis["generated_plan"]
    manifest_path = root / "resources" / "manifest.json"
    deadline = time.monotonic() + remaining_seconds(state, task)
    if manifest_path.is_file():
        manifest = read_json(manifest_path)
        verify_resources(root, manifest)
        if (manifest.get("dataset_contract_sha256")
                and not matches_audited_resources(root, manifest, config, hypothesis["hypothesis_id"])):
            raise DataAnalysisError("已冻结的数据来源绑定到另一份实验契约")
        if manifest.get("dataset_audit"):
            cached = load_innovation_dataset_audit(root, hypothesis)
            return {**cached, "audit": cached["audit"]}
    else:
        manifest = prepare_resources(root, {"generated_plan": config}, deadline=deadline,
                                     byte_limit=byte_limit, offline=offline, pilot=None,
                                     input_run=research_root or (root if task.get("dataset_input") else None))
    resource = next((item for item in manifest["files"] if item["path"] == "dataset"), None)
    if resource is None:
        raise DataAnalysisError("创新数据快照缺少 dataset 资源")

    generator = DatasetAuditGenerator(config["dataset"], config["task_type"], manifest.get("dataset"))
    resource = {**resource, **({"dataset": manifest["dataset"]} if manifest.get("dataset") else {})}
    task_spec = AnalysisTaskSpec(
        task_id=f"dataset-audit-{hypothesis['hypothesis_id']}",
        research_id=state["run_id"], hypothesis_id=hypothesis["hypothesis_id"],
        analysis_type="dataset_audit", dataset_ref=config["dataset"]["ref"],
        parameters={
            "question": "在 Pilot 设计前，按冻结的数据格式与字段统计缺失、类型、标签、重复和潜在泄漏。",
            "dataset_contract": dict(generator.arguments), "max_actions": 2,
            "timeout_seconds": max(1, min(120, int(remaining_seconds(state, task)))),
            "max_wall_seconds": max(1, min(600, int(remaining_seconds(state, task)))),
        },
    )
    folder = root / "analysis" / "dataset_audit" / task_spec.task_id
    if folder.is_symlink():
        raise DataAnalysisError("数据审计目录不能是符号链接")
    approved = False
    if folder.exists():
        receipt_path = folder / "supervisor" / "artifact_receipt.json"
        if not receipt_path.is_file():
            audit_root = (root / "analysis" / "dataset_audit").resolve()
            if (folder.is_symlink() or not folder.resolve().is_relative_to(audit_root)
                    or any(path.is_symlink() for path in folder.rglob("*"))):
                raise DataAnalysisError("先前未完成的数据审计含越界或链接路径，保留检查点并停止重跑")
            shutil.rmtree(folder)
        else:
            receipt = read_json(receipt_path)
            if receipt.get("artifact_state") != "APPROVED":
                raise DataAnalysisError("先前的数据审计已被 Supervisor 隔离，保留审查记录")
            try:
                record, receipt = read_approved_analysis(folder)
            except (OSError, ValueError) as error:
                raise DataAnalysisError("先前批准的数据审计无法复核，保留检查点并停止重跑") from error
            if (record.get("task_id") != task_spec.task_id
                    or record.get("source_sha256") != resource["sha256"]
                    or record.get("status") != "COMPLETED"):
                raise DataAnalysisError("先前数据审计与当前冻结的数据不匹配")
            stats = read_json(folder / "answer.md")
            approved = True
    if not approved:
        review = protocol.review_analysis(task_spec.to_dict(), resource["sha256"])
        result = DataAnalysisService(
            gateway_factory, generator=generator,
        ).run(task_spec, dataset_path=root / "resources" / resource["path"],
              experiment_directory=root, protocol_record=review)
        record, receipt = result["record"], result["receipt"]
        stats = read_json(result["answer_path"])

    quality = {"verdict": "FAILED" if stats.get("blockers") else "PASSED", "blockers": stats.get("blockers", []),
               **({"data_status": stats["data_status"]} if stats.get("data_status") else {})}
    fit = research_data_fit(brief, hypothesis, stats, resource)
    if quality["blockers"]:
        assessment = {"verdict": "UNSUITABLE", "reason": "；".join(quality["blockers"])}
    elif fit["verdict"] == "UNSUITABLE":
        assessment = {key: fit[key] for key in ("verdict", "reason")}
    else:
        assessment = planner.assess_innovation_dataset(brief, hypothesis, stats, resource)
        fit.update(assessment)
    audit = {
        "scope": "research", "directory": f"analysis/dataset_audit/{task_spec.task_id}",
        "task_id": task_spec.task_id, "record_sha256": sha256_file(folder / "analysis_record.json"),
        "hypothesis_id": hypothesis["hypothesis_id"],
        "artifact_receipt_sha256": sha256_file(folder / "supervisor" / "artifact_receipt.json"),
        "artifact_state": receipt["artifact_state"], "quality": quality, "research_data_fit": fit,
        "feasibility": assessment,
    }
    if research_root is not None and root != Path(research_root).resolve():
        audit["preflight_root"] = root.relative_to(Path(research_root).resolve()).as_posix()
    manifest["dataset_contract_sha256"] = generated_contract_sha256(config)
    manifest["dataset_audit"] = audit
    write_json_atomic(manifest_path, manifest)
    return {"audit": audit, "statistics": stats, "resource": resource}


def load_innovation_dataset_audit(root: Path, hypothesis: dict, *, require_suitable: bool = False,
                                  preflight_root: Path | None = None) -> dict:
    """在 Planner 起草 Pilot 前复核冻结数据、Supervisor 回执及统计哈希。"""
    root = Path(preflight_root).resolve() if preflight_root is not None else Path(root).resolve()
    manifest = read_json(root / "resources" / "manifest.json")
    audit = manifest.get("dataset_audit", {})
    folder = _audit_directory(root, audit)
    try:
        record, receipt = read_approved_analysis(folder, expected_record_sha256=audit["record_sha256"])
    except (KeyError, OSError, ValueError) as error:
        raise DataAnalysisError(f"所选 Idea 的数据质量审核无法复核 · {error}") from error
    dataset = next((item for item in manifest.get("files", []) if item.get("path") == "dataset"), None)
    if (audit.get("hypothesis_id") != hypothesis.get("hypothesis_id") or audit.get("scope") != "research"
            or not matches_audited_resources(root, manifest, hypothesis["generated_plan"], hypothesis["hypothesis_id"])
            or not dataset or record.get("source_sha256") != dataset.get("sha256")
            or receipt.get("artifact_state") != "APPROVED"
            or audit.get("artifact_state") != "APPROVED"
            or (require_suitable and audit.get("feasibility", {}).get("verdict") != "SUITABLE")):
        raise DataAnalysisError("数据质量审核未批准当前 Idea")
    verify_resources(root, manifest)
    stats = read_json(folder / "answer.md")
    return {"audit": audit, "statistics": stats,
            "resource": {**dataset, **({"dataset": manifest["dataset"]} if manifest.get("dataset") else {})}}


def _audit_directory(root: Path, audit: dict) -> Path:
    """将研究级审计产物解析到运行根目录内，拒绝越界和符号链接。"""
    relative = Path(audit.get("directory", ""))
    if relative.is_absolute() or ".." in relative.parts or not relative.parts:
        raise DataAnalysisError("数据审计目录引用无效")
    folder = root / relative
    if (folder.is_symlink() or not folder.resolve().is_relative_to(root)
            or (folder / "analysis_record.json").is_symlink()
            or (folder / "supervisor" / "artifact_receipt.json").is_symlink()):
        raise DataAnalysisError("数据审计路径离开运行目录")
    if sha256_file(folder / "supervisor" / "artifact_receipt.json") != audit.get("artifact_receipt_sha256"):
        raise DataAnalysisError("数据审计 Supervisor 回执已更改")
    return folder
