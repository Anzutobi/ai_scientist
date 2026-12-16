"""以声明的身份、对齐和映射逐项验证数据集表示。"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
import hashlib
import math
from pathlib import Path

from ..contracts.loader import sha256_file
from .dataset_constraints import dataset_digest


def _atom(value):
    """给摘要使用稳定的标量表示，数值 1 与 1.0 使用同一十进制值。"""
    if type(value) in (float, int):
        number = Decimal(str(value))
        if not number.is_finite():
            raise ValueError("非有限数值")
        text = format(number, "f") if number else "0"
        return ["number", text.rstrip("0").rstrip(".") if "." in text else text]
    if value is None or type(value) in (str, bool):
        return [type(value).__name__, value]
    raise ValueError("不可比较的字段类型")


def _align(rows, column):
    """按声明的唯一 ID 对齐，拒绝缺失和重复 ID。"""
    indexed = {}
    for row in rows:
        value = row.get(column)
        if value is None or value == "":
            raise ValueError("缺少对齐 ID")
        key = tuple(_atom(value))
        if key in indexed:
            raise ValueError("样本 ID 重复")
        indexed[key] = row
    return indexed


def verify_equivalence(config: dict, upstream: dict, representation: dict, upstream_rows, representation_rows, *,
                       upstream_file: Path | None = None) -> dict:
    """在两边身份快照、原件摘要、全量样本及字段语义一致时发布验证证据。"""
    about = {"canonical_dataset_id": config.get("canonical_dataset_id"), "upstream_source": upstream.get("source"),
             "verification_config_version": config.get("config_version")}

    def result(status, reason, **details):
        return {**about, "verification_status": status, "reason": reason, **details}

    if not config.get("config_version") or not config.get("canonical_dataset_id"):
        return result("UNVERIFIED", "缺少等价性配置或规范身份")
    try:
        for manifest, key in [(upstream, "upstream"), (representation, "representation")]:
            expected = config[key]
            if "version" not in expected or not all(expected.get(name) for name in ("provider", "provider_dataset_id")):
                return result("UNVERIFIED", "缺少平台身份或快照声明")
            if manifest.get("canonical_dataset_id") != config["canonical_dataset_id"] or any(
                manifest.get(name) != expected[name] for name in ("provider", "provider_dataset_id", "version")
            ):
                return result("NOT_EQUIVALENT", "规范身份、平台身份或快照与声明不一致")
        mapping = config["field_mapping"]
        target = config["target_column"]
        if not mapping or mapping.get(target) is None or len(set(mapping.values())) != len(mapping):
            return result("VERIFICATION_FAILED", "字段映射必须是一一映射并包含目标")
        optional_hash = config.get("source_artifact_sha256")
        if optional_hash and upstream_file is None:
            return result("UNVERIFIED", "缺少声明所需的权威文件")
        raw_hash = sha256_file(upstream_file) if upstream_file is not None else None
        if optional_hash and optional_hash != raw_hash:
            return result("VERIFICATION_FAILED", "权威文件 SHA256 与声明不符")
        labels = config.get("label_mapping", {})
        if len({tuple(_atom(value)) for value in labels.values()}) != len(labels):
            return result("VERIFICATION_FAILED", "目标编码映射必须一一对应")
        if config.get("target_classes") and representation.get("target_classes") != config["target_classes"]:
            return result("NOT_EQUIVALENT", "目标类别语义变化")
        omitted = set(config.get("omitted_columns", []))
        if set(mapping) & omitted:
            return result("VERIFICATION_FAILED", "删除字段与研究字段映射冲突")
        left = list(upstream_rows)
        right = list(representation_rows)
        if not left or len(left) != len(right):
            return result("NOT_EQUIVALENT", "样本数量不一致或为空")
        alignment = config.get("alignment", {})
        if alignment.get("method") == "id":
            first = _align(left, alignment["upstream_column"])
            second = _align(right, alignment["representation_column"])
            if first.keys() != second.keys():
                return result("NOT_EQUIVALENT", "两边的样本 ID 集合不同")
            order = sorted(first, key=repr)
            pairs = ((first[key], second[key]) for key in order)
            side_ids = {alignment["upstream_column"]}, {alignment["representation_column"]}
        elif alignment.get("method") == "ordered" and alignment.get("evidence"):
            pairs = zip(left, right, strict=True)
            side_ids = set(), set()
        else:
            return result("UNVERIFIED", "缺少可靠的样本对齐依据")
        columns = sorted(mapping)
        tolerance = config.get("absolute_tolerance", {})
        if not set(tolerance) <= set(mapping) - {target} or not all(
                type(value) in (int, float) and math.isfinite(value) and value >= 0 for value in tolerance.values()):
            return result("VERIFICATION_FAILED", "数值容差声明无效")
        hashes = [hashlib.sha256(), hashlib.sha256()]
        header = {"algorithm": "dataset-content-v1", "columns": columns, "target": target, "classes": config.get("target_classes")}
        for checksum in hashes:
            checksum.update(bytes.fromhex(dataset_digest(header)))
        for index, (original, mirror) in enumerate(pairs, 1):
            if (set(original) != set(columns) | omitted | side_ids[0]
                    or set(mirror) != set(mapping.values()) | side_ids[1]):
                return result("NOT_EQUIVALENT", "字段缺失或有未声明的字段")
            left_values = []
            right_values = []
            for name in columns:
                a, b = original[name], mirror[mapping[name]]
                if name == target and labels:
                    a = labels[str(a)]
                left_value, right_value = _atom(a), _atom(b)
                equal = left_value == right_value
                if not equal and name in tolerance and left_value[0] == right_value[0] == "number":
                    equal = abs(Decimal(left_value[1]) - Decimal(right_value[1])) <= Decimal(str(tolerance[name]))
                if not equal:
                    return result("NOT_EQUIVALENT", f"第 {index} 个对齐样本的 {name} 字段不同")
                left_values.append(left_value)
                right_values.append(right_value)
            row_id = _atom(original[alignment["upstream_column"]]) if side_ids[0] else None
            for checksum, values in zip(hashes, (left_values, right_values), strict=True):
                checksum.update(bytes.fromhex(dataset_digest([row_id, values])))
    except (OSError, ValueError, KeyError, TypeError, InvalidOperation) as exc:
        return result("VERIFICATION_FAILED", str(exc))
    return result("VERIFIED", "完整核对规范身份、平台快照、样本以及全部研究字段",
                  source_artifact_sha256=raw_hash, upstream_sha256=raw_hash,
                  normalized_content_sha256=hashes[0].hexdigest(),
                  representation_content_sha256=hashes[1].hexdigest(),
                  field_mapping=mapping, label_mapping=labels, omitted_columns=sorted(omitted),
                  alignment=alignment, absolute_tolerance=tolerance, sample_count=len(left),
                  transformation_description=config.get("transformation_description", "声明式字段与标签映射"))
