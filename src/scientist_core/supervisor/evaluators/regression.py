"""轻量通用回归评价器：MAE 与 RMSE。"""
from __future__ import annotations

import json
import math
from pathlib import Path


class RegressionEvaluator:
    """根据 targets/predictions 计算基础回归指标。"""

    supported_metrics = ("mae", "rmse")

    def __init__(self, input_path: Path):
        """读取含 candidate_id、targets、predictions 的 JSON 评价输入。"""
        data = json.loads(input_path.read_text(encoding="utf-8"))
        targets, predictions = data["targets"], data["predictions"]
        if not isinstance(targets, list) or not isinstance(predictions, list) or not targets or len(targets) != len(predictions):
            raise ValueError("Targets and predictions must have the same nonzero length.")
        values = [*targets, *predictions]
        if any(type(value) not in (int, float) or not math.isfinite(value) for value in values):
            raise ValueError("Regression values must be finite numbers.")
        self.candidate_id = data["candidate_id"]
        if not isinstance(self.candidate_id, str) or not self.candidate_id:
            raise ValueError("candidate_id must be a nonempty string.")
        self.targets, self.predictions = tuple(targets), tuple(predictions)

    def score(self, metric: str) -> float:
        """返回 targets 与 predictions 的平均绝对误差或均方根误差。"""
        errors = [actual - predicted for actual, predicted in zip(self.targets, self.predictions)]
        if metric == "mae":
            return sum(abs(error) for error in errors) / len(errors)
        if metric == "rmse":
            return math.sqrt(sum(error ** 2 for error in errors) / len(errors))
        raise ValueError(f"Unsupported regression metric: {metric}")


def create_evaluator(input_path: Path) -> RegressionEvaluator:
    """注册表使用的回归评价器工厂。"""
    return RegressionEvaluator(input_path)
