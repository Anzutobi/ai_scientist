
"""在 Pilot 原始产物和 Supervisor 评分之间准备新指标。"""
from __future__ import annotations

from pathlib import Path
import subprocess
import time

from ..contracts.loader import ContractError, read_json, sha256_file, write_json_atomic
from .metric_adapter import adapt_metric_input, build_metric_adapter, readiness
from .metric_artifacts import MANIFEST_NAME, OBSERVATION_FIELDS, read_metric_artifact_manifest
from .metric_implementation import (MetricDefinitionRevisionRequired, build_metric_implementation,
                                    metric_container, run_metric_implementation,
                                    validate_metric_implementation)
from .metric_registry import (
    _digest, executable_metric_bindings, get_metric_definition, load_executable_metric, publish_executable_metric,
    resolve_executable_metric,
)
from .worker_container import IsolationError

RUNTIME_FILE = "metric_runtime.json"
PILOT_BINDINGS_FILE = "metric_bindings.json"


class MetricUnavailable(ContractError):
    """指标阶段无法继续，保留实验产物供复核及恢复。"""

    def __init__(self, status: str, detail: object):
        """记录明确的测量阻断类型。"""
        self.status = status
        super().__init__(f"{status} · {detail}")


class MetricDefinitionRevision(MetricUnavailable):
    """将 Builder 的定义问题连同当前版本交给 Manager。"""

    def __init__(self, definition: dict, reason: str):
        self.request = {"metric_id": definition["metric_id"], "version": definition["version"],
                        "definition_sha256": _digest(definition), "reason": reason}
        super().__init__("NEEDS_DEFINITION_REVISION", reason)


def lifecycle_metrics(spec: dict) -> dict:
    """选出本次协议请求的版本化指标。"""
    config = spec.get("generated_plan", {})
    definitions = config.get("metrics", {})
    return {name: definitions[name] for name in (spec.get("primary_metric"), *spec.get("secondary_metrics", []))
            if name in definitions and definitions[name]["recipe"] == "lifecycle"}


def approved_definitions(spec: dict) -> dict:
    """在计算启动前将科学引用解析为经过审核的精确版本。"""
    snapshots = {}
    for name, ref in lifecycle_metrics(spec).items():
        approved = get_metric_definition(name, ref["definition_version"])
        if not approved:
            raise MetricUnavailable("DEFINITION_UNAVAILABLE", name)
        definition = approved["snapshot"]
        if (definition["direction"] != ref["direction"] or definition["construct"] != ref["construct"]
                or spec["task_type"] not in definition["task_types"]):
            raise MetricUnavailable("DEFINITION_REVIEW_FAILED", name)
        snapshots[name] = definition
    if spec.get("metric_definition_hashes") is not None:
        if spec["metric_definition_hashes"] != {name: _digest(row) for name, row in snapshots.items()}:
            raise MetricUnavailable("DEFINITION_REVIEW_FAILED", "定义内容与已冻结协议不一致")
    return snapshots


def required_observations(spec: dict) -> set[str]:
    """根据定义冻结 Worker 或控制器必须保留的字段，提前暴露当前无法生产的观测。"""
    config = spec["generated_plan"]
    observations = {item["observed_as"] for definition in approved_definitions(spec).values()
                    for item in definition["input_contract"].values()}
    available = set(OBSERVATION_FIELDS.values())
    if config["task_type"] != "classification":
        available -= {"predicted_probabilities", "training_feature_selection_sets", "training_pseudo_label_audit"}
    if "target" not in config["dataset"]:
        available.discard("reference_values")
    if not config.get("audit_labeled_fraction"):
        available.discard("training_pseudo_label_audit")
    if missing := observations - available:
        raise MetricUnavailable("DATA_UNAVAILABLE", f"当前执行器不能采集 {sorted(missing)}")
    return observations


def require_confirmation_metrics(spec: dict, pilot_bindings: dict) -> None:
    """在 Confirmation 申请及执行前核对完整绑定和 Pilot 产物结构。"""
    definitions = approved_definitions(spec)
    frozen = spec.get("metric_bindings") or {}
    if not definitions and not frozen:
        return
    if not definitions or set(definitions) != set(frozen) or frozen != pilot_bindings:
        raise MetricUnavailable("IMPLEMENTATION_PENDING", "确认协议须冻结 Pilot 已测指标及兼容适配器")
    for name, definition in definitions.items():
        if not frozen[name]:
            raise MetricUnavailable("IMPLEMENTATION_PENDING", name)
        for binding in frozen[name]:
            if load_executable_metric(binding)["definition"] != definition:
                raise MetricUnavailable("DEFINITION_REVIEW_FAILED", name)
        if any(item["observed_as"] == "training_feature_selection_sets" for item in definition["input_contract"].values()):
            raise MetricUnavailable("DATA_UNAVAILABLE", "特征选择集合的采样来源缺少独立复核")
    try:
        metric_container(time.monotonic() + min(15, spec["resource_budget"]["max_wall_seconds"]))
    except (IsolationError, OSError, TimeoutError, subprocess.TimeoutExpired) as exc:
        raise MetricUnavailable("IMPLEMENTATION_FAILED", exc) from exc


def _build_binding(spec: dict, definition: dict, manifest: dict, manifest_path: Path, protocol, chat, deadline: float) -> dict:
    """对真实结构建立适配器，复用计算核心，再完成两步实现审查。"""
    state = readiness(definition, [manifest])
    if state["status"] == "BLOCKED_MISSING_DATA":
        raise MetricUnavailable("DATA_UNAVAILABLE", state["missing_inputs"])
    if protocol is None or chat is None:
        raise MetricUnavailable("IMPLEMENTATION_FAILED", "缺少受控的 Builder 或独立审核调用")
    previous = executable_metric_bindings(definition["metric_id"], definition["version"])
    assets = [load_executable_metric(binding) for binding in previous]
    try:
        adapter = build_metric_adapter(definition, manifest, [row["adapter"] for row in assets])
    except ContractError as exc:
        raise MetricUnavailable("ADAPTER_UNAVAILABLE", exc) from exc
    try:
        implementation = (assets[0]["implementation"] if assets else
                          build_metric_implementation(definition, manifest, adapter, chat))
    except MetricDefinitionRevisionRequired as exc:
        raise MetricDefinitionRevision(definition, exc.reason) from exc
    except ContractError as exc:
        raise MetricUnavailable("IMPLEMENTATION_FAILED", exc) from exc
    try:
        validation = validate_metric_implementation(definition, implementation, adapter, manifest, protocol.chat)
        if validation["verdict"] == "NEEDS_REVISION" and not assets:
            implementation = build_metric_implementation(
                definition, manifest, adapter, chat, revision={"previous_code": implementation["code"],
                                                               "validator_report": validation},
            )
            validation = validate_metric_implementation(definition, implementation, adapter, manifest, protocol.chat)
    except MetricDefinitionRevisionRequired as exc:
        raise MetricDefinitionRevision(definition, exc.reason) from exc
    except ContractError as exc:
        raise MetricUnavailable("VALIDATION_FAILED", exc) from exc
    if validation["verdict"] != "APPROVED":
        raise MetricUnavailable("VALIDATION_FAILED", validation["reason"])
    review = protocol.review_metric_implementation(spec["hypothesis_id"], definition, implementation, adapter,
                                                   manifest, validation)
    if review["verdict"] != "APPROVED":
        raise MetricUnavailable("REVIEW_REJECTED", review["reason"])
    try:
        inputs = adapt_metric_input(adapter, definition, manifest_path)
        run_metric_implementation(definition, implementation, inputs, deadline)
    except (ContractError, IsolationError, OSError, TimeoutError, subprocess.TimeoutExpired) as exc:
        raise MetricUnavailable("IMPLEMENTATION_FAILED", exc) from exc
    return publish_executable_metric(review)


def prepare_metric_run(spec: dict, cells: list[Path], protocol, builder_chat, deadline: float) -> dict:
    """为各单元按同一冻结定义解析实际产物，只有 Pilot 可以构建。"""
    definitions = approved_definitions(spec)
    frozen = spec.get("metric_bindings") or {}
    result: dict[str, dict[str, dict]] = {name: {} for name in definitions}
    for cell in cells:
        path = cell / MANIFEST_NAME
        manifest, _ = read_metric_artifact_manifest(path)
        schema_id = manifest["artifact_schema_id"]
        entries = {}
        for name, definition in definitions.items():
            if spec["experiment_kind"] == "CONFIRMATION":
                binding = next((row for row in frozen.get(name, []) if row["artifact_schema_id"] == schema_id), None)
                if not binding:
                    raise MetricUnavailable("ADAPTER_UNAVAILABLE", f"{name} 与正式产物结构不兼容")
            else:
                binding = result[name].get(schema_id) or resolve_executable_metric(name, definition["version"], manifest)
                if not binding:
                    binding = _build_binding(spec, definition, manifest, path, protocol, builder_chat, deadline)
            loaded = load_executable_metric(binding)
            try:
                adapt_metric_input(loaded["adapter"], definition, path)
            except ContractError as exc:
                raise MetricUnavailable("DATA_UNAVAILABLE", exc) from exc
            entries[name] = binding
            result[name][schema_id] = binding
        write_json_atomic(cell / RUNTIME_FILE, {"bindings": entries, "manifest_sha256": sha256_file(path)})
    return {name: [by_schema[key] for key in sorted(by_schema)] for name, by_schema in result.items()}


def score_lifecycle_metric(cell: Path, metric: str, deadline: float) -> float:
    """由 Supervisor 可信评分入口读取冻结实现，在隔离环境计算。"""
    runtime = read_json(cell / RUNTIME_FILE)
    path = cell / MANIFEST_NAME
    if runtime["manifest_sha256"] != sha256_file(path):
        raise ContractError("指标 Manifest 与运行绑定不一致")
    loaded = load_executable_metric(runtime["bindings"][metric])
    inputs = adapt_metric_input(loaded["adapter"], loaded["definition"], path)
    try:
        return run_metric_implementation(loaded["definition"], loaded["implementation"], inputs, deadline)
    except (ContractError, IsolationError, OSError, TimeoutError, subprocess.TimeoutExpired) as exc:
        raise MetricUnavailable("IMPLEMENTATION_FAILED", exc) from exc
