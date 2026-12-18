"""通用实验观测产物：把新指标的数据采集要求变成 Worker 任务并登记原始文件。"""
from __future__ import annotations

import csv
import json
from pathlib import Path

from ..contracts.loader import ContractError, read_json, sha256_file, validate_artifact, write_json_atomic

OBSERVATION_MANIFEST = "observation_manifest.json"
OBSERVATION_DIR = "observations"
OBSERVATION_FORMATS = ("json", "csv", "npy", "parquet")
OBSERVATION_TYPES = ("array", "object", "number", "integer", "string", "boolean")
VALUE_TYPES = {list: "array", dict: "object", str: "string", float: "number", int: "integer", bool: "boolean"}
# 控制器在评价输入中已经核验并冻结的观测语义。它们只是已知生产者，不是 Worker 能力的上限。
OBSERVATION_FIELDS = {
    "sample_ids": "sample_ids",
    "predictions": "predicted_values",
    "targets": "reference_values",
    "probabilities": "predicted_probabilities",
    "features": "evaluation_features",
    "selection_sets": "training_feature_selection_sets",
    "pseudo_label_audit": "training_pseudo_label_audit",
}
CONTROLLER_FIELDS = {semantic: field for field, semantic in OBSERVATION_FIELDS.items()}


class ObservationArtifactError(ValueError):
    """观测采集要求没有得到符合路径、类型和摘要约束的产物。"""


def _shape(value: object) -> list:
    """描述 JSON 值的顶层形状。"""
    if not isinstance(value, list):
        return []
    if value and all(isinstance(item, list) for item in value):
        sizes = {len(item) for item in value}
        return [len(value), sizes.pop() if len(sizes) == 1 else None]
    return [len(value)]


def _contract_rows(definition: dict) -> dict[str, list[tuple[str, dict]]]:
    """按 observed_as 汇总输入契约，多个输入名可引用同一个观测量。"""
    rows: dict[str, list[tuple[str, dict]]] = {}
    for name, row in definition["input_contract"].items():
        rows.setdefault(row["observed_as"], []).append((name, row))
    return rows


def definition_observation_tasks(definition: dict) -> list[dict]:
    """把单个指标定义的数据采集要求展开为 Worker/Controller 可执行任务。"""
    by_semantic = _contract_rows(definition)
    tasks = []
    for requirement in definition["data_acquisition_requirements"]:
        semantic = requirement.get("observed_as", requirement["observation"])
        rows = by_semantic.get(semantic)
        if not rows:
            raise ContractError(f"采集要求 {requirement['observation']} 没有对应的输入契约")
        types = {row["type"] for _, row in rows}
        if len(types) != 1:
            raise ContractError(f"观测 {requirement['observation']} 的输入类型不一致")
        tasks.append({
            "observation": requirement["observation"],
            "observed_as": semantic,
            "type": rows[0][1]["type"],
            "semantics": rows[0][1]["semantics"],
            "input_names": [name for name, _ in rows],
            "requirement": requirement["requirement"],
            "provenance": requirement["provenance"],
            "stage": requirement.get("stage", "evaluation" if semantic in CONTROLLER_FIELDS else "training"),
            "format": requirement.get("format"),
        })
    return tasks


def controller_available(semantic: str, spec: dict) -> bool:
    """判断控制器当前是否能生产这一内置观测；不可用时交给通用 Worker 尝试。"""
    if semantic not in CONTROLLER_FIELDS:
        return False
    config = spec.get("generated_plan") or {}
    kind = config.get("task_type", spec.get("task_type"))
    target = "target" in (config.get("dataset") or {})
    if semantic in {"predicted_values", "sample_ids", "evaluation_features"}:
        return True
    if semantic == "reference_values":
        return target
    if semantic == "predicted_probabilities":
        return kind == "classification"
    if semantic == "training_feature_selection_sets":
        return kind == "classification"
    if semantic == "training_pseudo_label_audit":
        return kind == "classification" and bool(config.get("audit_labeled_fraction"))
    return False


def all_observation_tasks(spec: dict) -> dict[str, dict]:
    """汇总本次实验所有生命周期指标需要的观测，并核对同名观测的类型一致性。"""
    from .metric_workflow import approved_definitions

    tasks: dict[str, dict] = {}
    for metric, definition in approved_definitions(spec).items():
        for task in definition_observation_tasks(definition):
            key = task["observation"]
            if key in tasks:
                existing = tasks[key]
                if (existing["observed_as"] != task["observed_as"] or existing["type"] != task["type"]
                        or (existing.get("format") and task.get("format")
                            and existing["format"] != task["format"])):
                    raise ContractError(f"观测 {key} 被多个指标以不一致的类型或格式要求")
                existing["metric_ids"] = [*existing.get("metric_ids", []), metric]
                for name in task["input_names"]:
                    if name not in existing["input_names"]:
                        existing["input_names"].append(name)
            else:
                tasks[key] = {**task, "metric_ids": [metric]}
    return tasks


def required_observation_semantics(spec: dict) -> set[str]:
    """返回本次实验全部指标输入契约声明的观测语义。"""
    return {task["observed_as"] for task in all_observation_tasks(spec).values()}


def worker_observation_tasks(spec: dict) -> dict[str, dict]:
    """返回需要 Worker 产出的观测任务；控制器已能生产的观测不重复要求。"""
    return {name: task for name, task in all_observation_tasks(spec).items()
            if not controller_available(task["observed_as"], spec)}


def _format_from_path(path: Path) -> str:
    """按扩展名识别支持的观测格式。"""
    suffix = path.suffix.lower().lstrip(".")
    if suffix not in OBSERVATION_FORMATS:
        raise ObservationArtifactError(f"不支持的观测文件格式：{path.name}")
    return suffix


def _inspect_json(path: Path, expected_type: str) -> dict:
    """读取 JSON 观测的顶层类型和形状。"""
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise ObservationArtifactError(f"观测文件不是有效 JSON：{path.name}") from exc
    actual = VALUE_TYPES.get(type(value))
    if actual != expected_type and not (actual == "integer" and expected_type == "number"):
        raise ObservationArtifactError(f"观测 {path.name} 类型为 {actual}，契约要求 {expected_type}")
    return {"type": expected_type, "shape": _shape(value)}


def _inspect_csv(path: Path, expected_type: str) -> dict:
    """核对 CSV 行形状并返回列和行数。"""
    if expected_type != "array":
        raise ObservationArtifactError(f"CSV 观测 {path.name} 只能满足 array 契约")
    try:
        with path.open(encoding="utf-8", newline="") as handle:
            reader = csv.reader(handle)
            header = next(reader, None)
            if not header or len(set(header)) != len(header):
                raise ObservationArtifactError(f"CSV 观测 {path.name} 缺少有效表头")
            rows = sum(1 for row in reader if len(row) == len(header))
    except (OSError, UnicodeError, csv.Error) as exc:
        raise ObservationArtifactError(f"CSV 观测读取失败：{path.name}") from exc
    return {"type": "array", "columns": header, "shape": [rows]}


def _inspect_parquet(path: Path, expected_type: str) -> dict:
    """核对 Parquet 文件的列结构和行数。"""
    if expected_type != "array":
        raise ObservationArtifactError(f"Parquet 观测 {path.name} 只能满足 array 契约")
    try:
        import pyarrow.parquet as pq
        table = pq.ParquetFile(path)
        columns = table.schema_arrow.names
        rows = table.metadata.num_rows
    except Exception as exc:  # pyarrow 的异常类型随版本变化，统一转为观测产物错误
        raise ObservationArtifactError(f"Parquet 观测读取失败：{path.name}") from exc
    return {"type": "array", "columns": columns, "shape": [rows]}


def _inspect_npy(path: Path, expected_type: str) -> dict:
    """只读取 NumPy 头部核对形状和 dtype，不加载完整张量。"""
    try:
        import numpy as np
        value = np.load(path, allow_pickle=False, mmap_mode="r")
    except Exception as exc:
        raise ObservationArtifactError(f"NumPy 观测读取失败：{path.name}") from exc
    if value.ndim:
        actual = "array"
    elif value.dtype.kind in "iu":
        actual = "integer"
    elif value.dtype.kind == "f":
        actual = "number"
    elif value.dtype.kind == "b":
        actual = "boolean"
    else:
        actual = None
    if actual != expected_type and not (actual == "integer" and expected_type == "number"):
        raise ObservationArtifactError(f"观测 {path.name} 类型为 {actual}，契约要求 {expected_type}")
    return {"type": expected_type, "shape": [int(size) for size in value.shape],
            "dtype": str(value.dtype)}


def inspect_observation_file(path: Path, expected_type: str) -> tuple[str, dict]:
    """按扩展名轻量检查产物格式、类型和形状；不在这里读取完整表或大数组。"""
    fmt = _format_from_path(path)
    inspector = {"json": _inspect_json, "csv": _inspect_csv,
                 "npy": _inspect_npy, "parquet": _inspect_parquet}[fmt]
    return fmt, inspector(path, expected_type)


def _find_observation_file(directory: Path, observation: str, format_hint: str | None) -> tuple[Path, str]:
    """定位一个观测产物；一个观测只允许一个声明格式的文件。"""
    formats = [format_hint] if format_hint else list(OBSERVATION_FORMATS)
    found = [(directory / f"{observation}.{fmt}", fmt) for fmt in formats
             if (directory / f"{observation}.{fmt}").is_file()]
    if not found:
        raise ObservationArtifactError(f"缺少观测产物 {observation}（期望格式：{', '.join(formats)}）")
    if len(found) > 1:
        raise ObservationArtifactError(f"观测 {observation} 同时生成了多个格式：{', '.join(fmt for _, fmt in found)}")
    return found[0]


def worker_observation_entries(cell: Path, spec: dict) -> list[dict]:
    """扫描并验证 Worker 实际写出的观测文件，返回可写入 Manifest 的条目。"""
    tasks = worker_observation_tasks(spec)
    if not tasks:
        return []
    split = read_json(cell / "split.json")
    cell_spec = read_json(cell / "worker" / "experiment_spec.json")
    directory = cell / OBSERVATION_DIR
    entries = []
    for observation, task in sorted(tasks.items()):
        path, fmt = _find_observation_file(directory, observation, task.get("format"))
        if fmt != task.get("format") and task.get("format"):
            raise ObservationArtifactError(f"观测 {observation} 的实际格式与要求不一致")
        fmt, schema = inspect_observation_file(path, task["type"])
        entries.append({
            "observation_id": observation,
            "name": observation,
            "observed_as": task["observed_as"],
            "group_id": cell_spec.get("group_id") or cell.name.rsplit("-", 1)[-1],
            "seed": split["seed"],
            "stage": task["stage"],
            "format": fmt,
            "path": path.relative_to(cell).as_posix(),
            "sha256": sha256_file(path),
            "schema": schema,
            "producer": "worker",
            "metric_ids": list(task.get("metric_ids", [])),
            "requirement": task["requirement"],
        })
    return entries


def controller_observation_entries(cell: Path, spec: dict, split: dict, payload: dict) -> list[dict]:
    """登记控制器在 evaluator_input.json 中已经提供的观测。"""
    tasks = all_observation_tasks(spec)
    if not tasks:
        return []
    cell_spec = read_json(cell / "worker" / "experiment_spec.json")
    group = cell_spec.get("group_id") or cell.name.rsplit("-", 1)[-1]
    artifact_path = cell / "evaluator_input.json"
    artifact_hash = sha256_file(artifact_path) if artifact_path.is_file() else None
    entries = []
    for observation, task in sorted(tasks.items()):
        if not controller_available(task["observed_as"], spec):
            continue
        field = CONTROLLER_FIELDS[task["observed_as"]]
        if field not in payload or artifact_hash is None:
            # 评价输入尚未写全时保留 Worker 的缺失诊断；真正缺失由 readiness 再报告。
            continue
        value = payload[field]
        actual = VALUE_TYPES.get(type(value))
        if actual != task["type"]:
            raise ObservationArtifactError(
                f"控制器观测 {observation} 类型为 {actual}，契约要求 {task['type']}")
        entries.append({
            "observation_id": observation,
            "name": observation,
            "observed_as": task["observed_as"],
            "group_id": group,
            "seed": split["seed"],
            "stage": task["stage"],
            "format": "json",
            "path": "evaluator_input.json",
            "sha256": artifact_hash,
            "schema": {"type": task["type"], "field": field, "shape": _shape(value)},
            "producer": "controller",
            "metric_ids": list(task.get("metric_ids", [])),
            "requirement": task["requirement"],
        })
    return entries


def write_observation_manifest(cell: Path, spec: dict, payload: dict | None = None, *,
                               worker_only: bool = False) -> dict | None:
    """写入通用观测 Manifest；训练阶段只检查 Worker 产物，最终阶段合并控制器观测。"""
    tasks = all_observation_tasks(spec)
    if not tasks:
        return None
    split = read_json(cell / "split.json")
    cell_spec = read_json(cell / "worker" / "experiment_spec.json")
    entries = worker_observation_entries(cell, spec)
    if not worker_only:
        if payload is None:
            raise ContractError("最终观测 Manifest 需要已冻结的 evaluator_input 内容")
        entries.extend(controller_observation_entries(cell, spec, split, payload))
    expected = set(worker_observation_tasks(spec)) if worker_only else set(tasks)
    produced = {item["observation_id"] for item in entries if item["producer"] == "worker"}
    if worker_only and produced != expected:
        missing = sorted(expected - produced)
        raise ObservationArtifactError("Worker 未产出指标要求的观测 · " + ", ".join(missing))
    manifest = {
        "schema_version": "1.0", "experiment_id": spec["experiment_id"],
        "group_id": cell_spec.get("group_id") or cell.name.rsplit("-", 1)[-1],
        "seed": split["seed"], "experiment_kind": split["kind"],
        "method": cell_spec["method_ref"], "observations": entries,
    }
    validate_artifact("observation_manifest", manifest)
    write_json_atomic(cell / OBSERVATION_MANIFEST, manifest)
    return manifest


def validate_worker_observations(cell: Path, spec: dict) -> None:
    """训练结束后确认指标要求的 Worker 原始产物齐全，缺失时交给修复循环。"""
    if not worker_observation_tasks(spec):
        return
    try:
        write_observation_manifest(cell, spec, worker_only=True)
    except ObservationArtifactError:
        raise


def read_observation_manifest(path: Path) -> tuple[dict, Path]:
    """校验观测 Manifest、文件路径边界、摘要和基本来源字段。"""
    manifest = read_json(path)
    validate_artifact("observation_manifest", manifest, source=str(path))
    root = path.parent.resolve()
    for entry in manifest["observations"]:
        relative = Path(entry["path"])
        artifact = (root / relative).resolve()
        if relative.is_absolute() or not artifact.is_relative_to(root) or not artifact.is_file():
            raise ContractError("观测产物路径越界或不存在")
        if sha256_file(artifact) != entry["sha256"]:
            raise ContractError("观测产物摘要不匹配")
        if entry["group_id"] != manifest["group_id"] or entry["seed"] != manifest["seed"]:
            raise ContractError("观测产物与实验单元分组或种子不一致")
    return manifest, root


def load_observation_file(entry: dict, root: Path) -> object:
    """读取已登记的观测文件，返回适配器与 Builder 可用的 Python 值。"""
    relative = Path(entry["path"])
    artifact = (root / relative).resolve()
    if relative.is_absolute() or not artifact.is_relative_to(root) or not artifact.is_file():
        raise ContractError("观测产物路径越界或不存在")
    if sha256_file(artifact) != entry["sha256"]:
        raise ContractError("观测产物摘要不匹配")
    fmt = entry["format"]
    if fmt == "json":
        try:
            return json.loads(artifact.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError) as exc:
            raise ContractError("观测 JSON 文件无法读取") from exc
    if fmt == "npy":
        try:
            import numpy as np
            return np.load(artifact, allow_pickle=False).tolist()
        except Exception as exc:
            raise ContractError("观测 NumPy 文件无法读取") from exc
    if fmt == "csv":
        try:
            with artifact.open(encoding="utf-8", newline="") as handle:
                return list(csv.DictReader(handle))
        except (OSError, UnicodeError, csv.Error) as exc:
            raise ContractError("观测 CSV 文件无法读取") from exc
    if fmt == "parquet":
        try:
            import pyarrow.parquet as pq
            return pq.read_table(artifact).to_pylist()
        except Exception as exc:
            raise ContractError("观测 Parquet 文件无法读取") from exc
    raise ContractError(f"不支持的观测文件格式：{fmt}")


def merged_observation_fields(manifest: dict) -> dict:
    """把 Worker 观测转为指标 Manifest 可引用的文件型字段。"""
    fields = {}
    for entry in manifest["observations"]:
        if entry["producer"] != "worker":
            continue
        fields[f"observation_{entry['observation_id']}"] = {
            "semantic": entry["observed_as"],
            "type": entry["schema"]["type"],
            "shape": entry["schema"].get("shape", []),
            "source": {"path": entry["path"], "format": entry["format"], "sha256": entry["sha256"]},
        }
    return fields
