
"""在单个实验单元描述原始观测，供新指标适配与监督核验。"""
from __future__ import annotations

from pathlib import Path

from ..contracts.loader import ContractError, read_json, sha256_file, validate_artifact, write_json_atomic
from .metric_registry import _digest
from .observation_artifacts import (OBSERVATION_FIELDS, merged_observation_fields, write_observation_manifest)

MANIFEST_NAME = "metric_artifact_manifest.json"
JSON_TYPES = {list: "array", dict: "object", str: "string", float: "number", int: "integer", bool: "boolean"}


def _shape(values: object) -> list:
    """描述实际的观测形状，内层长度不一致时保留变量维度。"""
    if not isinstance(values, list):
        return []
    if values and all(isinstance(item, list) for item in values):
        sizes = {len(item) for item in values}
        return [len(values), sizes.pop() if len(sizes) == 1 else None]
    return [len(values)]


def artifact_schema_id(manifest: dict) -> str:
    """按格式、列语义和列类型标识结构，同一结构可复用于不同样本量。"""
    schema = {key: manifest[key] for key in ("artifact_type", "format", "schema_version")}
    schema["fields"] = {
        name: {"semantic": field["semantic"], "type": field["type"]}
        for name, field in manifest["fields"].items()
    }
    return _digest(schema)


def write_cell_metric_manifest(cell: Path, spec: dict, split: dict, payload: dict) -> dict:
    """由 Executor 在预测与参考值对齐后声明实际记录下来的观测。"""
    cell_spec = read_json(cell / "worker" / "experiment_spec.json")
    method = cell_spec["method_ref"]
    group = cell_spec.get("group_id") or cell.name.rsplit("-", 1)[-1]
    fields = {}
    for name, semantic in OBSERVATION_FIELDS.items():
        if name in payload and type(payload[name]) in JSON_TYPES:
            fields[name] = {"semantic": semantic, "type": JSON_TYPES[type(payload[name])],
                            "shape": _shape(payload[name])}
    observation_manifest = write_observation_manifest(cell, spec, payload)
    if observation_manifest:
        fields.update(merged_observation_fields(observation_manifest))
    manifest = {
        "artifact_id": f"{cell.parent.name}/{cell.name}/evaluator_input",
        "artifact_type": "aligned_evaluation_input",
        "schema_version": "1.0", "path": "evaluator_input.json", "format": "json",
        "sha256": sha256_file(cell / "evaluator_input.json"),
        "row_count": len(split["evaluation_ids"]), "fields": fields, "producer": "SupervisorAdapter",
        "provenance": {
            "experiment_id": spec["experiment_id"], "dataset_split": split["kind"],
            "seed": split["seed"], "arm": group, "method": method,
            "split_sha256": sha256_file(cell / "split.json"),
        },
    }
    manifest["artifact_schema_id"] = artifact_schema_id(manifest)
    validate_artifact("metric_artifact_manifest", manifest)
    write_json_atomic(cell / MANIFEST_NAME, manifest)
    return manifest


def read_metric_artifact_manifest(path: Path) -> tuple[dict, Path]:
    """核验输入文件、路径边界以及 Manifest 自身声明的结构和划分。"""
    manifest = read_json(path)
    validate_artifact("metric_artifact_manifest", manifest, source=str(path))
    root = path.parent.resolve()
    relative = Path(manifest["path"])
    artifact = (root / relative).resolve()
    if relative.is_absolute() or not artifact.is_relative_to(root) or not artifact.is_file():
        raise ContractError("指标产物路径越界或不存在")
    if (sha256_file(artifact) != manifest["sha256"] or artifact_schema_id(manifest) != manifest["artifact_schema_id"]
            or sha256_file(root / "split.json") != manifest["provenance"]["split_sha256"]):
        raise ContractError("指标产物、结构或数据划分摘要不匹配")
    for field in manifest["fields"].values():
        source = field.get("source")
        if not source:
            continue
        relative = Path(source["path"])
        extra = (root / relative).resolve()
        if relative.is_absolute() or not extra.is_relative_to(root) or not extra.is_file():
            raise ContractError("指标引用的观测产物路径越界或不存在")
        if sha256_file(extra) != source["sha256"]:
            raise ContractError("指标引用的观测产物摘要不匹配")
    return manifest, artifact
