"""把人工复核中清晰的字段赋值转成可验证的协议约束。"""
from __future__ import annotations

import copy
import re
from typing import Any

from jsonschema import Draft7Validator

from ..contracts.loader import ContractError, load_schema


ASSIGNMENT = re.compile(
    r"(?P<path>[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)\s+(?:to|=)\s*"
    r"(?P<quote>['\"])(?P<value>.*?)(?P=quote)", re.IGNORECASE,
)
ASSIGNABLE_ROOTS = {
    "baseline_ref", "control_ref", "controls", "dataset_ref", "experimental_procedure",
    "generated_plan", "metric_candidates", "method_ref", "min_effect", "primary_endpoint",
    "primary_metric", "promotion_conditions", "resource_budget", "secondary_endpoints",
    "secondary_metrics", "seeds", "split_ref", "statistical_plan", "stop_conditions",
}


def explicit_assignments(decisions: list[dict]) -> list[dict]:
    """提取审阅意见中带引号的 JSON 字段赋值，不猜测含糊的自然语言。"""
    assignments = []
    for decision in decisions:
        for match in ASSIGNMENT.finditer(decision.get("instruction", "")):
            path = match["path"]
            if path.split(".", 1)[0] not in ASSIGNABLE_ROOTS:
                continue
            expected = match["value"]
            assignments.append({"path": path, "expected_value": expected,
                                "issue_id": decision.get("issue_id")})
    return assignments


def validate_assignment_contracts(assignments: list[dict]) -> None:
    """拒绝未定义的字段赋值及与 JSON Schema 枚举不一致的值。"""
    for assignment in assignments:
        schema = _schema_at_path(assignment["path"])
        if schema is None:
            raise ContractError(f"人工意见指定了不受支持的字段路径 · {assignment['path']}")
        value = _coerce(assignment["expected_value"], schema)
        errors = list(Draft7Validator(schema).iter_errors(value))
        if errors:
            raise ContractError(f"人工意见的字段值不符合 Schema · {assignment['path']} · {errors[0].message}")


def apply_explicit_assignments(value: dict, assignments: list[dict]) -> dict:
    """在 Planner 修订结果中落实通过契约校验的精确字段值。"""
    result = copy.deepcopy(value)
    for assignment in assignments:
        path = assignment["path"].split(".")
        if path[0] == "primary_metric" and "generated_plan" in result:
            resolved = _coerce(assignment["expected_value"], _schema_at_path(assignment["path"]))
            if "primary_metric" in result:
                result["primary_metric"] = resolved
            result.setdefault("primary_endpoint", {})["metric"] = resolved
            continue
        parent = result
        for index, part in enumerate(path[:-1]):
            if part.isdigit() and isinstance(parent, list):
                parent = parent[int(part)]
            elif isinstance(parent, dict):
                current = parent.get(part)
                if current is None:
                    current = [] if path[index + 1].isdigit() else {}
                    parent[part] = current
                parent = current
            else:
                raise ContractError(f"人工意见字段路径与修订结构不匹配 · {assignment['path']}")
        schema = _schema_at_path(assignment["path"])
        field_value = _coerce(assignment["expected_value"], schema)
        if path[-1].isdigit() and isinstance(parent, list):
            index = int(path[-1])
            while len(parent) <= index:
                parent.append(None)
            parent[index] = field_value
        elif isinstance(parent, dict):
            parent[path[-1]] = field_value
        else:
            raise ContractError(f"人工意见字段路径与修订结构不匹配 · {assignment['path']}")
    return result


def _schema_at_path(path: str) -> dict | None:
    parts = path.split(".")
    if parts[0] == "generated_plan":
        parts = parts[1:]
        schema = load_schema("generated_plan")
    else:
        roots = (load_schema("hypothesis")["properties"], load_schema("experiment")["properties"])
        schema = next((properties.get(parts[0]) for properties in roots if parts[0] in properties), None)
        parts = parts[1:]
    if schema is None:
        return None
    for part in parts:
        if schema.get("type") == "array" and part.isdigit():
            schema = schema.get("items")
            if not isinstance(schema, dict):
                return None
            continue
        properties = schema.get("properties", {})
        schema = properties.get(part) or schema.get("additionalProperties")
        if not isinstance(schema, dict):
            return None
    return schema


def _coerce(value: str, schema: dict | None) -> Any:
    """将常见 JSON 字面量还原成目标字段要求的类型。"""
    if schema and schema.get("type") == "integer" and re.fullmatch(r"-?\d+", value):
        return int(value)
    if schema and schema.get("type") == "number":
        try:
            return float(value)
        except ValueError:
            return value
    if schema and schema.get("type") == "boolean" and value.casefold() in {"true", "false"}:
        return value.casefold() == "true"
    return value
