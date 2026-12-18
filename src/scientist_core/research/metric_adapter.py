
"""按已批准输入契约选择或构建数据适配器。"""
from __future__ import annotations

import csv
import json
from pathlib import Path

from ..contracts.loader import ContractError, read_json
from .metric_artifacts import JSON_TYPES, read_metric_artifact_manifest
from .metric_registry import _digest
from .observation_artifacts import load_observation_file


def readiness(definition: dict | None, manifests: list[dict], *, implementation: dict | None = None,
              adapter: dict | None = None) -> dict:
    """给 Pilot 和 Confirmation 返回可审计的指标准备状态。"""
    if definition is None:
        return {"status": "DEFINITION_PENDING"}
    contract = definition["input_contract"]
    if not manifests:
        return {"status": "BLOCKED_MISSING_DATA", "missing_inputs": sorted(contract)}
    missing = set()
    for manifest in manifests:
        observations = {(field["semantic"], field["type"]) for field in manifest["fields"].values()}
        missing.update(name for name, row in contract.items() if (row["observed_as"], row["type"]) not in observations)
    if missing:
        return {"status": "BLOCKED_MISSING_DATA", "missing_inputs": sorted(missing)}
    if implementation is None:
        return {"status": "IMPLEMENTATION_PENDING"}
    if adapter is None or not all(adapter_is_compatible(adapter, definition, manifest) for manifest in manifests):
        return {"status": "ADAPTER_PENDING"}
    return {"status": "READY"}


def adapter_is_compatible(adapter: dict, definition: dict, manifest: dict) -> bool:
    """检查缓存 Adapt­er 对运行时 Artifact Schema 和科学语义的绑定。"""
    contract = definition["input_contract"]
    mapping = adapter.get("fields", {})
    if (adapter.get("artifact_schema_id") != manifest.get("artifact_schema_id")
            or adapter.get("input_contract_sha256") != _digest(contract) or set(mapping) != set(contract)):
        return False
    source_fields = manifest["fields"]
    return all(source_fields.get(column, {}).get("semantic") == contract[name]["observed_as"]
               and source_fields[column]["type"] == contract[name]["type"] for name, column in mapping.items())


def build_metric_adapter(definition: dict, manifest: dict, candidates: list[dict]) -> dict:
    """优先复用兼容适配器，或由确定性字段映射生成可独立审核的新版本。"""
    for adapter in candidates:
        if adapter_is_compatible(adapter, definition, manifest):
            return adapter
    fields = {}
    for name, required in definition["input_contract"].items():
        matches = [column for column, field in manifest["fields"].items()
                   if field["semantic"] == required["observed_as"] and field["type"] == required["type"]]
        if len(matches) != 1:
            raise ContractError(f"MISSING_REQUIRED_INPUT: {name} 需要一个可唯一确定且语义兼容的原始字段")
        fields[name] = matches[0]
    schema = manifest["artifact_schema_id"]
    contract_hash = _digest(definition["input_contract"])
    return {"adapter_id": "mapping_" + _digest({"schema": schema, "contract": contract_hash})[:24],
            "version": "1.0", "artifact_schema_id": schema, "input_contract_sha256": contract_hash,
            "fields": fields}


def _csv_columns(path: Path, manifest: dict) -> dict:
    """按表头和严格的行形状读取列数组，保留行顺序与全部观测。"""
    with path.open(encoding="utf-8", newline="") as handle:
        table = csv.DictReader(handle)
        names = table.fieldnames or []
        if len(set(names)) != len(names) or not set(manifest["fields"]) <= set(names):
            raise ContractError("MISSING_REQUIRED_INPUT: CSV 表头重复或缺少已声明字段")
        columns = {name: [] for name in manifest["fields"]}
        for row in table:
            if None in row or any(value is None for value in row.values()):
                raise ContractError("CSV 行长度与表头不一致")
            for name, column in columns.items():
                value = row[name]
                try:
                    decoded = json.loads(value)
                except json.JSONDecodeError:
                    decoded = value
                column.append(decoded)
    if any(len(values) != manifest["row_count"] for values in columns.values()):
        raise ContractError("CSV 实际行数与 Manifest 不一致")
    return columns


def adapt_metric_input(adapter: dict, definition: dict, manifest_path: Path) -> dict:
    """读取唯一授权产物，生成不含路径的标准化指标输入。"""
    manifest, artifact = read_metric_artifact_manifest(manifest_path)
    if not adapter_is_compatible(adapter, definition, manifest):
        raise ContractError("ADAPTER_PENDING: 适配器与产物或标准化输入契约不匹配")
    values = read_json(artifact) if manifest["format"] == "json" else _csv_columns(artifact, manifest)
    inputs = {}
    for name, column in adapter["fields"].items():
        expected = definition["input_contract"][name]["type"]
        field = manifest["fields"][column]
        source = field.get("source")
        value = (load_observation_file(source, manifest_path.parent) if source else values.get(column))
        actual = JSON_TYPES.get(type(value))
        if actual != expected and (actual, expected) != ("integer", "number"):
            raise ContractError(f"MISSING_REQUIRED_INPUT: {column} 不满足 {name} 的 {expected} 类型")
        inputs[name] = value
    return inputs
