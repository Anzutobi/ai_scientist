"""统一生成单次运行的 ExperimentDossier 与人工审查报告。"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from ..contracts.loader import now_iso, read_json, sha256_file, validate_artifact, write_json_atomic
from .experiment_procedure import primary_comparison


def build_experiment_dossier(run_directory: Path, node: dict, *, analysis_ref: dict | None,
                             assessment: dict | None, decision: dict | None,
                             failure: dict | None = None) -> dict:
    """从已冻结运行、Supervisor 清单和 Planner 决策构造可恢复的证据引用包。"""
    run_directory = Path(run_directory).resolve()
    spec = node["spec"]
    manifest_path = run_directory / "manifest.json"
    protocol_path = run_directory / "runtime_protocol.yaml"
    manifest_hash = sha256_file(manifest_path) if manifest_path.is_file() else None
    protocol_hash = sha256_file(protocol_path) if protocol_path.is_file() else None
    result = node.get("result") if node.get("status") == "VERIFIED" else None
    outcome = "EXECUTION_FAILURE"
    if node.get("status") in {"FAILED_POLICY", "QUARANTINED"}:
        outcome = "POLICY_BLOCKED"
    elif result is not None:
        outcome = "VERIFIED_RESULT" if assessment is not None else "ANALYSIS_UNAVAILABLE"
    experiment_summary = None
    if result is not None:
        experiment_summary = {
            "dataset_ref": spec["dataset_ref"], "baseline_ref": spec["baseline_ref"],
            "method_ref": spec["method_ref"], "primary_metric": spec["primary_metric"],
            "metrics": dict(result["metrics"]), "seed_count": len(spec["seeds"]),
            "result_sha256": _canonical_sha256(result),
        }
        if spec.get("control_ref"):
            experiment_summary["control_ref"] = spec["control_ref"]
        if spec.get("groups"):
            experiment_summary["groups"] = spec["groups"]
        if spec.get("comparisons"):
            experiment_summary["comparisons"] = spec["comparisons"]
        reference_group = primary_comparison(spec).get("reference_group", "baseline")
        counts = {str(cell["seed"]): cell["sample_counts"] for cell in result.get("cells", [])
                  if cell["arm"] == reference_group and "sample_counts" in cell}
        if counts:
            experiment_summary["sample_counts_by_seed"] = counts
    dataset_audit = _dataset_audit_reference(run_directory)
    limitations = list((assessment or {}).get("limitations", []))
    if result is not None and assessment is None:
        limitations.append("ErrorAnalysis or Planner assessment was unavailable; verified Supervisor results remain usable.")
    dossier = {
        "schema_version": 1,
        "dossier_id": f"DOS-{node['run_id']}", "research_id": node.get("research_id") or spec["research_id"],
        "hypothesis_id": spec["hypothesis_id"], "experiment_id": spec["experiment_id"],
        "run_id": node["run_id"], "experiment_kind": spec["experiment_kind"], "outcome_type": outcome,
        "verification": {
            "status": "VERIFIED" if result is not None else
                      "QUARANTINED" if node.get("status") in {"QUARANTINED", "FAILED_POLICY"} else
                      "FAILED" if node.get("status") in {"FAILED_ENGINEERING", "FAILED_CONDITIONS", "TIMED_OUT"}
                      else "NOT_RUN",
            "manifest_path": "manifest.json", "manifest_sha256": manifest_hash,
            "protocol_path": "runtime_protocol.yaml", "protocol_sha256": protocol_hash,
        },
        "experiment_summary": experiment_summary,
        "dataset_audit": dataset_audit,
        "analysis_ref": analysis_ref,
        "run_assessment": assessment,
        "research_decision": decision,
        "supplementary_analysis": node.get("exploratory_analysis"),
        "failure": failure,
        "limitations": limitations,
        "created_at": now_iso(),
    }
    validate_artifact("experiment_dossier", dossier)
    return dossier


def write_experiment_dossier(run_directory: Path, node: dict, *, analysis_ref: dict | None,
                             assessment: dict | None, decision: dict | None,
                             failure: dict | None = None) -> dict:
    """原子写入经 Schema 校验的 Dossier，并刷新唯一实验报告入口。"""
    run_directory = Path(run_directory).resolve()
    dossier = build_experiment_dossier(run_directory, node, analysis_ref=analysis_ref,
                                       assessment=assessment, decision=decision, failure=failure)
    folder = run_directory / "analysis"
    write_json_atomic(folder / "dossier.json", dossier)
    (folder / "report.md").write_text(render_experiment_report(dossier, node), encoding="utf-8")
    return dossier


def apply_dossier_decision(run_directory: Path, node: dict, decision: dict) -> dict | None:
    """把用户实际选择同步到已生成的 Dossier 与运行报告。"""
    path = Path(run_directory) / "analysis" / "dossier.json"
    if not path.is_file():
        return None
    dossier = read_json(path)
    if dossier.get("run_id") != node.get("run_id"):
        raise ValueError("Dossier run binding differs from the user decision")
    dossier["research_decision"] = dict(decision)
    validate_artifact("experiment_dossier", dossier)
    write_json_atomic(path, dossier)
    (path.parent / "report.md").write_text(render_experiment_report(dossier, node), encoding="utf-8")
    return dossier


def render_experiment_report(dossier: dict, node: dict) -> str:
    """以固定顺序呈现实验边界、可信结果、诊断、决策和证据链接。"""
    spec = node["spec"]
    verification = dossier["verification"]
    lines = ["# 实验运行报告", "", f"- 运行结论：{dossier['outcome_type']}",
             f"- 研究问题：{spec['research_question']}",
             f"- 假设：{spec['hypothesis_id']} · {spec['experiment_id']}",
             f"- 实验阶段：{spec['experiment_kind']}",
             f"- Supervisor 核验：{verification['status']}",
             f"- 数据：{spec.get('dataset_name', spec['dataset_ref'])}",
             f"- 对照与方法：{spec['baseline_ref']} → {spec['method_ref']}",
             f"- 主要指标：{spec['primary_metric']}"]
    if dossier["experiment_summary"] is not None:
        summary = dossier["experiment_summary"]
        lines.extend(["", "## 已核验指标", "", "| 指标 | 基线 | 候选 | 改善量 |",
                      "|---|---:|---:|---:|"])
        for name in (spec["primary_metric"], *spec["secondary_metrics"]):
            value = summary["metrics"]
            delta = value[f"delta_{name}"]
            direction = spec.get("metric_directions", {}).get(name)
            if direction is None and name in {"mae", "rmse"}:
                direction = "minimize"
            improvement = value.get(f"improvement_{name}", -delta if direction == "minimize" else delta)
            lines.append(f"| {name} | {value[f'baseline_{name}']:.4g} | "
                         f"{value[f'candidate_{name}']:.4g} | {improvement:+.4g} |")
        lines.append("改善量为正表示按协议登记方向改善。范围仅限本次数据、切分和种子。")
    if dossier["dataset_audit"]:
        audit = dossier["dataset_audit"]
        lines.extend(["", "## 数据质量审核", "", audit["summary"],
                      f"- 审核引用：[{audit['source_ref']}](../{audit['source_ref']})"])
    if dossier["analysis_ref"]:
        analysis_path = dossier["analysis_ref"]["path"]
        analysis_link = analysis_path.removeprefix("analysis/") if analysis_path.startswith("analysis/") else analysis_path
        lines.extend(["", "## 结果诊断", "",
                      f"确定性分析：[{analysis_path}]({analysis_link})"])
        for limitation in dossier["limitations"]:
            lines.append(f"- 局限：{limitation}")
    elif dossier["failure"]:
        lines.extend(["", "## 失败分类", "", dossier["failure"]["summary"],
                      f"- 分类：{dossier['failure']['category']} / {dossier['failure']['code']}",
                      f"- 科学结果可用：{'是' if dossier['failure']['scientific_result_available'] else '否'}"])
    if dossier["run_assessment"]:
        assessment = dossier["run_assessment"]
        lines.extend(["", "## Planner 单次实验判断", "",
                      str(assessment.get("reasoning_summary", "")),
                      f"- 科学状态：{assessment.get('scientific_status')}",
                      f"- 建议：{assessment.get('recommended_action')}"])
    decision = dossier["research_decision"]
    if decision:
        lines.extend(["", "## 研究级后续决策", "",
                      f"- 提议：{decision.get('proposed_action')}",
                      f"- Manager 处理：{decision.get('status')}",
                      f"- 原因：{decision.get('reason', decision.get('rejection_reason', ''))}"])
    lines.extend(["", "## 审计证据", "", f"- [ExperimentSpec](../experiment_spec.json)",
                  f"- [Supervisor manifest](../{verification['manifest_path']})",
                  f"- [生效实验协议](../{verification['protocol_path']})", ""])
    return "\n".join(lines)


def _dataset_audit_reference(run_directory: Path) -> dict | None:
    """从已核验的资源清单提取简短数据审核摘要与相对引用。"""
    manifest_path = run_directory / "resources" / "manifest.json"
    if not manifest_path.is_file():
        return None
    audit = read_json(manifest_path).get("dataset_audit")
    if not audit:
        return None
    feasibility = audit.get("feasibility", {})
    return {"status": audit.get("artifact_state", "APPROVED"),
            "summary": feasibility.get("reason", "数据质量产物已通过 Supervisor 审核。"),
            "source_ref": "resources/manifest.json#/dataset_audit"}


def _canonical_sha256(value: dict) -> str:
    """计算核验结果的规范 JSON 摘要，供 Dossier 绑定原始指标。"""
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()
