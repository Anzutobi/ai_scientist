"""定位任务总览和假设产物，同时识别旧运行的平铺结构。"""
from __future__ import annotations

import os
from pathlib import Path
import re
import unicodedata

GROUPED_LAYOUT = "by_hypothesis"


def title_slug(value: str) -> str:
    """把标题转换成简短且可用于 Windows 的目录名片段。"""
    normalized = unicodedata.normalize("NFKC", value)
    words = re.findall(r"[^\W_]+", normalized)
    return "-".join(words)[:20].rstrip("-") or "研究任务"


def overview_path(root: Path, state: dict) -> Path:
    """定位新任务根目录总览或旧任务原有报告。"""
    return root / ("总览.md" if state.get("output_layout") == GROUPED_LAYOUT else "research/feasibility.md")


def hypothesis_directory(root: Path, hypothesis_id: str) -> Path:
    """用稳定的假设编号定位其产物，避免将模型原文作为路径。"""
    if not re.fullmatch(r"H[1-9][0-9]*(?:-R[1-9][0-9]*)*", hypothesis_id):
        raise ValueError("假设编号格式无效")
    return root / hypothesis_id


def experiment_directory(root: Path, state: dict, node: dict) -> Path:
    """为执行、恢复和展示提供一致的路径，兼容旧运行。"""
    run_id = node["run_id"]
    if not isinstance(run_id, str) or not re.fullmatch(r"[a-zA-Z0-9_-]+", run_id):
        raise ValueError("实验运行编号格式无效")
    if state.get("output_layout") == GROUPED_LAYOUT:
        return hypothesis_directory(root, node["hypothesis_id"]) / "runs" / run_id
    return root / "experiment" / "runs" / run_id

def filesystem_path(path: Path) -> Path:
    """以扩展路径访问 Windows 的深层核验文件，保留 UNC 和非 Windows 路径语义。"""
    if os.name != "nt":
        return path
    prefix = "\\\\?\\"
    value = str(path.absolute())
    if value.startswith(prefix):
        return Path(value)
    if value.startswith("\\\\"):
        return Path(prefix + "UNC\\" + value[2:])
    return Path(prefix + value)
