
"""有界读取科学表格与仅提取已选成员的 ZIP 处理。"""
from __future__ import annotations

import csv
import importlib.util
import json
import math
from pathlib import Path, PurePosixPath, PureWindowsPath
import stat
import time
import zipfile

TABLE_FORMATS = {"csv", "tsv", "json", "jsonl", "arff", "parquet"}


def format_supported(kind: str | None) -> bool:
    """按当前环境确认格式读取能力。"""
    dependencies = {"arff": "scipy", "parquet": "pyarrow"}
    return kind in TABLE_FORMATS and (kind not in dependencies or importlib.util.find_spec(dependencies[kind]) is not None)


def _scalar(value: str):
    """识别有限数值或布尔值，保留原始文本字段。"""
    try:
        parsed = json.loads(value)
        if type(parsed) in (float, int, bool) and math.isfinite(parsed):
            return parsed
    except (ValueError, OverflowError):
        pass
    return value


def _parquet_records(path: Path):
    """逐批读取 Parquet 记录，保持可选依赖。"""
    import pyarrow.parquet as parquet

    file = parquet.ParquetFile(path)
    for batch in file.iter_batches(batch_size=2048):
        yield from batch.to_pylist()


def _arff_records(handle):
    """按 ARFF 标头读取常见的数值和枚举字段。"""
    from scipy.io.arff import loadarff

    records, _ = loadarff(handle)
    for row in records:
        values = {}
        for name in records.dtype.names:
            value = row[name].item()
            if isinstance(value, bytes):
                value = value.decode("utf-8")
            values[name] = None if value == "?" or isinstance(value, float) and math.isnan(value) else value
        yield values


def records(path: Path, dataset: dict):
    """提供实验和资源检查共用的数据行解析，拒绝伪装成数据的网页。"""
    kind = dataset["format"]
    if not format_supported(kind):
        raise ValueError(f"UNSUPPORTED_FORMAT · {kind} 缺少可用解析器")
    with path.open("rb") as handle:
        prefix = handle.read(512).removeprefix(b"\xef\xbb\xbf").lstrip()
    lower = prefix.lower()
    if not prefix or lower.startswith((b"<", b"pk\x03\x04", b"\x1f\x8b")):
        raise ValueError("DATA_PARSE_FAILED · 资源为空、返回网页或归档与契约不符")
    if kind == "parquet":
        if not prefix.startswith(b"PAR1"):
            raise ValueError("DATA_PARSE_FAILED · Parquet 内容标记不匹配")
        yield from _parquet_records(path)
        return
    with path.open(encoding="utf-8-sig", newline="") as handle:
        if kind in {"csv", "tsv"}:
            delimiter = "\t" if kind == "tsv" else dataset.get("delimiter", ",")
            reader = csv.reader(handle, delimiter=delimiter, strict=True)
            names = next(reader, [])
            columns = {index: name for index, name in enumerate(names) if name.strip()}
            if not columns or len(set(columns.values())) != len(columns):
                raise ValueError("DATA_SCHEMA_INVALID · 缺少字段或含重复列名")
            for row in reader:
                if not row:
                    continue
                if len(row) != len(names):
                    raise ValueError("DATA_PARSE_FAILED · 表格行长度与列结构不一致")
                yield {name: _scalar(row[index]) for index, name in columns.items()}
        elif kind == "jsonl":
            for line in handle:
                if line.strip():
                    yield json.loads(line)
        elif kind == "json":
            values = json.load(handle)
            if not isinstance(values, list):
                raise ValueError("DATA_PARSE_FAILED · JSON 需要记录数组")
            yield from values
        else:
            yield from _arff_records(handle)


def inspect_dataset(path: Path, dataset: dict, deadline: float) -> dict:
    """下载完成后核实格式并统计真实字段，供资源清单及 DA Worker 使用。"""
    columns = {}
    count = 0
    for row in records(path, dataset):
        if not isinstance(row, dict) or not row:
            raise ValueError("DATA_SCHEMA_INVALID · 数据需要结构化记录")
        if time.monotonic() >= deadline:
            raise TimeoutError("数据格式核验超过时限")
        count += 1
        columns.update(dict.fromkeys(row))
    if count == 0:
        raise ValueError("DATA_PARSE_FAILED · 文件没有数据记录")
    return {"rows": count, "columns": len(columns), "column_names": list(columns)}


def extract_zip(archive: Path, destination: Path, member_name: str, limit: int, deadline: float) -> None:
    """验证全部归档成员，再按同一字节和时限只提取一个已冻结成员。"""
    if not member_name:
        raise ValueError("AMBIGUOUS · ZIP 未绑定目标成员")
    with zipfile.ZipFile(archive) as bundle:
        entries = bundle.infolist()
        if not 1 <= len(entries) <= 128 or sum(item.file_size for item in entries) > limit:
            raise ValueError("SIZE_LIMIT · ZIP 的成员数或总解压大小超限")
        names = set()
        for item in entries:
            name = item.orig_filename
            posix = PurePosixPath(name)
            windows = PureWindowsPath(name)
            kind = stat.S_IFMT(item.external_attr >> 16)
            if (posix.is_absolute() or windows.drive or windows.root or "\\" in name or "\x00" in name
                    or any(part in {"", ".", ".."} for part in name.rstrip("/").split("/"))
                    or kind not in {0, stat.S_IFDIR, stat.S_IFREG} or name.casefold() in names
                    or item.flag_bits & 1):
                raise ValueError("DATA_PARSE_FAILED · ZIP 含不安全路径、链接、加密项或重复名称")
            names.add(name.casefold())
            if item.file_size > max(1, item.compress_size) * 150:
                raise ValueError("SIZE_LIMIT · ZIP 成员压缩比超限")
        if member_name not in bundle.namelist() or bundle.getinfo(member_name).is_dir():
            raise ValueError("DATA_SCHEMA_INVALID · ZIP 缺少协议选定的数据文件")
        count = 0
        with bundle.open(member_name) as source, destination.open("xb") as target:
            while chunk := source.read(64 * 1024):
                count += len(chunk)
                if count > limit or time.monotonic() >= deadline:
                    raise ValueError("SIZE_LIMIT · ZIP 解压超出容量或时限")
                target.write(chunk)
