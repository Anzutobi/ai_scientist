"""编译运行协议，在独立子进程中执行训练和 Supervisor 核验。"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from typing import Callable

import da_worker
import yaml

from ..contracts.loader import ContractError, read_json, sha256_file, validate_artifact, write_json_atomic
from ..analysis.models import AnalysisTaskSpec
from ..analysis.research_result_adapter import SAMPLE_SIDECARS
from ..analysis.service import (DataAnalysisError, DataAnalysisService, ResearchAnalysisGenerator)
from ..analysis.supervisor_gateway import SupervisorAnalysisGatewayClient
from ..supervisor.analysis_artifact_gate import read_approved_analysis
from ..supervisor.registry import registry_paths
from .backends import GENERATED, ExecutionBackend
from .catalog import experiment_entry, load_dataset
from .dataset_audit import DatasetAuditGenerator
from .generated_evaluator import AUDIT_METRICS, PROBABILITY_METRICS, validate_metrics
from .data_intervention import experiment_pairs
from .experiment_procedure import (experiment_arms, experiment_comparisons, experiment_groups,
                                   primary_comparison)
from .generated_worker import (DEFAULT_WORKER_REPAIRS, GeneratedWorkerError, WorkerRepairExhausted,
                               audit_evaluator_inputs, prepare_cells, train)
from .metric_artifacts import MANIFEST_NAME, read_metric_artifact_manifest, write_cell_metric_manifest
from .observation_artifacts import OBSERVATION_MANIFEST, read_observation_manifest
from .metric_workflow import (PILOT_BINDINGS_FILE, RUNTIME_FILE, MetricDefinitionRevision, MetricUnavailable, approved_definitions,
                              lifecycle_metrics, prepare_metric_run, require_confirmation_metrics, required_observations)
from .intent import SOLUTION_OPTIMIZATION, load_research_mode
from .layout import filesystem_path
from .planner import PlannerError
from .protocol_management import verify_binding
from .resources import (prepare_resources, resource_budget_problems, runtime_capacity_problems,
                        scale_experiment_split, verify_resources)
from .worker_container import IsolationError, WorkerContainer, execution_mode
from .worker_agent import prepare_implementation
from .worker_environment import EnvironmentUnavailable

SOURCE_FILES = ("worker.py", "worker_agent.py", "supervisor_bridge.py", "execution.py", "manager.py", "catalog.py")

GENERATED_FILES = ("generated_worker.py", "generated_runner.py", "generated_evaluator.py", "resources.py",
                   "data_intervention.py", "experiment_procedure.py", "observation_artifacts.py",
                   "worker_environment.py", "worker_container.py", "backends.py")


class ExecutionError(RuntimeError):
    """将超时、工程失败、协议拒绝分开交给 Manager。"""

    def __init__(self, status: str, detail: str) -> None:
        """保留研究树可直接呈现的错误状态。"""
        super().__init__(detail)
        self.status = status


class SupervisorAdapter:
    """把登记好的固定训练任务接入外部 SupervisorSystem。"""

    def __init__(self, root: Path, worker_chat: Callable | None = None, *,
                 max_resource_bytes: int = 10**9, offline: bool = False, max_repairs: int = DEFAULT_WORKER_REPAIRS,
                 generated_chat: Callable | None = None, input_run: Path | None = None,
                 trusted_generated: bool = False, enable_dataset_audit: bool = False,
                 analysis_protocol_review: Callable[[dict, str], dict] | None = None,
                 dataset_feasibility_review: Callable[[dict, dict, dict], dict] | None = None,
                 preflight_resources: Path | None = None) -> None:
        """读取监督项目中已批准的评价器登记，供执行前校验。"""
        self.root = root.resolve()
        self.worker_chat = worker_chat
        self.generated_chat = generated_chat or worker_chat
        self.max_resource_bytes, self.offline, self.max_repairs = max_resource_bytes, offline, max_repairs
        self.input_run = input_run
        self.preflight_resources = Path(preflight_resources).resolve() if preflight_resources else None
        self.trusted_generated = trusted_generated
        self.enable_dataset_audit = enable_dataset_audit
        self.analysis_protocol_review = analysis_protocol_review
        self.dataset_feasibility_review = dataset_feasibility_review
        if enable_dataset_audit and not (callable(analysis_protocol_review) and callable(dataset_feasibility_review)):
            raise ExecutionError("FAILED_ENGINEERING", "数据审计需要 ProtocolManagement 和 Planner 审核器")
        self.analysis_service = (DataAnalysisService(
            self.create_analysis_gateway, generator=ResearchAnalysisGenerator(self.generated_chat),
        ) if callable(self.generated_chat) and callable(analysis_protocol_review) else None)
        registry_path, self.evaluator_root = registry_paths(self.root)
        if not registry_path.is_file():
            raise ExecutionError("FAILED_ENGINEERING", f"缺少 Supervisor 评价器登记表 {registry_path}")
        registry = yaml.safe_load(registry_path.read_text(encoding="utf-8"))
        self.evaluators = {row["evaluator_ref"]: row for row in registry["evaluators"]
                           if row.get("status") == "APPROVED"}

    def execute(self, research_id: str, spec: dict, directory: Path,
                pilot_directory: Path | None = None, *, metric_revision_directory: Path | None = None) -> dict:
        """运行配对训练，通过可信 Evaluator 和 ArtifactGate 交付结果。"""
        validate_artifact("experiment", spec)
        verify_binding(spec)
        locked_parameters = {}
        if ref := spec.get("scientific_protocol_ref"):
            from .scientific_protocol import load_review

            if self.input_run is None:
                raise ExecutionError("FAILED_POLICY", "科学协议执行需要可核验的研究运行目录")
            review = load_review(self.input_run, spec["hypothesis_id"], ref, research_id)
            mapping = review["execution_assessment"]
            if spec["executor_id"] != GENERATED and mapping.get("mapping_version") == 2:
                locked_parameters = {group["role"]: group["configuration"] for group in mapping["groups"].values()
                                     if group["configuration"]}
        backend = ExecutionBackend.for_executor(spec["executor_id"])
        if backend is ExecutionBackend.GENERATED_PYTHON:
            return self._execute_generated(research_id, spec, directory.resolve(), pilot_directory, metric_revision_directory)
        entry = experiment_entry(spec["executor_id"])
        if entry and not spec.get("metric_directions"):
            metrics = {spec["primary_metric"], *spec["secondary_metrics"]}
            spec = {**spec, "metric_directions": {
                metric: entry["metric_directions"][metric] for metric in metrics
                if metric in entry["metric_directions"]
            }}
        evaluator = self.evaluators.get(spec["evaluator_ref"])
        metrics = {spec["primary_metric"], *spec["secondary_metrics"]}
        refs = ("dataset_ref", "split_ref", "evaluator_ref")
        methods = experiment_arms(spec)
        primary = primary_comparison(spec)
        target_method = methods.get(primary.get("target_group")) if primary else None
        if (not entry or not evaluator
                or any(spec[key] != entry[key] for key in refs)
                or target_method not in entry["method_refs"]
                or not set(methods.values()) <= {entry["baseline_ref"], *entry["method_refs"]}
                or len(set(methods.values())) != len(methods)
                or spec.get("task_type", entry["task_type"]) != entry["task_type"]
                or not metrics <= set(entry["metrics"])
                or not metrics <= set(evaluator["supported_metrics"])
                or set(spec["metric_directions"]) != metrics
                or any(direction != entry["metric_directions"].get(metric)
                       for metric, direction in spec["metric_directions"].items())):
            raise ExecutionError("FAILED_POLICY", "实验资源或指标与登记项不一致")
        self._validate_evaluator(evaluator)
        deadline = time.monotonic() + spec["resource_budget"]["max_wall_seconds"]
        directory = directory.resolve()
        directory.mkdir(parents=True, exist_ok=False)
        self._compile(spec, directory)
        self._invoke("supervisor_bridge", ["--check", directory], directory, deadline, "FAILED_POLICY")
        try:
            def implement(messages):
                """将 Worker 的模型请求限制在本次实验的剩余时间内。"""
                return self.worker_chat(messages, timeout=deadline - time.monotonic())

            frozen = None
            if pilot_directory is not None:
                self.collect(pilot_directory, read_json(pilot_directory / "experiment_spec.json"))
                frozen = {group: (pilot_directory / "code" / f"worker_{group}.py").read_text(encoding="utf-8")
                          for group in experiment_arms(spec)}
            prepare_implementation(directory, spec, implement if self.worker_chat else None, frozen,
                                   locked_parameters=locked_parameters)
        except ValueError as exc:
            raise ExecutionError("FAILED_ENGINEERING", str(exc)) from exc
        self._prepare_cells(spec, directory)
        for cell in sorted(directory.glob("cell-*")):
            self._invoke("worker", [cell / "worker"], cell / "worker", deadline, "FAILED_ENGINEERING")
        return self._verify_run(research_id, spec, directory, deadline)

    def create_analysis_gateway(self, *, task_spec: dict, workspace: Path, dataset_path: Path,
                                experiment_directory: Path, verified_run: dict | None,
                                protocol_record: dict | None, skills_directory: Path | None = None):
        """为 DA Worker 的分析任务创建专用的 Supervisor 网关。"""
        return SupervisorAnalysisGatewayClient(
            self,
            task_spec=task_spec,
            workspace=workspace,
            dataset_path=dataset_path,
            experiment_directory=experiment_directory,
            verified_run=verified_run,
            protocol_record=protocol_record,
            skills_directory=skills_directory or Path(da_worker.__file__).resolve().parent / "skills",
        )

    def verify_analysis_artifacts(self, analysis_directory: Path) -> dict:
        """Recheck the verified source run, then pass ErrorAnalysis files through ArtifactGate."""
        analysis_directory = Path(analysis_directory).resolve()
        task_path = analysis_directory / "analysis_task.json"
        record_path = analysis_directory / "analysis_record.json"
        task, record = read_json(task_path), read_json(record_path)
        if task.get("analysis_type") != "error_diagnostic":
            raise ExecutionError("FAILED_POLICY", "Research ErrorAnalysis gate requires an error_diagnostic task")
        run_id = task.get("parameters", {}).get("experiment_run_id")
        experiment_directory = analysis_directory.parent.parent
        spec = read_json(experiment_directory / "experiment_spec.json")
        manifest_path = experiment_directory / "manifest.json"
        manifest = read_json(manifest_path)
        result = self.collect(experiment_directory, spec)
        result_sha = hashlib.sha256(json.dumps(result, ensure_ascii=False, sort_keys=True,
                                               separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()
        manifest_sha = sha256_file(manifest_path)
        source_sha = hashlib.sha256(json.dumps(
            {"manifest_sha256": manifest_sha, "result_sha256": result_sha},
            sort_keys=True, separators=(",", ":"),
        ).encode("utf-8")).hexdigest()
        if (record.get("source_sha256") != source_sha
                or result.get("verification_status") != "VERIFIED" or result.get("run_id") != run_id
                or manifest.get("status") != "VERIFIED" or manifest.get("run_id") != run_id
                or task["parameters"].get("source_manifest_sha256") != manifest_sha
                or task["parameters"].get("source_result_sha256") != result_sha
                or record.get("experiment_protocol_sha256") != sha256_file(experiment_directory / "runtime_protocol.yaml")
                or record.get("source_manifest_sha256") != manifest_sha
                or record.get("source_result_sha256") != result_sha):
            raise ExecutionError("FAILED_POLICY", "ErrorAnalysis source no longer matches Supervisor-verified results")
        supervisor_dir = analysis_directory / "supervisor"
        supervisor_dir.mkdir(parents=True, exist_ok=True)
        write_json_atomic(supervisor_dir / "analysis_protocol.json", {
            "schema_version": 1,
            "task_id": task["task_id"],
            "analysis_type": task["analysis_type"],
            "task_spec_sha256": sha256_file(task_path),
            "source_sha256": record["source_sha256"],
            "verification_status": "VERIFIED",
            "max_artifact_bytes": 20_000_000,
        })
        deadline = time.monotonic() + 30
        self._invoke("analysis_bridge", ["gate", analysis_directory], supervisor_dir,
                     deadline, "FAILED_POLICY")
        receipt = read_json(supervisor_dir / "artifact_receipt.json")
        if receipt.get("artifact_state") != "APPROVED":
            raise ExecutionError("FAILED_POLICY", "ErrorAnalysis artifacts were quarantined by Supervisor")
        return receipt

    def _task_budget(self) -> dict | None:
        """读取冻结任务的资源预算；直接执行测试没有任务文件时返回空。"""
        if not self.input_run or not (self.input_run / "task.yaml").is_file():
            return None
        from .budget import effective_task

        try:
            return effective_task(self.input_run).get("budget")
        except (ContractError, ValueError):
            return None

    def _execute_generated(self, research_id: str, spec: dict, directory: Path, pilot: Path | None,
                           metric_revision: Path | None = None) -> dict:
        """冻结数据和评价定义，再运行 Worker 自行编写的训练实现。"""
        config = spec.get("generated_plan")
        validate_artifact("generated_plan", config)
        requirements = config.get("compute_requirements")
        if isinstance(requirements, dict):
            budget = self._task_budget()
            resource_problems = runtime_capacity_problems(requirements)
            if budget:
                resource_problems = [*resource_budget_problems(requirements, budget), *resource_problems]
            if resource_problems:
                raise ExecutionError("FAILED_CONDITIONS", "RESOURCE_BLOCKED · " + "；".join(resource_problems))
        metrics = [spec["primary_metric"], *spec["secondary_metrics"]]
        methods = experiment_arms(spec)
        if (spec.get("task_type") != config["task_type"] or spec["dataset_ref"] != config["dataset"]["ref"]
                or spec["evaluator_ref"] != "generated.metrics.v1" or spec["split_ref"] != "generated-holdout-v1"
                or not set(metrics) <= config["metrics"].keys()
                or len(set(metrics)) != len(metrics) or len(methods) < 2
                or len(set(methods.values())) != len(methods)
                or spec.get("metric_directions") != {key: config["metrics"][key]["direction"] for key in metrics}):
            raise ExecutionError("FAILED_POLICY", "通用实验协议与资源或指标定义不匹配")
        procedure = spec.get("experimental_procedure", {})
        if procedure and not all(isinstance(procedure.get(group), dict) for group in methods):
            raise ExecutionError("FAILED_POLICY", "每个实验组须绑定独立的训练步骤")
        if not experiment_comparisons(spec):
            raise ExecutionError("FAILED_POLICY", "实验须登记组间比较")
        definitions = {key: config["metrics"][key] for key in metrics}
        dynamic = approved_definitions(spec)
        if dynamic:
            required_observations(spec)
        if dynamic and set(spec.get("metric_definition_hashes", {})) != set(dynamic):
            raise MetricUnavailable("DEFINITION_REVIEW_FAILED", "实验协议未冻结科学定义摘要")
        if dynamic and spec["experiment_kind"] == "CONFIRMATION" and pilot is None:
            raise MetricUnavailable("IMPLEMENTATION_PENDING", "正式实验需要经过核验的 Pilot 绑定")
        deadline = time.monotonic() + spec["resource_budget"]["max_wall_seconds"]
        if metric_revision:
            self._check_metric_revision_source(metric_revision, spec)
        if pilot:
            pilot_spec = read_json(pilot / "experiment_spec.json")
            keys = ("generated_plan", "task_type", "dataset_ref",
                    "primary_metric", "secondary_metrics")
            if (any(spec.get(key) != pilot_spec.get(key) for key in keys)
                    or experiment_arms(spec) != experiment_arms(pilot_spec)
                    or experiment_comparisons(spec) != experiment_comparisons(pilot_spec)
                    or spec.get("experimental_procedure") != pilot_spec.get("experimental_procedure")):
                raise ExecutionError("FAILED_POLICY", "确认实验更改了预实验的资源或方法")
            pilot_result = self.collect(pilot, pilot_spec)
            if dynamic:
                require_confirmation_metrics(spec, pilot_result.get("metric_bindings", {}))
        try:
            ranges = validate_metrics({key: value for key, value in definitions.items() if key not in dynamic},
                                      spec["task_type"], has_targets="target" in config["dataset"],
                                      distance=config.get("clustering", {}).get("distance", "euclidean"))
        except (ArithmeticError, SyntaxError, TypeError, ValueError) as exc:
            raise ExecutionError("FAILED_POLICY", f"评价定义自检失败 · {exc}") from exc
        ranges.update({name: [row["range"]["min"], row["range"]["max"]] for name, row in dynamic.items()})
        directory.mkdir(parents=True, exist_ok=False)
        self._compile(spec, directory, ranges=ranges)
        if pilot and sha256_file(pilot / "code/generated_evaluator.py") != sha256_file(directory / "code/generated_evaluator.py"):
            raise ExecutionError("FAILED_POLICY", "确认与预实验的评价器版本不同")
        self._invoke("supervisor_bridge", ["--check", directory], directory, deadline, "FAILED_POLICY")
        try:
            if ("audit_labeled_fraction" in config and not self.trusted_generated and execution_mode() == "local"):
                raise IsolationError("隐藏训练真值的审计需要 Docker 只读输入隔离，请在容器训练模式下重试")
            container = (None if self.trusted_generated or execution_mode() == "local"
                         else WorkerContainer(deadline))
            manifest = prepare_resources(directory, spec, deadline=deadline, byte_limit=self.max_resource_bytes,
                                         offline=self.offline, pilot=pilot or metric_revision, input_run=self.input_run,
                                         frozen_from=(self.preflight_resources if pilot is None and not metric_revision else None))
            if self.enable_dataset_audit and spec["experiment_kind"] == "PILOT" and pilot is None:
                if manifest.get("dataset_audit"):
                    self._verify_dataset_audit(directory, manifest)
                    if manifest["dataset_audit"].get("feasibility", {}).get("verdict") != "SUITABLE":
                        raise ExecutionError("FAILED_POLICY", "所选 Idea 缺少适用 Pilot 的数据审核结论")
                else:
                    self._audit_dataset(research_id, spec, directory, manifest, deadline)
            profile, references = prepare_cells(directory, spec, manifest)
            reused = metric_revision is not None and self._reuse_metric_observations(
                metric_revision, directory, spec, references,
            )
            if not reused:
                previous = pilot or metric_revision
                environment_options = {"offline": self.offline}
                if previous is not None:
                    previous_environment = previous / "code" / "worker_environment.json"
                    if previous_environment.is_file():
                        environment_options["preferred_interpreter"] = read_json(
                            previous_environment).get("interpreter")
                train(directory, spec, manifest, profile, self.generated_chat, deadline, pilot,
                      self.max_repairs, container, environment_options=environment_options)
            if metric_revision:
                write_json_atomic(directory / "metric_revision_inputs.json", {
                    "source_run_id": metric_revision.name,
                    "disposition": "REUSED_OBSERVATIONS" if reused else "RETRAINED",
                })
            verify_resources(directory, manifest)
            for cell, reference in references.items():
                write_json_atomic(cell / "evaluator/reference.json", reference)
        except (subprocess.TimeoutExpired, TimeoutError) as exc:
            raise ExecutionError("TIMED_OUT", "通用训练或资源准备超时") from exc
        except (WorkerRepairExhausted, IsolationError, EnvironmentUnavailable) as exc:
            raise ExecutionError("FAILED_CONDITIONS", str(exc)) from exc
        except (GeneratedWorkerError, ArithmeticError, OSError, TypeError, ValueError) as exc:
            raise ExecutionError("FAILED_ENGINEERING", str(exc)) from exc
        return self._verify_run(research_id, spec, directory, deadline)

    @staticmethod
    def _check_metric_revision_source(source: Path, spec: dict) -> None:
        """只允许从同一科学和训练协议下未评分的 Pilot 接续。"""
        old = read_json(source / "experiment_spec.json")
        verify_binding(old)
        checkpoint = read_json(source / "metric_preparation.json")
        request = checkpoint.get("request", {})
        name = request.get("metric_id")
        old_hashes, new_hashes = old.get("metric_definition_hashes", {}), spec.get("metric_definition_hashes", {})
        changed = {key for key in old_hashes.keys() | new_hashes.keys() if old_hashes.get(key) != new_hashes.get(key)}
        ignored = {"experiment_id", "generated_plan", "protocol_binding", "metric_definition_hashes", "metric_bindings"}
        if (old["experiment_kind"] != "PILOT" or spec["experiment_kind"] != "PILOT"
                or checkpoint["status"] != "NEEDS_DEFINITION_REVISION" or name not in old_hashes or name not in new_hashes
                or request.get("definition_sha256") != old_hashes[name] or changed != {name}
                or any((cell / "verified.json").exists() for cell in source.glob("cell-*"))
                or any(old.get(key) != spec.get(key) for key in old.keys() | spec.keys() if key not in ignored)
                or {key: value for key, value in old["generated_plan"].items() if key != "metrics"} !=
                   {key: value for key, value in spec["generated_plan"].items() if key != "metrics"}):
            raise ExecutionError("FAILED_POLICY", "指标定义修订的源 Pilot 或实验协议不匹配")

    @staticmethod
    def _reuse_metric_observations(source: Path, directory: Path, spec: dict, references: dict) -> bool:
        """仅复制已验哈希的训练产物，新单元重新绑定观测并评分。"""
        needed = required_observations(spec)
        resource_hash = sha256_file(directory / "resources/manifest.json")
        checkpoint = read_json(source / "metric_preparation.json")
        copies = []
        implementation = read_json(source / "worker_implementation.json")
        environment = source / "code/worker_environment.json"
        copies.extend([(environment, directory / "code/worker_environment.json"),
                       (source / "worker_implementation.json", directory / "worker_implementation.json")])
        for cell in references:
            prior = source / cell.name
            manifest_path = prior / MANIFEST_NAME
            manifest, _ = read_metric_artifact_manifest(manifest_path)
            if sha256_file(manifest_path) != checkpoint["artifact_manifests"][cell.name]:
                raise ExecutionError("FAILED_POLICY", "原始指标产物清单发生改动")
            observation_manifest_path = prior / OBSERVATION_MANIFEST
            observation_manifest = None
            if observation_manifest_path.is_file():
                observation_manifest, _ = read_observation_manifest(observation_manifest_path)
                copies.append((observation_manifest_path, cell / OBSERVATION_MANIFEST))
            if not needed <= {field["semantic"] for field in manifest["fields"].values()}:
                return False
            if any(sha256_file(prior / name) != sha256_file(cell / name)
                   for name in ("split.json", "worker/training_data.json", "worker/experiment_spec.json")):
                return False
            training_path = prior / "worker/training.json"
            if sha256_file(training_path) != checkpoint["training_records"][cell.name]:
                raise ExecutionError("FAILED_POLICY", "原始训练记录发生改动")
            training = read_json(training_path)
            arm = manifest["provenance"]["arm"]
            code_name = f"code/worker_{arm}.py"
            if training["resources_sha256"] != resource_hash:
                return False
            verified = {
                "worker/predictions.json": training["prediction_sha256"],
                "worker/training_data.json": training["training_sha256"],
                "worker/generated_experiment.py": training["worker_code_sha256"],
                f"worker/attempt-{training['attempt']}.log": training["log_sha256"],
            }
            if (sha256_file(environment) != training["environment_sha256"]
                    or sha256_file(directory / "code/generated_runner.py") != training["worker_sha256"]
                    or sha256_file(source / code_name) != training["worker_code_sha256"]
                    or implementation["source_hashes"][arm] != training["worker_code_sha256"]
                    or any(sha256_file(prior / name) != expected for name, expected in verified.items())):
                raise ExecutionError("FAILED_POLICY", "原始训练产物或执行证据发生改动")
            copies.append((source / code_name, directory / code_name))
            copies.extend((prior / name, cell / name) for name in (*verified, "worker/training.json")
                          if name != "worker/training_data.json")
            if observation_manifest is not None:
                copies.extend((prior / item["path"], cell / item["path"])
                              for item in observation_manifest["observations"]
                              if item["producer"] == "worker")
        for original, target in dict.fromkeys(copies):
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(original, target)
        return True

    def _audit_dataset(self, research_id: str, spec: dict, directory: Path, manifest: dict,
                       deadline: float) -> None:
        """下载冻结后审核数据质量，并在 Pilot 训练前取得 Planner 判断。"""
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ExecutionError("TIMED_OUT", "数据审计开始前实验时间已耗尽")
        resource = next((item for item in manifest["files"] if item["path"] == "dataset"), None)
        if resource is None:
            raise ExecutionError("FAILED_POLICY", "正式数据集清单缺少 dataset 文件")
        generator = DatasetAuditGenerator(spec["generated_plan"]["dataset"], spec["task_type"], manifest.get("dataset"))
        resource = {**resource, **({"dataset": manifest["dataset"]} if manifest.get("dataset") else {})}
        task = AnalysisTaskSpec(
            task_id=f"dataset-audit-{directory.name}",
            research_id=research_id,
            hypothesis_id=spec["hypothesis_id"],
            analysis_type="dataset_audit",
            dataset_ref=spec["dataset_ref"],
            parameters={
                "question": "按冻结的数据格式和任务字段统计缺失、类型、标签分布、重复和潜在泄漏。",
                "dataset_contract": dict(generator.arguments),
                "max_actions": 2,
                "timeout_seconds": max(1, min(120, int(remaining))),
                "max_wall_seconds": max(1, min(600, int(remaining))),
            },
        )
        try:
            protocol_record = self.analysis_protocol_review(task.to_dict(), resource["sha256"])
            analysis_service = DataAnalysisService(
                self.create_analysis_gateway,
                generator=generator,
            )
            if deadline <= time.monotonic():
                raise TimeoutError("数据审计协议审核超过实验时限")
            result = analysis_service.run(
                task,
                dataset_path=directory / "resources" / resource["path"],
                experiment_directory=directory,
                protocol_record=protocol_record,
            )
        except TimeoutError:
            raise
        except (da_worker.WorkspaceError, DataAnalysisError, OSError, TypeError, ValueError) as error:
            raise ExecutionError("FAILED_ENGINEERING", f"Supervisor 数据审计未完成 · {error}") from error
        record_path = directory / "analysis" / "dataset_audit" / task.task_id / "analysis_record.json"
        receipt_path = directory / "analysis" / "dataset_audit" / task.task_id / "supervisor" / "artifact_receipt.json"
        manifest["dataset_audit"] = {
            "task_id": task.task_id,
            "run_id": directory.name,
            "directory": f"analysis/dataset_audit/{task.task_id}",
            "record_sha256": sha256_file(record_path),
            "artifact_receipt_sha256": sha256_file(receipt_path),
            "artifact_state": result["receipt"]["artifact_state"],
        }
        self._verify_dataset_audit(directory, manifest)
        stats = read_json(record_path.with_name("answer.md"))
        # 先保留质量证据，Planner 超时或拒绝时仍能在总览中查看。
        manifest_path = directory / "resources" / "manifest.json"
        write_json_atomic(manifest_path, manifest)
        if deadline <= time.monotonic():
            raise TimeoutError("数据质量审核耗尽实验时间")
        try:
            assessment = self.dataset_feasibility_review(spec, stats, resource)
        except PlannerError as exc:
            raise ExecutionError("FAILED_ENGINEERING", f"Planner 数据可行性判断失败 · {exc}") from exc
        if stats["blockers"] and assessment["verdict"] != "UNSUITABLE":
            assessment = {"verdict": "UNSUITABLE", "reason": "；".join(stats["blockers"])}
        manifest["dataset_audit"]["feasibility"] = assessment
        write_json_atomic(manifest_path, manifest)
        if deadline <= time.monotonic():
            raise TimeoutError("Planner 数据可行性判断超时")
        if assessment["verdict"] != "SUITABLE":
            raise ExecutionError("DATA_QUALITY_FAILURE", f"数据集无法支持本次实验 · {assessment['reason']}")

    def _verify_run(self, research_id: str, spec: dict, directory: Path, deadline: float) -> dict:
        """用同一 Supervisor 核验训练组并汇总回执。"""
        cells = sorted(directory.glob("cell-*"))
        dynamic = lifecycle_metrics(spec)
        if dynamic:
            if not cells:
                raise MetricUnavailable("DATA_UNAVAILABLE", "未保存实验单元")
            for cell in cells:
                if not (cell / "verified.json").is_file():
                    self._prepare_evaluator_input(cell)
            write_json_atomic(directory / "metric_preparation.json", {"status": "ARTIFACTS_SAVED"})
            try:
                bindings = prepare_metric_run(spec, cells, getattr(self, "metric_protocol", None),
                                              self.generated_chat, deadline)
            except MetricUnavailable as exc:
                checkpoint = {"status": exc.status, "reason": str(exc)}
                if isinstance(exc, MetricDefinitionRevision):
                    checkpoint.update(request=exc.request, artifact_manifests={
                        cell.name: sha256_file(cell / MANIFEST_NAME) for cell in cells
                    }, training_records={cell.name: sha256_file(cell / "worker/training.json") for cell in cells})
                write_json_atomic(directory / "metric_preparation.json", checkpoint)
                raise
            write_json_atomic(directory / PILOT_BINDINGS_FILE, bindings)
            from .supervisor_bridge import verify_cell
        for cell in cells:
            if dynamic:
                if not (cell / "verified.json").is_file():
                    run_id = f"{directory.name}-{cell.name}"
                    verify_cell(cell, self.root, research_id, spec["experiment_id"], run_id, metric_deadline=deadline)
                continue
            self._prepare_evaluator_input(cell)
            run_id = f"{directory.name}-{cell.name}"
            self._invoke(
                "supervisor_bridge", [cell, self.root, research_id, spec["experiment_id"], run_id],
                cell, deadline, "FAILED_POLICY",
            )
        result = self.collect(directory, spec)
        resource_manifest_path = directory / "resources" / "manifest.json"
        resources = read_json(resource_manifest_path) if resource_manifest_path.is_file() else None
        write_json_atomic(directory / "manifest.json", {
            "research_id": research_id, "experiment_id": spec["experiment_id"],
            "run_id": directory.name, "status": result["verification_status"],
            "experiment_sha256": sha256_file(directory / "experiment_spec.json"),
            "protocol_sha256": sha256_file(directory / "runtime_protocol.yaml"),
            **({"protocol_binding": spec["protocol_binding"]} if "protocol_binding" in spec else {}),
            "worker_implementation_sha256": sha256_file(directory / "worker_implementation.json"),
            "evaluation_ids": result["evaluation_ids"],
            **({"metric_bindings": result["metric_bindings"], "metric_receipts": result["metric_receipts"]}
               if dynamic else {}),
            "supervisor_run_ids": [cell["run_id"] for cell in result["cells"]],
            **({"resources_sha256": sha256_file(resource_manifest_path),
                "dataset_audit": resources.get("dataset_audit")}
               if resources else {}),
        })
        if dynamic:
            write_json_atomic(directory / "metric_preparation.json", {"status": "READY"})
        return result

    def resume_metric_preparation(self, research_id: str, spec: dict, directory: Path) -> dict:
        """只从已冻结的训练产物恢复指标准备和评分。"""
        if read_json(directory / "experiment_spec.json") != spec:
            raise ExecutionError("FAILED_POLICY", "指标准备检查点的实验协议发生变化")
        deadline = time.monotonic() + spec["resource_budget"]["max_wall_seconds"]
        return self._verify_run(research_id, spec, directory, deadline)

    def _validate_evaluator(self, evaluator: dict) -> Path:
        """校验选定 Evaluator 的注册批准状态、路径和源码哈希。"""
        if evaluator.get("status") != "APPROVED":
            raise ExecutionError("FAILED_POLICY", "Supervisor Evaluator 未批准")
        implementation = (self.root / evaluator["implementation"]).resolve()
        if (not implementation.is_relative_to(self.evaluator_root.resolve())
                or not implementation.is_file()
                or sha256_file(implementation) != evaluator.get("implementation_sha256")):
            raise ExecutionError("FAILED_POLICY", "Evaluator 源码校验失败")
        return implementation

    def explore_diagnostic(self, research_id: str, spec: dict, directory: Path,
                           question: dict, summary: dict, remaining: float) -> dict:
        """Run one Planner-approved exploratory task on the gated diagnostic evidence."""
        if self.analysis_service is None or not callable(self.analysis_protocol_review):
            raise ExecutionError("FAILED_CONDITIONS", "补充探索未配置模型或分析协议审核")
        if remaining < 1:
            raise ExecutionError("TIMED_OUT", "补充探索的剩余时限不足")
        source_dir = directory / "analysis/error_analysis"
        source, receipt = read_approved_analysis(source_dir, expected_record_sha256=summary["record_sha256"])
        if source.get("source_sha256") != summary["source_sha256"] or "verified_samples.jsonl" not in receipt["file_hashes"]:
            raise ExecutionError("FAILED_POLICY", "补充探索缺少已批准的样本输入")
        dataset = source_dir / "verified_samples.jsonl"
        if not dataset.stat().st_size:
            raise ExecutionError("FAILED_CONDITIONS", "当前诊断仅包含聚合指标")
        task = AnalysisTaskSpec(
            task_id=f"explore-{directory.name}", research_id=research_id, analysis_type="exploratory",
            dataset_ref=spec["dataset_ref"], hypothesis_id=spec["hypothesis_id"],
            parameters={
                "question": question["question"], "evidence_refs": question["evidence_refs"],
                "experiment_run_id": directory.name, "diagnosis_sha256": summary["record_sha256"],
                "max_actions": 6, "timeout_seconds": min(60, int(remaining)),
                "max_wall_seconds": min(360, int(remaining)),
            },
        )
        folder = directory / "analysis/exploratory" / task.task_id
        dataset_hash = receipt["file_hashes"][dataset.name]
        receipt_path = folder / "supervisor/artifact_receipt.json"
        if folder.exists():
            if not receipt_path.is_file():
                raise ExecutionError("FAILED_CONDITIONS", "先前的补充探索已中断，保留其日志")
            if read_json(receipt_path).get("artifact_state") == "QUARANTINED":
                raise ExecutionError("FAILED_CONDITIONS", "先前的补充探索产物已被隔离")
        else:
            review = self.analysis_protocol_review(task.to_dict(), dataset_hash)
            self.analysis_service.run(task, dataset_path=dataset, experiment_directory=directory,
                                      protocol_record=review)
        try:
            record, _ = read_approved_analysis(folder)
        except ValueError as error:
            raise ExecutionError("FAILED_POLICY", "已批准的补充探索产物未能复核") from error
        recorded_task = read_json(folder / "analysis_task.json")
        if (record["source_sha256"] != dataset_hash or recorded_task["parameters"]["question"] != question["question"]
                or recorded_task["parameters"]["diagnosis_sha256"] != summary["record_sha256"]
                or recorded_task["parameters"]["evidence_refs"] != question["evidence_refs"]):
            raise ExecutionError("FAILED_POLICY", "补充探索产物未绑定当前诊断和 Planner 决定")
        return {"status": "APPROVED", "directory": folder.relative_to(directory).as_posix(),
                "record_sha256": sha256_file(folder / "analysis_record.json")}

    @staticmethod
    def _verify_dataset_audit(directory: Path, resources: dict) -> None:
        """在恢复和确认实验时复核 Pilot 的回执与质量统计。"""
        audit = resources.get("dataset_audit")
        if audit is None:
            return
        relative = Path(audit.get("directory", ""))
        if relative.is_absolute() or ".." in relative.parts or not relative.parts:
            raise ExecutionError("FAILED_POLICY", "Dataset audit path leaves its run directory")
        if audit.get("scope") == "research":
            research_root = directory.parents[2].resolve()
            preflight = Path(audit.get("preflight_root", ""))
            if preflight.is_absolute() or ".." in preflight.parts:
                raise ExecutionError("FAILED_POLICY", "衍生数据审核根目录离开研究目录")
            audit_root = research_root / preflight
            folder = audit_root / relative
            if (audit_root.is_symlink() or not audit_root.resolve().is_relative_to(research_root)
                    or folder.is_symlink() or not folder.resolve().is_relative_to(audit_root.resolve())):
                raise ExecutionError("FAILED_POLICY", "数据审计路径离开研究目录")
        else:
            audit_run_id = audit.get("run_id", directory.name)
            if not isinstance(audit_run_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", audit_run_id):
                raise ExecutionError("FAILED_POLICY", "数据审计的 Pilot 引用无效")
            audit_run = directory.parent / audit_run_id
            folder = audit_run / relative
            if (audit_run.is_symlink() or folder.resolve() != directory.parent.resolve() / audit_run_id / relative):
                raise ExecutionError("FAILED_POLICY", "数据审计路径离开关联实验目录")
        record_path = folder / "analysis_record.json"
        receipt_path = folder / "supervisor" / "artifact_receipt.json"
        if (record_path.is_symlink() or receipt_path.is_symlink()
                or not receipt_path.resolve().is_relative_to(folder.resolve())
                or not record_path.is_file() or sha256_file(record_path) != audit.get("record_sha256")
                or not receipt_path.is_file()
                or sha256_file(receipt_path) != audit.get("artifact_receipt_sha256")):
            raise ExecutionError("FAILED_POLICY", "Dataset audit record or receipt changed")
        try:
            record, receipt = read_approved_analysis(folder, expected_record_sha256=audit["record_sha256"])
        except (ContractError, OSError) as error:
            raise ExecutionError("FAILED_POLICY", f"Dataset audit approval failed verification: {error}") from error
        dataset = next((item for item in resources["files"] if item["path"] == "dataset"), None)
        if (record.get("task_id") != audit.get("task_id") or record.get("analysis_type") != "dataset_audit"
                or record.get("verification_status") != "NOT_REQUIRED" or not dataset
                or record.get("source_sha256") != dataset["sha256"]
                or record.get("status") != "COMPLETED"
                or receipt.get("artifact_state") != "APPROVED"
                or receipt.get("analysis_id") != record.get("task_id")
                or receipt.get("analysis_record_sha256") != sha256_file(record_path)
                or receipt.get("source_sha256") != record.get("source_sha256")
                or receipt.get("file_hashes") != record.get("output_files")
                or "answer.md" not in record.get("output_files", {})):
            raise ExecutionError("FAILED_POLICY", "Dataset audit is not bound to the frozen dataset and approved receipt")
        if audit.get("scope") == "research" and (
            audit.get("artifact_state") != "APPROVED"
            or audit.get("feasibility", {}).get("verdict") != "SUITABLE"
            or audit.get("hypothesis_id") != record.get("hypothesis_id")
        ):
            raise ExecutionError("FAILED_POLICY", "研究级数据审核未批准当前假设")

    def collect(self, directory: Path, spec: dict) -> dict:
        """核对恢复后的记录、源文件哈希、配对数据和 Gate 批准状态。"""
        entry = experiment_entry(spec["executor_id"])
        if entry and not spec.get("metric_directions"):
            metrics = {spec["primary_metric"], *spec["secondary_metrics"]}
            spec = {**spec, "metric_directions": {
                metric: entry["metric_directions"][metric] for metric in metrics
                if metric in entry["metric_directions"]
            }}
        try:
            return self._collect(filesystem_path(directory), spec)
        except (KeyError, TypeError, ValueError) as exc:
            raise ExecutionError("FAILED_POLICY", "核验产物格式不合法") from exc

    def _collect(self, directory: Path, spec: dict) -> dict:
        """读取审计封存并计算配对统计。"""
        if not (directory / "experiment_spec.json").is_file():
            raise ExecutionError("FAILED_ENGINEERING", "实验方案快照尚未落盘")
        verify_binding(spec)
        if spec.get("protocol_binding"):
            runtime = yaml.safe_load((directory / "runtime_protocol.yaml").read_text(encoding="utf-8"))
            if runtime.get("approval") != spec["protocol_binding"]:
                raise ExecutionError("FAILED_POLICY", "运行时协议未绑定 Manager 批准的版本")
        if read_json(directory / "experiment_spec.json") != spec:
            raise ExecutionError("FAILED_POLICY", "实验方案快照与研究树不一致")
        source_hashes = read_json(directory / "code" / "hashes.json")
        for name in source_hashes:
            snapshot = directory / "code" / name
            if not snapshot.is_file() or sha256_file(snapshot) != source_hashes.get(name):
                raise ExecutionError("FAILED_POLICY", f"实验执行代码与快照不同：{name}")
        implementation = read_json(directory / "worker_implementation.json")
        methods = experiment_arms(spec)
        primary = primary_comparison(spec)
        reference_arm = (primary.get("reference_group")
                         if primary.get("reference_group") in methods else next(iter(methods), None))
        ordered_methods = [reference_arm, *(group for group in methods if group != reference_arm)]
        for arm, method in methods.items():
            source = directory / "code" / f"worker_{arm}.py"
            recorded = implementation.get("arms", {}).get(arm, {})
            source_hash = implementation["source_hashes"][arm]
            if (sha256_file(source) != source_hash or recorded.get("implementation_ref", source_hash) != source_hash
                    or recorded.get("method_id", method) != method):
                raise ExecutionError("FAILED_POLICY", "Worker 提案源码已改变")
        generated = spec["executor_id"] == GENERATED
        entry = spec if generated else experiment_entry(spec["executor_id"])
        if entry is None:
            raise ExecutionError("FAILED_POLICY", "实验任务未登记")
        target_key = "targets" if generated or entry["task_type"] == "regression" else "labels"
        runner = "generated_runner.py" if generated else "worker.py"
        resource_manifest_path = directory / "resources" / "manifest.json"
        resources = None
        run_manifest_path = directory / "manifest.json"
        sealed_resources = read_json(run_manifest_path).get("resources_sha256") if run_manifest_path.is_file() else None
        if sealed_resources and (not resource_manifest_path.is_file()
                                 or sha256_file(resource_manifest_path) != sealed_resources):
            raise ExecutionError("FAILED_POLICY", "资源清单与实验核验摘要不一致")
        if resource_manifest_path.is_file():
            resources = read_json(resource_manifest_path)
            verify_resources(directory, resources)
            self._verify_dataset_audit(directory, resources)
            audit = resources.get("dataset_audit") or {}
            feasibility = audit.get("feasibility")
            if feasibility is not None and feasibility.get("verdict") != "SUITABLE":
                raise ExecutionError("FAILED_POLICY", "本次运行的数据可行性判断未批准")
        elif generated:
            raise ExecutionError("FAILED_POLICY", "通用实验缺少已冻结的数据资源清单")
        if generated:
            registration = directory / "evaluator_registration.json"
        optimization_pilot = (spec["experiment_kind"] == "PILOT" and self.input_run is not None
                              and (load_research_mode(self.input_run) or {}).get("mode") == SOLUTION_OPTIMIZATION)
        comparison_splits = []
        cells = []
        dynamic = lifecycle_metrics(spec)
        metric_bindings = read_json(directory / PILOT_BINDINGS_FILE) if dynamic else {}
        if dynamic and (set(metric_bindings) != set(dynamic) or spec["experiment_kind"] == "CONFIRMATION"
                        and any(binding not in spec.get("metric_bindings", {}).get(name, [])
                                for name, rows in metric_bindings.items() for binding in rows)):
            raise ExecutionError("FAILED_POLICY", "动态指标绑定与实验协议不一致")
        metric_receipts = {metric: [] for metric in dynamic}
        reference = None
        pairs = list(experiment_pairs(spec))
        confirmation = spec.get("confirmation_plan")
        split_keys = set()
        f1_by_arm = {arm: [] for arm in methods}
        for index, (condition, seed, interventions) in enumerate(pairs, 1):
            for arm in ordered_methods:
                method = methods[arm]
                cell = directory / f"cell-{index:02d}-{arm}"
                receipt = cell / "receipt.json"
                if not (cell / "verified.json").is_file():
                    if receipt.is_file() and read_json(receipt)["state"] == "QUARANTINED":
                        raise ExecutionError("QUARANTINED", f"{cell.name} 的提交被隔离")
                    raise ExecutionError("FAILED_ENGINEERING", f"{cell.name} 未完成监督核验")
                result = read_json(cell / "verified.json")
                bindings = {**result["inputs"], result["report"]: result["report_sha256"]}
                for relative, digest in bindings.items():
                    path = (cell / relative).resolve()
                    if not path.is_relative_to(cell.resolve()):
                        raise ExecutionError("FAILED_POLICY", "已核验产物路径越界")
                    if relative in SAMPLE_SIDECARS and not path.exists():
                        continue
                    if not path.is_file() or sha256_file(path) != digest:
                        raise ExecutionError("FAILED_POLICY", "已核验产物的哈希不匹配")

                run_id = f"{directory.name}-{cell.name}"
                supervisor_run = cell / "supervisor" / run_id
                manifest = read_json(supervisor_run / "run_manifest.json")
                if (
                    result["run_id"] != run_id
                    or manifest.get("run_id") != run_id
                    or manifest.get("parent_run_id") != directory.name
                    or manifest.get("experiment_id") != spec["experiment_id"]
                    or manifest.get("status") != "COMPLETED"
                    or not manifest.get("audit_integrity")
                    or manifest.get("audit_sha256") != sha256_file(supervisor_run / "audit.jsonl")
                    or manifest.get("protocol_hash") != sha256_file(directory / "runtime_protocol.yaml")
                    or manifest.get("protocol_binding") != spec.get("protocol_binding")
                    or (generated and manifest.get("evaluator_registration", {}).get("registry_sha256")
                        != sha256_file(registration))
                ):
                    raise ExecutionError("FAILED_POLICY", "Supervisor 审计摘要未通过复核")

                report = read_json(cell / result["report"])
                audit = (supervisor_run / "audit.jsonl").read_text(encoding="utf-8").splitlines()
                approval = next((entry for line in audit if (entry := json.loads(line)).get("kind") == "ARTIFACT_GATE"), {})
                receipt_data = read_json(receipt)
                expected_report = supervisor_run / "artifacts/approved" / receipt_data["submission_id"] / "report.json"
                if (receipt_data["state"] != "APPROVED"
                        or (cell / result["report"]).resolve() != expected_report.resolve()
                        or report["run_id"] != run_id or report["metrics"] != result["metrics"]
                        or approval.get("artifact_state") != "APPROVED"
                        or approval.get("file_hashes", {}).get("report.json") != result["report_sha256"]
                        or set(report["metrics"]) != {spec["primary_metric"], *spec["secondary_metrics"]}):
                    raise ExecutionError("FAILED_POLICY", "批准回执与评价报告不一致")
                records = read_json(cell / "evaluation_records.json")["records"]
                by_metric = {row["metric"]: row for row in records if row["status"] == "COMPLETED"}
                for metric, value in report["metrics"].items():
                    record = by_metric[metric]
                    if (record["value"] != value or record["run_id"] != run_id
                            or record["evaluator_ref"] != spec["evaluator_ref"]
                            or record["input_hash"] != report["input_hash"]
                            or record["evaluation_id"] != report["evaluation_ids"][metric]):
                        raise ExecutionError("FAILED_POLICY", "指标与可信评价记录不一致")
                if dynamic:
                    from .metric_artifacts import read_metric_artifact_manifest
                    from .metric_registry import load_executable_metric

                    if not {RUNTIME_FILE, MANIFEST_NAME} <= bindings.keys():
                        raise ExecutionError("FAILED_POLICY", "动态指标缺少 Supervisor 封存的运行和产物绑定")
                    runtime = read_json(cell / RUNTIME_FILE)
                    metric_artifact, _ = read_metric_artifact_manifest(cell / MANIFEST_NAME)
                    if (runtime["manifest_sha256"] != bindings[MANIFEST_NAME]
                            or metric_artifact["provenance"]["dataset_split"] != spec["experiment_kind"]
                            or set(runtime["bindings"]) != set(dynamic)
                            or metric_artifact["provenance"]["arm"] != arm
                            or metric_artifact["provenance"]["seed"] != seed):
                        raise ExecutionError("FAILED_POLICY", "动态指标产物、来源或协议不符")
                    observation_path = cell / OBSERVATION_MANIFEST
                    if observation_path.is_file():
                        if (OBSERVATION_MANIFEST not in bindings
                                or bindings[OBSERVATION_MANIFEST] != sha256_file(observation_path)
                                or runtime.get("observation_manifest_sha256") != bindings[OBSERVATION_MANIFEST]):
                            raise ExecutionError("FAILED_POLICY", "动态指标观测 Manifest 与核验摘要不一致")
                        observation_manifest, _ = read_observation_manifest(observation_path)
                        if (observation_manifest["experiment_id"] != spec["experiment_id"]
                                or observation_manifest["experiment_kind"] != spec["experiment_kind"]
                                or observation_manifest["group_id"] != arm
                                or observation_manifest["seed"] != seed):
                            raise ExecutionError("FAILED_POLICY", "观测产物来源与协议不符")
                    elif runtime.get("observation_manifest_sha256"):
                        raise ExecutionError("FAILED_POLICY", "缺少已核验的观测 Manifest")
                    for name, metric_binding in runtime["bindings"].items():
                        if (metric_binding not in metric_bindings[name]
                                or metric_binding["artifact_schema_id"] != metric_artifact["artifact_schema_id"]
                                or metric_binding["definition"]["sha256"] != spec["metric_definition_hashes"][name]):
                            raise ExecutionError("FAILED_POLICY", "动态指标实际使用的绑定与冻结协议不符")
                        load_executable_metric(metric_binding)
                        metric_receipts[name].append({
                            "binding": metric_binding, "artifact_id": metric_artifact["artifact_id"],
                            "artifact_sha256": metric_artifact["sha256"], "manifest_sha256": bindings[MANIFEST_NAME],
                            "calculation_status": "SUCCESS", "value": report["metrics"][name],
                            "evaluation_id": f"{run_id}/{report['evaluation_ids'][name]}",
                        })
                result["evaluation_ids"] = [f"{run_id}/{ref}" for ref in report["evaluation_ids"].values()]
                training = read_json(cell / "worker" / "training.json")
                prediction_path, split_path, reference_path = (
                    cell / "worker/predictions.json", cell / "split.json", cell / "evaluator/reference.json",
                )
                prediction = read_json(prediction_path) if prediction_path.is_file() else None
                split = read_json(split_path) if split_path.is_file() else None
                evaluator_reference = read_json(reference_path) if reference_path.is_file() else None
                evaluator_input_path = cell / "evaluator_input.json"
                evaluator_input = read_json(evaluator_input_path)
                if sha256_file(evaluator_input_path) != report["input_hash"]:
                    raise ExecutionError("FAILED_POLICY", "监督评价输入与批准记录不一致")
                worker_log_hash = training.get("log_sha256")
                if worker_log_hash and worker_log_hash != sha256_file(
                    cell / "worker" / f"attempt-{int(training['attempt'])}.log"
                ):
                    raise ExecutionError("FAILED_POLICY", "Worker 日志与执行记录不一致")
                if (
                    training["seed"] != seed
                    or training["method"] != method
                    or report["candidate_id"] != method
                    or (prediction is not None and training["prediction_sha256"] != sha256_file(prediction_path))
                    or training["worker_sha256"] != sha256_file(directory / "code" / runner)
                    or (generated and (training["dataset_sha256"] != resources["files"][0]["sha256"]
                                       or training["training_sha256"] != sha256_file(cell / "worker/training_data.json")
                                       or training["resources_sha256"] != sha256_file(directory / "resources/manifest.json")
                                       or training["environment_sha256"] != sha256_file(directory / "code/worker_environment.json")
                                       or evaluator_input["metric_definitions"] != {
                                           key: spec["generated_plan"]["metrics"][key] for key in report["metrics"]
                                       }))
                    or training["worker_code_sha256"] != implementation["source_hashes"][arm]
                    or (prediction is not None and evaluator_input["predictions"] != prediction["predictions"])
                    or (evaluator_reference is not None and any(
                        evaluator_input.get(key) != evaluator_reference.get(key)
                        for key in (target_key, "features", "distance")))
                    or (split is not None and (
                        set(split["train_ids"]) & set(split["evaluation_ids"])
                        or (prediction is not None and prediction["sample_ids"] != split["evaluation_ids"])))
                ):
                    raise ExecutionError("FAILED_POLICY", "训练、预测和 EvaluationRecord 绑定不一致")
                if generated and spec["task_type"] == "classification":
                    required = {spec["generated_plan"]["metrics"][m]["recipe"] for m in report["metrics"]}
                    if dynamic:
                        observations = required_observations(spec)
                        if "predicted_probabilities" in observations:
                            required.add("ece")
                        if "training_feature_selection_sets" in observations:
                            required.add("selection_stability_jaccard")
                    audit_pool = "audit_labeled_fraction" in spec["generated_plan"]
                    if audit_pool or required & (PROBABILITY_METRICS | AUDIT_METRICS | {"selection_stability_jaccard"}):
                        if prediction is None or split is None or evaluator_reference is None:
                            raise ExecutionError("FAILED_POLICY", "分类审计产物缺失，无法复算")
                        data = read_json(cell / "worker/training_data.json")
                        audit_inputs = audit_evaluator_inputs(prediction, data, evaluator_reference, split)
                        if ((required & PROBABILITY_METRICS and "probabilities" not in audit_inputs)
                                or ("selection_stability_jaccard" in required and "selection_sets" not in audit_inputs)
                                or ((audit_pool or required & AUDIT_METRICS) and "pseudo_label_audit" not in audit_inputs)
                                or any(evaluator_input.get(k) != v for k, v in audit_inputs.items())):
                            raise ExecutionError("FAILED_POLICY", "监督评分与概率或伪标签审计输入不一致")
                        if audit_pool:
                            result["pseudo_label_summary"] = audit_inputs["pseudo_label_summary"]
                counts = result.get("sample_counts")
                targets = evaluator_input[target_key]
                if spec.get("pilot_sample_fraction") and (
                    not counts or counts["evaluation_rows"] != len(evaluator_input["predictions"])
                    or (split is not None and (split.get("sample_counts") != counts
                                              or counts["train_rows"] != len(split["train_ids"])))
                ):
                    raise ExecutionError("FAILED_POLICY", "已核验样本数量与执行划分不一致")
                pairing = (training["dataset_sha256"], targets, evaluator_input.get("features"), counts)
                if generated and spec["generated_plan"].get("data_interventions"):
                    if (not split or split.get("condition_index") != condition
                            or [item["condition"] for item in split.get("interventions", [])] != interventions):
                        raise ExecutionError("FAILED_POLICY", "数据干预记录与冻结条件不一致")
                    pairing += (training["training_sha256"],)
                if arm == reference_arm:
                    if optimization_pilot and split is not None:
                        comparison_splits.append({
                            "dataset_sha256": training["dataset_sha256"],
                            "train_ids": split["train_ids"], "evaluation_ids": split["evaluation_ids"],
                            "condition": interventions, "seed": seed, "targets": targets,
                        })
                    reference = pairing, split
                    if confirmation:
                        if split is None:
                            raise ExecutionError("FAILED_POLICY", "确认实验缺少可核验的配对划分")
                        split_keys.add((tuple(split["train_ids"]), tuple(split["evaluation_ids"])))
                elif pairing != reference[0] or (split is not None and reference[1] is not None and split != reference[1]):
                    raise ExecutionError("FAILED_POLICY", "配对实验的样本、数据或切分不一致")
                if confirmation:
                    label = confirmation["positive_label"]
                    predictions = evaluator_input["predictions"]
                    true_positive = sum(a == b == label for a, b in zip(targets, predictions))
                    denominator = targets.count(label) + predictions.count(label)
                    f1_by_arm[arm].append(2 * true_positive / denominator if denominator else 0.0)
                cells.append({"arm": arm, "seed": seed, **result,
                              **({"condition_index": condition, "interventions": interventions} if interventions else {})})

        metrics = {"n_seeds": float(len(spec["seeds"]))}
        comparisons = experiment_comparisons(spec)
        cell_index = {(cell.get("condition_index", 1), cell["seed"], cell["arm"]): cell for cell in cells}
        pair_keys = [(condition, seed) for condition, seed, _ in pairs]
        primary_comparison_id = primary.get("comparison_id")
        for metric in (spec["primary_metric"], *spec["secondary_metrics"]):
            for group in methods:
                metrics[f"{group}_{metric}"] = _mean(
                    cell_index[(condition, seed, group)]["metrics"][metric]
                    for condition, seed in pair_keys
                )
            for comparison in comparisons:
                reference, target = comparison["reference_group"], comparison["target_group"]
                deltas = [
                    cell_index[(condition, seed, target)]["metrics"][metric]
                    - cell_index[(condition, seed, reference)]["metrics"][metric]
                    for condition, seed in pair_keys
                ]
                metrics[f"delta_{comparison['comparison_id']}_{metric}"] = _mean(deltas)
                if comparison["comparison_id"] != primary_comparison_id:
                    continue
                raw_delta = _mean(deltas)
                metrics[f"delta_{metric}"] = raw_delta
                if "metric_directions" in spec:
                    direction = spec["metric_directions"][metric]
                    metrics[f"improvement_{metric}"] = raw_delta if direction == "maximize" else -raw_delta
                metrics[f"delta_{metric}_sd"] = _sample_sd(deltas)
            if primary.get("reference_group") in methods:
                metrics.setdefault(f"baseline_{metric}", metrics[f"{primary['reference_group']}_{metric}"])
            if primary.get("target_group") in methods:
                metrics.setdefault(f"candidate_{metric}", metrics[f"{primary['target_group']}_{metric}"])
            if "control" in methods and "candidate" in methods:
                metrics[f"delta_control_{metric}"] = metrics[f"candidate_{metric}"] - metrics[f"control_{metric}"]
        result = {
            "run_id": directory.name, "verification_status": "VERIFIED", "metrics": metrics,
            "evaluation_ids": [item for cell in cells for item in cell["evaluation_ids"]],
            "cells": cells,
        }
        if optimization_pilot and len(comparison_splits) == len(pairs):
            metric = spec["primary_metric"]
            comparison = {
                "splits": comparison_splits, "baseline": methods.get(reference_arm),
                "baseline_source_sha256": implementation["source_hashes"][reference_arm],
                "task_type": entry.get("task_type", spec.get("generated_plan", {}).get("task_type")),
                "target": spec.get("generated_plan", {}).get("dataset", {}).get("target"),
                "evaluator": spec["evaluator_ref"], "metric": metric,
                "direction": spec.get("metric_directions", {}).get(metric),
                "metric_definition": spec.get("generated_plan", {}).get("metrics", {}).get(metric),
                "metric_bindings": metric_bindings.get(metric) if dynamic else None,
            }
            result["pilot_comparison_sha256"] = hashlib.sha256(
                json.dumps(comparison, sort_keys=True, allow_nan=False).encode("utf-8")).hexdigest()
        if dynamic:
            result.update(metric_bindings=metric_bindings, metric_receipts=metric_receipts)
        if confirmation:
            from ..analysis.error_analysis.statistics import signed_rank_test

            if len(split_keys) != confirmation["paired_splits"]:
                raise ExecutionError("FAILED_POLICY", "不同种子没有生成足够的不同配对划分")
            metric_name = spec["primary_metric"]
            reference_group = primary.get("reference_group", "baseline")
            target_group = primary.get("target_group", "candidate")
            recall = {arm: [cell["metrics"][metric_name] for cell in cells if cell["arm"] == arm]
                      for arm in (reference_group, target_group)}
            differences = [round(b - a, 12)
                           for a, b in zip(recall[reference_group], recall[target_group])]
            test = signed_rank_test(differences, "greater")
            baseline_sd = _sample_sd(f1_by_arm[reference_group])
            candidate_sd = _sample_sd(f1_by_arm[target_group])
            relative = (baseline_sd - candidate_sd) / baseline_sd if baseline_sd else None
            p_value = test["p_value"]
            result["confirmation_analysis"] = {
                "reference_group": reference_group, "target_group": target_group,
                "paired_splits": len(split_keys), "shared_holdout": True, "recall_by_arm": recall,
                "recall_differences": differences, "mean_recall_gain": _mean(differences),
                "one_sided_wilcoxon_p": p_value, "rank_biserial": test["rank_biserial"],
                "baseline_minority_f1_sd": baseline_sd, "candidate_minority_f1_sd": candidate_sd,
                "minority_f1_by_arm": f1_by_arm, "relative_minority_f1_sd_reduction": relative,
                "meets_registered_thresholds": (p_value < confirmation["alpha"]
                    and _mean(differences) >= confirmation["recall_min_gain"]
                    and relative is not None and relative >= confirmation["f1_sd_relative_reduction"]),
            }
        if len(pairs) > len(spec["seeds"]):
            result["condition_metrics"] = []
            for condition in sorted({item[0] for item in pairs}):
                selected = [item for item in cells if item.get("condition_index") == condition]
                by_seed = {(item["seed"], item["arm"]): item["metrics"] for item in selected}
                per_condition = {"condition": selected[0]["interventions"], "metrics": {}}
                for metric in (spec["primary_metric"], *spec["secondary_metrics"]):
                    counts = {group: [item["metrics"][metric] for item in selected if item["arm"] == group]
                              for group in methods}
                    values = {
                        f"{group}_mean": _mean(rows) for group, rows in counts.items()
                    }
                    values.update({f"{group}_sd": _sample_sd(rows) for group, rows in counts.items()})
                    seeds = sorted({item["seed"] for item in selected})
                    for comparison in comparisons:
                        reference, target = comparison["reference_group"], comparison["target_group"]
                        differences = [
                            by_seed[(seed, target)][metric] - by_seed[(seed, reference)][metric]
                            for seed in seeds
                        ]
                        values[f"delta_{comparison['comparison_id']}_mean"] = _mean(differences)
                        values[f"delta_{comparison['comparison_id']}_sd"] = _sample_sd(differences)
                        if comparison["comparison_id"] == primary_comparison_id:
                            values["paired_delta_sd"] = _sample_sd(differences)
                    if "control" in methods and "candidate" in methods:
                        differences = [
                            by_seed[(seed, "candidate")][metric] - by_seed[(seed, "control")][metric]
                            for seed in seeds
                        ]
                        values["delta_control_mean"] = _mean(differences)
                        values["delta_control_sd"] = _sample_sd(differences)
                    per_condition["metrics"][metric] = values
                result["condition_metrics"].append(per_condition)
        return result

    def _compile(self, spec: dict, directory: Path, ranges: dict | None = None) -> None:
        """保存科学方案快照、任务清单和独立的 Supervisor Runtime Protocol。"""
        spec_path = directory / "experiment_spec.json"
        write_json_atomic(spec_path, spec)
        snapshot_dir = directory / "code"
        snapshot_dir.mkdir()
        source_hashes = {}
        generated = spec["executor_id"] == GENERATED
        for name in (*SOURCE_FILES, *GENERATED_FILES) if generated else SOURCE_FILES:
            source = Path(__file__).with_name(name)
            snapshot = snapshot_dir / name
            snapshot.write_bytes(source.read_bytes())
            if sha256_file(snapshot) != sha256_file(source):
                raise ExecutionError("FAILED_POLICY", f"无法冻结实验代码：{name}")
            source_hashes[name] = sha256_file(snapshot)
        write_json_atomic(snapshot_dir / "hashes.json", source_hashes)
        metrics = [spec["primary_metric"], *spec["secondary_metrics"]]
        task_type = spec["task_type"] if generated else experiment_entry(spec["executor_id"])["task_type"]
        if generated:
            evaluator = {
                "evaluator_ref": spec["evaluator_ref"], "status": "APPROVED", "factory": "create_evaluator",
                "implementation_sha256": source_hashes["generated_evaluator.py"],
                "supported_metrics": metrics, "input_contract": "generated_prediction_v1",
                "metric_definitions": {key: spec["generated_plan"]["metrics"][key] for key in metrics},
                "validation": "recipe_and_examples_validated",
            }
            write_json_atomic(directory / "evaluator_registration.json", evaluator)
        else:
            evaluator = self.evaluators[spec["evaluator_ref"]]
        ranges = ranges or {
            "accuracy": [0, 1], "macro_f1": [0, 1], "balanced_accuracy": [0, 1],
            "mae": [0, None], "rmse": [0, None],
        }
        if set(metrics) - set(ranges):
            raise ExecutionError("FAILED_POLICY", "缺少已注册指标的分数范围")
        if not spec.get("metric_directions") or any(m not in spec["metric_directions"] for m in metrics):
            raise ExecutionError("FAILED_POLICY", "实验方案缺少目标指标的优化方向")
        if set(spec["metric_directions"]) != set(metrics):
            raise ExecutionError("FAILED_POLICY", "metric_directions 必须恰好覆盖请求指标")
        write_json_atomic(directory / "task_spec.json", {
            "task_id": spec["experiment_id"], "dataset_ref": spec["dataset_ref"],
            "evaluator_ref": spec["evaluator_ref"], "task_type": task_type,
            "path_base": "task_root", "worker_input": "worker_task.md",
            "evaluator": {"ref": spec["evaluator_ref"], "input": "evaluator_input.json"},
            "experiment_sha256": sha256_file(spec_path),
            **({"protocol_binding": spec["protocol_binding"]} if "protocol_binding" in spec else {}),
            "prediction_contract": evaluator.get("input_contract", f"{task_type}_input_v1"),
        })
        (directory / "worker_task.md").write_text(
            "按冻结的实验方案运行登记的基线和候选方法。\n", encoding="utf-8",
        )
        protocol = {
            "protocol_id": spec["experiment_id"], "version": spec.get("protocol_binding", {}).get("version", 1),
            **({"approval": spec["protocol_binding"]} if "protocol_binding" in spec else {}),
            "task": {"name": spec["experiment_id"],
                     "mode": "generated_python" if generated else "registered_experiment"},
            "metrics": {"allowed": metrics, "required": metrics,
                        "ranges": {m: ranges[m] for m in metrics}},
            "execution": {"max_runs": spec["resource_budget"]["max_evaluator_calls"],
                          "budget_unit": "started_evaluate_model_calls", "require_run_logging": True},
            "artifacts": {"required": ["report.json"]},
            "permissions": {"agent_can_modify_protocol": False, "agent_can_write_approved": False},
            "validation": {"absolute_tolerance": 1e-10},
        }
        (directory / "runtime_protocol.yaml").write_text(yaml.safe_dump(protocol), encoding="utf-8")

    def _prepare_cells(self, spec: dict, directory: Path) -> None:
        """创建公开训练输入和独立保存的受保护评价标签。"""
        from sklearn.model_selection import train_test_split

        import numpy as np

        features, targets = load_dataset(spec["dataset_ref"])
        features = np.asarray(features)
        targets = np.asarray(targets)
        task_type = experiment_entry(spec["executor_id"])["task_type"]
        is_classification = task_type == "classification"
        if is_classification and len(set(targets.tolist())) < 2:
            raise ExecutionError("FAILED_ENGINEERING", "分类数据必须至少包含两个类别")
        if targets.ndim != 1:
            raise ExecutionError("FAILED_ENGINEERING", "仅支持一维分类标签或回归目标")
        if not np.isfinite(features.astype(float)).all():
            raise ExecutionError("FAILED_ENGINEERING", "登记数据包含非有限特征值")
        dataset_digest = hashlib.sha256(features.tobytes() + targets.tobytes()).hexdigest()
        development, confirmation = train_test_split(
            list(range(len(targets))), test_size=0.2,
            stratify=targets if is_classification else None, random_state=2026,
        )
        min_train = 2
        if spec.get("pilot_sample_fraction") and spec["experiment_kind"] == "PILOT":
            implementation = read_json(directory / "worker_implementation.json")
            min_train = max(min_train, *(arm["parameters"]["params"].get("n_neighbors", 0)
                                         for arm in implementation["arms"].values()))
        for index, seed in enumerate(spec["seeds"], 1):
            train, pilot = train_test_split(
                development, test_size=0.25,
                stratify=targets[development] if is_classification else None, random_state=seed,
            )
            evaluated = pilot if spec["experiment_kind"] == "PILOT" else confirmation
            train, evaluated, counts = scale_experiment_split(
                spec, seed, train, evaluated, strata=targets if is_classification else None, min_train=min_train,
            )
            split = {"train_ids": train, "evaluation_ids": evaluated, "seed": seed,
                     "kind": spec["experiment_kind"]}
            if counts:
                split["sample_counts"] = counts
            for arm, method in experiment_arms(spec).items():
                cell = directory / f"cell-{index:02d}-{arm}"
                worker = cell / "worker"
                evaluator = cell / "evaluator"
                worker.mkdir(parents=True)
                evaluator.mkdir()
                if len(train) < min_train or not evaluated:
                    raise ExecutionError("FAILED_ENGINEERING", "清理缺失样本后，实验分割为空或样本不足")
                data = {
                    "training_features": features[train].tolist(),
                    "training_targets": targets[train].tolist(),
                    "evaluation_features": features[evaluated].tolist(),
                    "evaluation_ids": evaluated,
                    "dataset_sha256": dataset_digest,
                    "split_sha256": hashlib.sha256(json.dumps(
                        split, sort_keys=True, separators=(",", ":")
                    ).encode("utf-8")).hexdigest(),
                }
                cell_spec = {"group_id": arm, "method_ref": method, "seed": seed, "task_type": task_type,
                             "experiment_kind": spec["experiment_kind"]}
                source = directory / "code" / f"worker_{arm}.py"
                (worker / "generated_experiment.py").write_bytes(source.read_bytes())
                write_json_atomic(worker / "experiment_spec.json", cell_spec)
                write_json_atomic(worker / "training_data.json", data)
                write_json_atomic(cell / "split.json", split)
                write_json_atomic(cell / "evaluator" / "reference.json", {
                    "labels" if is_classification else "targets": targets[evaluated].tolist(),
                })
                write_json_atomic(cell / "env.lock", {"python": sys.version, "dataset_ref": spec["dataset_ref"]})

    @staticmethod
    def _prepare_evaluator_input(cell: Path) -> None:
        """在 Worker 进程退出后，由受信任 Executor 绑定预测和真实标签。"""
        prediction = read_json(cell / "worker" / "predictions.json")
        split = read_json(cell / "split.json")
        reference = read_json(cell / "evaluator" / "reference.json")
        key = "labels" if "labels" in reference else "targets"
        count = len(split["evaluation_ids"])
        if (prediction["sample_ids"] != split["evaluation_ids"] or len(prediction["predictions"]) != count
                or (reference[key] is not None and len(reference[key]) != count)):
            raise ExecutionError("FAILED_ENGINEERING", "Worker 预测的样本 ID 或条数不匹配")
        payload = {
            "candidate_id": read_json(cell / "worker" / "experiment_spec.json")["method_ref"],
            key: reference[key], "predictions": prediction["predictions"],
        }
        spec = read_json(cell.parent / "experiment_spec.json")
        if spec["executor_id"] == GENERATED:
            metrics = [spec["primary_metric"], *spec["secondary_metrics"]]
            payload["metric_definitions"] = {metric: spec["generated_plan"]["metrics"][metric] for metric in metrics}
            payload.update({key: reference[key] for key in ("features", "distance") if key in reference})
            if spec["task_type"] == "classification":
                training = read_json(cell / "worker/training_data.json")
                if training.get("output_fields"):
                    payload.update(audit_evaluator_inputs(prediction, training, reference, split))
        if spec["executor_id"] == GENERATED:
            payload["sample_ids"] = prediction["sample_ids"]
        write_json_atomic(cell / "evaluator_input.json", payload)
        if spec["executor_id"] == GENERATED:
            write_cell_metric_manifest(cell, spec, split, payload)

    def _invoke(self, module: str, args: list, directory: Path, deadline: float, failure: str) -> None:
        """在限时、隔离包导入路径的子进程中运行固定入口。"""
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise ExecutionError("TIMED_OUT", "实验时间预算耗尽")
        env = {key: value for key, value in os.environ.items()
               if not key.upper().startswith("SCIENTIST_LLM_")}
        sources = [Path(__file__).resolve().parents[2]]
        env["PYTHONPATH"] = os.pathsep.join(map(str, sources))
        env.update(OMP_NUM_THREADS="1", OPENBLAS_NUM_THREADS="1", MKL_NUM_THREADS="1")
        env["PYTHONUTF8"] = "1"
        try:
            with (directory / f"{module}.log").open("wb") as log:
                process = subprocess.run(
                    [sys.executable, "-m", f"scientist_core.research.{module}", *map(str, args)],
                    env=env, cwd=directory, stdout=log, stderr=subprocess.STDOUT, timeout=seconds,
                )
        except subprocess.TimeoutExpired as exc:
            raise ExecutionError("TIMED_OUT", f"{module} 超过实验时限") from exc
        if process.returncode:
            raise ExecutionError(failure, f"{module} 返回 {process.returncode}，详见 {module}.log")


def _mean(values) -> float:
    """计算一组有限重复结果的均值。"""
    data = [float(value) for value in values]
    if not data:
        raise ExecutionError("FAILED_POLICY", "缺少已核验的配对结果")
    return sum(data) / len(data)


def _sample_sd(values) -> float:
    """返回配对差值的样本标准差。"""
    data = [float(value) for value in values]
    if len(data) < 2:
        return 0.0
    mean = _mean(data)
    return (sum((value - mean) ** 2 for value in data) / (len(data) - 1)) ** 0.5
