"""人工协议补丁的定位、更新和 Schema 校验。"""
from __future__ import annotations

from copy import deepcopy
import json
import re

from jsonschema import Draft7Validator

from ..contracts.loader import ContractError, load_schema


def pointer_parts(path: str) -> tuple[str, ...]:
    """解析非根 JSON Pointer，拒绝无效转义。"""
    if not isinstance(path, str) or not path.startswith("/") or re.search(r"~(?![01])", path):
        raise ContractError(f"无效的 JSON Pointer · {path!r}")
    return tuple(part.replace("~1", "/").replace("~0", "~") for part in path[1:].split("/"))


def _key(container, part: str):
    """仅允许定位已有的数组元素，禁止追加或自动补齐。"""
    if isinstance(container, list) and re.fullmatch(r"0|[1-9][0-9]*", part):
        if len(part) <= len(str(len(container))) and int(part) < len(container):
            return int(part)
    elif isinstance(container, dict):
        return part
    raise ContractError(f"路径无法定位字段或数组位置 · {part!r}")


def matches_update(value: dict, update: dict) -> bool:
    """复核时核对字段实际值，区分缺失、null、数字和布尔值。"""
    try:
        for part in pointer_parts(update["path"]):
            value = value[_key(value, part)]
    except (KeyError, ContractError):
        return False
    return _json(value) == _json(update["value"])


def _json(value) -> str:
    """比较和校验 JSON 值，拒绝非有限数字。"""
    try:
        return json.dumps(value, sort_keys=True, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ContractError(f"无效 JSON 值 · {exc}") from exc


def _child_schema(schema: dict | bool, parent, key, root: dict) -> tuple[dict | bool, bool]:
    """找出显式声明的子字段，支持仓库 Schema 使用的本地引用。"""
    while isinstance(schema, dict) and "$ref" in schema:
        reference = schema["$ref"]
        if not reference.startswith("#/"):
            raise ContractError(f"不支持的字段 Schema 引用 · {reference}")
        schema = root
        for part in pointer_parts(reference[1:]):
            schema = schema[part]
    if isinstance(schema, dict) and "if" in schema:
        branch = "then" if _validator_at(root, schema["if"]).is_valid(parent) else "else"
        selected = schema.get(branch, {})
        schema = {**schema, **selected, "properties": {
            **selected.get("properties", {}), **schema.get("properties", {}),
        }}
    if isinstance(key, int):
        items = schema.get("items", True) if isinstance(schema, dict) else schema
        if isinstance(items, list):
            items = items[key] if key < len(items) else schema.get("additionalItems", True)
        return items, False
    if isinstance(schema, dict) and key in schema.get("properties", {}):
        return schema["properties"][key], True
    if isinstance(schema, dict):
        for pattern, child in schema.get("patternProperties", {}).items():
            if re.search(pattern, key):
                return child, False
        return schema.get("additionalProperties", "properties" not in schema), False
    return schema, False


def _validator_at(root: dict, field: dict | bool) -> Draft7Validator:
    """定位子 Schema 时保留其本地引用的根文档。"""
    return Draft7Validator({**root, "$ref": "#/__updated_field", "__updated_field": field})


def apply_protocol_updates(target_object: dict, updates: list[dict], target_schema: dict) -> dict:
    """以整批为单位更新协议副本，字段合规后再校验完整协议。"""
    result = deepcopy(target_object)
    paths = {}
    validator = Draft7Validator(target_schema)
    for update in updates:
        path = update["path"]
        parts = pointer_parts(path)
        value = update["value"]
        encoded = _json(value)
        if parts in paths and paths[parts] == encoded:
            continue
        if any(parts[:len(other)] == other or other[:len(parts)] == parts for other in paths):
            raise ContractError(f"补丁存在同路径或父子路径冲突 · {path}")
        paths[parts] = encoded
        parent, schema, root = result, target_schema, target_schema
        for index, part in enumerate(parts):
            key = _key(parent, part)
            schema, declared = _child_schema(schema, parent, key, root)
            if parts[0] == "generated_plan" and index == 0 and "generated_plan" in target_schema.get("properties", {}):
                root = schema = load_schema("generated_plan")
            leaf = index == len(parts) - 1
            if schema is False or (isinstance(parent, dict) and key not in parent and not (leaf and declared)):
                raise ContractError(f"Schema 或当前草案没有可修改的字段 · {path}")
            if leaf:
                # 在根 Schema 内校验一并处理本地引用和完整字段类型。
                field_validator = _validator_at(root, schema)
                if errors := list(field_validator.iter_errors(value)):
                    raise ContractError(f"Schema 不接受 {path} · {errors[0].message}")
                parent[key] = deepcopy(value)
            else:
                parent = parent[key]
    if errors := list(validator.iter_errors(result)):
        error = errors[0]
        raise ContractError(f"完整协议 Schema 不接受 {error.json_path} · {error.message}")
    if "generated_plan" in result and "generated_plan" in target_schema.get("properties", {}):
        if errors := list(Draft7Validator(load_schema("generated_plan")).iter_errors(result["generated_plan"])):
            error = errors[0]
            raise ContractError(f"GeneratedPlan Schema 不接受 {error.json_path} · {error.message}")
    return result
