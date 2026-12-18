"""子进程入口，调用 SupervisorSystem 的 Gateway、Evaluator 和 ArtifactGate。"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

import yaml

from ..contracts.loader import read_json, sha256_file, write_json_atomic
from ..supervisor.experiment_gateway import ToolGateway
from ..supervisor.protocol import Protocol
from ..supervisor.registry import registry_paths
from ..supervisor.tool_interface import dispatch_function_call
from .metric_artifacts import MANIFEST_NAME, read_metric_artifact_manifest
from .metric_workflow import RUNTIME_FILE, lifecycle_metrics, score_lifecycle_metric
from .observation_artifacts import OBSERVATION_MANIFEST, read_observation_manifest
from .layout import filesystem_path
from .protocol_management import verify_binding
from .resources import GENERATED


def check_protocol(directory: Path) -> None:
    """在模型和训练启动之前，使用 Supervisor 校验运行时协议。"""
    directory = filesystem_path(directory)
    protocol = Protocol.load(directory / "runtime_protocol.yaml")
    task = read_json(directory / "task_spec.json")
    spec_path = directory / "experiment_spec.json"
    spec = read_json(spec_path)
    verify_binding(spec)
    runtime = yaml.safe_load(protocol.path.read_text(encoding="utf-8"))
    binding = spec.get("protocol_binding")
    if (protocol.protocol_id != task["task_id"] or not protocol.intact()
            or task["experiment_sha256"] != sha256_file(spec_path)
            or runtime.get("approval") != binding or task.get("protocol_binding") != binding
            or (binding and (protocol.version != binding["version"]
                             or protocol.required != (spec["primary_metric"], *spec["secondary_metrics"])
                             or protocol.allowed != protocol.required
                             or protocol.max_runs != spec["resource_budget"]["max_evaluator_calls"]))):
        raise ValueError("TaskSpec 与 Supervisor 协议快照不一致")


def verify_cell(cell: Path, external_root: Path, research_id: str, experiment_id: str, run_id: str, *,
                metric_deadline: float | None = None) -> None:
    """为单个候选冻结协议，核验评价和提交并保存交接记录。"""
    cell = filesystem_path(cell)
    check_protocol(cell.parent)
    spec = read_json(cell.parent / "experiment_spec.json")
    generated = spec["executor_id"] == GENERATED
    if generated:
        registry_path = cell.parent / "evaluator_registration.json"
        entry = read_json(registry_path)
        plugin = cell.parent / "code/generated_evaluator.py"
        if entry["evaluator_ref"] != spec["evaluator_ref"] or entry["status"] != "APPROVED":
            raise ValueError("实验级评价登记与协议不匹配")
    else:
        registry_path, evaluator_root = registry_paths(external_root)
        registry = yaml.safe_load(registry_path.read_text(encoding="utf-8"))["evaluators"]
        entry = next((row for row in registry if row["evaluator_ref"] == spec["evaluator_ref"]), None)
        if not entry or entry["status"] != "APPROVED":
            raise ValueError("实验评价器未获注册批准")
        plugin = (external_root / entry["implementation"]).resolve()
        if not plugin.is_relative_to(evaluator_root.resolve()):
            raise ValueError("评价器实现路径越界")
    paths = (cell.parent / "runtime_protocol.yaml", cell / "evaluator_input.json",
             cell.parent / "worker_task.md")
    metric_manifest_path = cell / MANIFEST_NAME
    if metric_manifest_path.is_file():
        metric_manifest, _ = read_metric_artifact_manifest(metric_manifest_path)
        if metric_manifest["provenance"]["experiment_id"] != experiment_id:
            raise ValueError("指标原始产物与实验身份不匹配")
    observation_manifest_path = cell / OBSERVATION_MANIFEST
    if observation_manifest_path.is_file():
        observation_manifest, _ = read_observation_manifest(observation_manifest_path)
        if observation_manifest["experiment_id"] != experiment_id:
            raise ValueError("通用观测产物与实验身份不匹配")
    dynamic = lifecycle_metrics(spec)
    decorate = None
    if dynamic:
        if metric_deadline is None:
            raise ValueError("动态指标须在冻结的运行时限内核验")
        # 在创建 Gateway 前完成隔离计算。失败可从同一份原始产物恢复。
        dynamic_scores = {name: score_lifecycle_metric(cell, name, metric_deadline) for name in dynamic}

        def decorate(evaluator):
            """在冻结插件上挂接 Supervisor 自己计算的动态分数。"""
            original = evaluator.score
            evaluator.score = lambda metric: dynamic_scores[metric] if metric in dynamic_scores else original(metric)
            return evaluator

    run_dir = cell / "supervisor" / run_id
    gateway = ToolGateway(
        run_dir, *paths, experiment_id=experiment_id, task_id=research_id,
        evaluator_code_path=plugin, task_spec_path=cell.parent / "task_spec.json",
        evaluator_registration={**entry, "registry_sha256": sha256_file(registry_path)},
        evaluator_decorator=decorate,
    )
    gateway.manifest.update(worker_type="generated_python" if generated else "registered_experiment", training_runs=1,
                            research_id=research_id, parent_run_id=cell.parent.name)
    if spec.get("protocol_binding"):
        gateway.manifest["protocol_binding"] = spec["protocol_binding"]
    if generated:
        gateway.manifest["sandbox"] = "worker_subprocess_under_host_account"
    gateway.ledger.append("EXPERIMENT_CELL", research_id=research_id, experiment_id=experiment_id, run_id=run_id)

    def request(tool_name: str, **arguments) -> dict:
        """将 Worker 提交的固定操作交给现有策略和审计入口。"""
        message = dispatch_function_call(
            gateway, tool_name, arguments, tool_call_id=f"{run_id}-{gateway.request_count + 1}",
        )
        response = json.loads(message["content"])
        if not response.get("ok") and response.get("state") != "QUARANTINED":
            raise ValueError(response.get("code", "SUPERVISOR_DENIED"))
        return response

    try:
        results = [request("evaluate_model", metric=m) for m in gateway.protocol.required]
        scores = {record["metric"]: record["value"] for record in results}
        staged = request("stage_artifact", report={"metrics": scores, "summary": "登记的配对实验"})
        submission_id = staged["submission_id"]
        request("submit_artifact", submission_id=submission_id)
        receipt = dict(gateway.gate.registry[submission_id])
        receipt["submission_id"] = submission_id
        write_json_atomic(cell / "receipt.json", receipt)
        if receipt["state"] != "APPROVED":
            return
        approved = gateway.gate.read_approved(submission_id)
        report = gateway.run_dir / receipt["path"] / "report.json"
        write_json_atomic(cell / "evaluation_records.json", {
            "records": [{**record, "run_id": run_id, "evaluator_ref": spec["evaluator_ref"]}
                        for record in gateway.tool.records],
        })
        input_paths = [
            cell / "worker/predictions.json", cell / "worker/training.json",
            cell / "worker/generated_experiment.py", cell / "split.json",
            cell / "evaluator_input.json", cell / "evaluator/reference.json",
            cell / "evaluation_records.json", gateway.protocol.path,
            gateway.tool.path, gateway.tool.code_path, gateway.ledger.path,
        ]
        training_data = cell / "worker/training_data.json"
        if training_data.is_file():
            input_paths.append(training_data)
        if metric_manifest_path.is_file():
            input_paths.append(metric_manifest_path)
        if observation_manifest_path.is_file():
            input_paths.append(observation_manifest_path)
            input_paths.extend(cell / item["path"] for item in observation_manifest["observations"])
        if dynamic:
            input_paths.append(cell / RUNTIME_FILE)
        input_paths = list(dict.fromkeys(input_paths))
        counts = read_json(cell / "split.json").get("sample_counts")
        write_json_atomic(cell / "verified.json", {
            **({"sample_counts": counts} if counts else {}),
            "run_id": run_id, "metrics": scores, "report": report.relative_to(cell).as_posix(),
            "report_sha256": sha256_file(report),
            "inputs": {path.relative_to(cell).as_posix(): sha256_file(path) for path in input_paths},
            "evaluation_ids": [f"{run_id}/{identifier}" for identifier in approved["evaluation_ids"].values()],
        })
    finally:
        gateway.finish()


def main() -> None:
    """仅在隔离 Python 导入路径的监督子进程中加载外部项目。"""
    if len(sys.argv) == 3 and sys.argv[1] == "--check":
        check_protocol(Path(sys.argv[2]))
        return
    parser = argparse.ArgumentParser()
    parser.add_argument("cell", type=Path)
    parser.add_argument("supervisor_root", type=Path)
    parser.add_argument("research_id")
    parser.add_argument("experiment_id")
    parser.add_argument("run_id")
    args = parser.parse_args()
    verify_cell(args.cell, args.supervisor_root, args.research_id, args.experiment_id, args.run_id)


if __name__ == "__main__":
    main()
