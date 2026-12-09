"""轻量通用分类评价器：accuracy、Macro-F1 与 Balanced Accuracy。"""
from __future__ import annotations

import json
from pathlib import Path


class ClassificationEvaluator:
    """根据 labels/predictions 计算基础分类指标。"""

    supported_metrics = ("accuracy", "macro_f1", "balanced_accuracy")

    def __init__(self, input_path: Path):
        """读取含 candidate_id、labels、predictions 的 JSON 评价输入。"""
        data = json.loads(input_path.read_text(encoding="utf-8"))
        labels, predictions = data["labels"], data["predictions"]
        if not isinstance(labels, list) or not isinstance(predictions, list) or not labels or len(labels) != len(predictions):
            raise ValueError("Labels and predictions must have the same nonzero length.")
        values = [*labels, *predictions]
        if type(values[0]) not in (int, str) or any(type(value) is not type(values[0]) for value in values):
            raise ValueError("Labels must be consistently strings or integers; booleans are not labels.")
        self.candidate_id = data["candidate_id"]
        if not isinstance(self.candidate_id, str) or not self.candidate_id:
            raise ValueError("candidate_id must be a nonempty string.")
        self.labels, self.predictions = tuple(labels), tuple(predictions)

    def score(self, metric: str) -> float:
        """返回 accuracy、Macro-F1 或逐类召回率均值；零分母类别记为零。"""
        correct = sum(actual == predicted for actual, predicted in zip(self.labels, self.predictions))
        if metric == "accuracy":
            return correct / len(self.labels)
        if metric == "balanced_accuracy":
            classes = set(self.labels)
            recalls = [sum(actual == label and predicted == label
                           for actual, predicted in zip(self.labels, self.predictions))
                       / sum(actual == label for actual in self.labels) for label in classes]
            return sum(recalls) / len(recalls)
        if metric != "macro_f1":
            raise ValueError(f"Unsupported classification metric: {metric}")

        classes = set(self.labels) | set(self.predictions)
        scores = []
        for label in classes:
            true_positive = sum(actual == label and predicted == label
                                for actual, predicted in zip(self.labels, self.predictions))
            false_positive = sum(actual != label and predicted == label
                                 for actual, predicted in zip(self.labels, self.predictions))
            false_negative = sum(actual == label and predicted != label
                                 for actual, predicted in zip(self.labels, self.predictions))
            denominator = 2 * true_positive + false_positive + false_negative
            scores.append((2 * true_positive / denominator) if denominator else 0.0)
        return sum(scores) / len(scores)


def create_evaluator(input_path: Path) -> ClassificationEvaluator:
    """注册表使用的分类评价器工厂。"""
    return ClassificationEvaluator(input_path)
