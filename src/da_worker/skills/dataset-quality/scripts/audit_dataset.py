"""计算结构化数据质量统计，供 DA Worker 及实验 Planner 使用。"""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
import csv
import hashlib
from itertools import islice
import json
import math
from pathlib import Path
import sys

ROW_LIMIT = 10_000
COLUMN_SUMMARY_LIMIT = 12


def _arff_rows(handle):
    """把常用 ARFF 类型转换为和训练入口相同的标量。"""
    from scipy.io.arff import loadarff

    values, _ = loadarff(handle)
    for row in values:
        decoded = {}
        for name in values.dtype.names:
            value = row[name].item()
            if isinstance(value, bytes):
                value = value.decode("utf-8")
            decoded[name] = None if value == "?" or isinstance(value, float) and math.isnan(value) else value
        yield decoded


def _parquet_rows(path):
    """分批读取审计所需的 Parquet 行。"""
    from pyarrow.parquet import ParquetFile

    for batch in ParquetFile(path).iter_batches(batch_size=2048):
        yield from batch.to_pylist()


@contextmanager
def records(path, spec):
    """按训练使用的格式读取对象记录，保留结构错误供审核。"""
    kind = spec["format"]
    if kind == "parquet":
        yield _parquet_rows(path)
        return
    with path.open(encoding="utf-8-sig", newline="") as handle:
        if kind in {"csv", "tsv"}:
            reader = csv.reader(handle, delimiter="\t" if kind == "tsv" else spec.get("delimiter", ","), strict=True)
            header = next(reader, [])
            fields = {index: name for index, name in enumerate(header) if name.strip()}
            if not fields or len(set(fields.values())) != len(fields):
                raise ValueError("表头为空或存在重复列")
            yield ({name: csv_scalar(row[index]) for index, name in fields.items()} if len(row) == len(header) else None
                   for row in reader if row)
        elif kind == "jsonl":
            yield (json.loads(line) for line in handle if line.strip())
        elif kind == "json":
            value = json.load(handle)
            if not isinstance(value, list):
                raise ValueError("JSON 数据需要记录数组")
            yield value
        elif kind == "arff":
            yield _arff_rows(handle)
        else:
            raise ValueError("不支持的数据格式")


def missing(value):
    """区分空值与有效的零或布尔值。"""
    return value is None or isinstance(value, str) and not value.strip()


def numerical(value):
    """检查回归目标和聚类输入能否表示有限实数。"""
    try:
        return not isinstance(value, bool) and math.isfinite(float(value))
    except (TypeError, ValueError, OverflowError):
        return False


def resolve_columns(requested, available):
    """Resolve declared feature names exactly or through unambiguous separator normalization."""
    normalized = {}
    for name in available:
        key = "".join(char for char in name.casefold() if char.isalnum())
        normalized.setdefault(key, []).append(name)
    resolved = set()
    for name in requested:
        if name in available:
            resolved.add(name)
            continue
        key = "".join(char for char in name.casefold() if char.isalnum())
        matches = normalized.get(key, [])
        if len(matches) != 1:
            return None
        resolved.add(matches[0])
    return resolved


def csv_scalar(value):
    """用训练采用的标量规则解析 CSV 样本和分类标签。"""
    if isinstance(value, str):
        try:
            candidate = json.loads(value)
            if type(candidate) in (float, int, bool) and math.isfinite(candidate):
                return candidate
        except (ValueError, OverflowError):
            pass
    return value


def audit(path, spec):
    """核对字段、样本和标签是否支持当前任务，并记录抽样统计。"""
    target = spec.get("target")
    features = spec.get("features")
    task_type = spec["task_type"]
    manifest = spec.get("dataset_manifest", {})
    problems = set(manifest.get("schema_issues", []))
    excluded = {row["name"] for row in manifest.get("fields", [])
                if row["role"] in {"id", "ignore", "metadata", "target"}} | set(manifest.get("id_columns", []))
    signatures = {}
    constant_candidates = {}
    parse_failed = False
    if not target and task_type != "clustering":
        problems.add("监督实验未指定目标列")
    if target and features and target in features:
        problems.add("特征中包含目标列")
    seen_rows, columns, checked_features = set(), set(), set()
    counts = Counter()
    matching_targets = Counter()
    types = {}
    labels = Counter()
    rows = duplicates = missing_targets = 0
    truncated = False
    first_features = None

    try:
        with records(path, spec) as incoming:
            for index, row in enumerate(islice(incoming, ROW_LIMIT + 1)):
                if index == ROW_LIMIT:
                    truncated = True
                    break
                rows += 1
                if not isinstance(row, dict) or None in row:
                    problems.add("数据包含非对象记录或 CSV 列数错误")
                    continue
                canonical = json.dumps(row, ensure_ascii=False, sort_keys=True, allow_nan=False)
                signature = hashlib.sha256(canonical.encode("utf-8")).digest()
                duplicates += signature in seen_rows
                seen_rows.add(signature)
                label = row.get(target) if target else None
                if target:
                    missing_targets += missing(label)
                    if not missing(label):
                        labels[json.dumps(label, sort_keys=True, ensure_ascii=False)] += 1
                        if task_type == "regression" and not numerical(label):
                            problems.add("回归目标含非有限数值")
                used = (resolve_columns(features, row.keys()) if features is not None else {
                    name for name, value in row.items()
                    if name != target and name not in excluded and not _identifier_column(name) and not missing(value)
                })
                if not used or not used <= row.keys():
                    problems.add("数据缺少协议指定的输入特征")
                    used = set()
                if unexpected := used.intersection(excluded):
                    problems.add("协议的输入列包含 ID、目标或排除字段")
                    used -= unexpected
                checked_features.update(used)
                if task_type == "clustering":
                    if first_features is None:
                        first_features = used
                    if used != first_features or any(
                        type(row.get(field)) not in (int, float) or not numerical(row.get(field))
                        for field in used
                    ):
                        problems.add("聚类输入需要列一致的有限数值")
                for name, value in row.items():
                    columns.add(name)
                    serialized = json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)
                    signatures.setdefault(name, hashlib.sha256()).update((serialized + "\n").encode())
                    if not missing(value):
                        first_value, same = constant_candidates.get(name, (serialized, True))
                        constant_candidates[name] = first_value, same and serialized == first_value
                        counts[name] += 1
                        types.setdefault(name, set()).add(type(value).__name__)
                        if name in used and not missing(label) and type(value) is type(label) and value == label:
                            matching_targets[name] += 1
    except (csv.Error, OSError, ValueError, RecursionError, ImportError, NotImplementedError):
        parse_failed = True
        problems.add("数据文件无法按约定格式解析")

    if rows < 12:
        problems.add("至少需要 12 条数据记录")
    if missing_targets:
        problems.add("数据存在缺失的目标值")
    if not truncated and task_type == "classification":
        if len(labels) < 2:
            problems.add("分类目标至少需要两个类别")
        if labels and min(labels.values()) < 3:
            problems.add("分层验证的每个类别至少需要 3 条样本")
    if checked_features and not counts.keys() & checked_features:
        problems.add("输入特征全部缺失")
    leaks = sorted(name for name in checked_features
                   if rows >= 12 and len(labels) > 1 and matching_targets[name] == rows)
    if leaks:
        problems.add("存在与目标列逐行相同的输入特征")
    checksums = {}
    for name in sorted(checked_features):
        if counts[name] == rows:
            checksums.setdefault(signatures[name].hexdigest(), []).append(name)
    duplicate_columns = [group for group in checksums.values() if len(group) > 1]
    summarized = sorted(columns, key=lambda name: (name != target, counts[name], name))[:COLUMN_SUMMARY_LIMIT]
    return {
        "rows_checked": rows,
        "sample_truncated": truncated,
        "column_count": len(columns),
        "columns": [{"name": name[:100], "types": sorted(types.get(name, ())), "missing": rows - counts[name]}
                    for name in summarized],
        "duplicate_rows": duplicates,
        "constant_columns": sorted(name for name, (_, same) in constant_candidates.items() if same),
        "duplicate_columns": duplicate_columns,
        "excluded_id_columns": sorted(name for name in excluded if name in columns and name != target),
        "dataset_identity": {name: manifest[name] for name in ("canonical_dataset_id", "provider", "license_status")
                             if name in manifest},
        "data_status": "DATA_PARSE_FAILED" if parse_failed else
                       "DATA_SCHEMA_INVALID" if manifest.get("schema_issues") else
                       "UNSUITABLE" if problems else "SOURCE_AVAILABLE",
        "target_missing": missing_targets,
        "target_distinct": len(labels) if target else None,
        "class_counts_range": [min(labels.values()), max(labels.values())]
        if labels and task_type == "classification" else None,
        # 编码顺序与 load_rows 一致。完整且类别数有限时才报告，不披露原始标签。
        **({"class_counts_by_encoded_id": [labels[label] for label in sorted(labels)]}
           if task_type == "classification" and labels and not truncated and len(labels) <= COLUMN_SUMMARY_LIMIT else {}),
        "possible_target_leakage": [name[:100] for name in leaks[:COLUMN_SUMMARY_LIMIT]],
        "blockers": sorted(problems),
    }


def _identifier_column(name):
    """Exclude conventional record identifiers from inferred model features."""
    normalized = "".join(char for char in name.casefold() if char.isalnum())
    return normalized in {"id", "index", "rowid", "recordid", "sampleid", "patientid"}


def main():
    """从 Supervisor 接收任务参数，在授权分析目录输出 JSON 汇总。"""
    spec = json.load(sys.stdin)["arguments"]
    path, data_root = Path(spec["path"]).resolve(), Path("data").resolve()
    if not path.is_relative_to(data_root) or not path.is_file():
        raise ValueError("审计文件不在本次任务的数据目录")
    print(json.dumps(audit(path, spec), ensure_ascii=True, separators=(",", ":")))


if __name__ == "__main__":
    main()
