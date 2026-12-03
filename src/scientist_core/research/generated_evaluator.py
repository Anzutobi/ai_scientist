"""独立的生成实验评价器。Supervisor 将本文件作为登记插件加载。"""
from __future__ import annotations

import ast
from collections import Counter
import json
import math
from pathlib import Path
from statistics import fmean

DIRECTIONS = {"accuracy": "maximize", "macro_f1": "maximize", "balanced_accuracy": "maximize",
              "exact_match": "maximize", "mae": "minimize", "rmse": "minimize",
              "ari": "maximize", "nmi": "maximize", "silhouette": "maximize"}
CLUSTER_RECIPES = {"ari", "nmi", "silhouette"}
CLUSTER_ALIASES = {
    "adjusted_rand_score": "ari", "adjusted_rand_index": "ari",
    "normalized_mutual_info": "nmi", "normalized_mutual_info_score": "nmi",
    "silhouette_score": "silhouette",
}
MAX_SILHOUETTE_ROWS = 5000


def formula_code(text):
    """把受限算术表达式编译成评分函数使用的代码。"""
    tree = ast.parse(text, mode="eval")
    for node in ast.walk(tree):
        if type(node) in (ast.Expression, ast.Load, ast.Add, ast.Sub, ast.Mult, ast.Div, ast.UAdd, ast.USub,
                          ast.BinOp, ast.UnaryOp):
            continue
        if type(node) is ast.Name and node.id in {"pred", "target", "abs", "min", "max"}:
            continue
        if type(node) is ast.Constant and type(node.value) in (int, float) and math.isfinite(node.value):
            continue
        if (type(node) is ast.Call and isinstance(node.func, ast.Name) and node.func.id in {"abs", "min", "max"}
                and not node.keywords):
            continue
        raise ValueError("自定义指标仅支持有限算术、pred、target、abs、min 与 max")
    return compile(tree, "<metric-formula>", "eval")


def score(recipe, targets, predictions, formula=None, *, features=None, distance="euclidean"):
    """对独立参考目标和 Worker 预测计算指定指标。"""
    if recipe == "silhouette":
        from sklearn.metrics import silhouette_score

        if not features or len(features) != len(predictions) or len(features) > MAX_SILHOUETTE_ROWS:
            raise ValueError(f"silhouette 要求一一配对的数值特征，至多 {MAX_SILHOUETTE_ROWS} 条")
        if not 2 <= len(set(predictions)) < len(predictions):
            raise ValueError("silhouette 至少需要两个簇，且簇数少于留出样本数")
        return float(silhouette_score(features, predictions, metric=distance))
    if not targets or len(targets) != len(predictions):
        raise ValueError("评价要求非空且一一配对的预测")
    if recipe in {"ari", "nmi"}:
        from sklearn.metrics import adjusted_rand_score, normalized_mutual_info_score

        metric = adjusted_rand_score if recipe == "ari" else normalized_mutual_info_score
        return float(metric(targets, predictions))
    pairs = list(zip(targets, predictions))
    if recipe in {"accuracy", "exact_match"}:
        return fmean(target == pred for target, pred in pairs)
    if recipe in {"mae", "rmse"}:
        errors = [abs(float(target) - float(pred)) for target, pred in pairs]
        return fmean(errors) if recipe == "mae" else math.sqrt(fmean(value * value for value in errors))
    if recipe == "mean_formula":
        code = formula_code(formula)
        common = {"__builtins__": {}, "abs": abs, "min": min, "max": max}
        values = [eval(code, common, {"pred": float(pred), "target": float(target)}) for target, pred in pairs]
        return fmean(values)
    if recipe not in {"balanced_accuracy", "macro_f1"}:
        raise ValueError("未知评价指标")
    actual = Counter(targets)
    predicted = Counter(predictions)
    matches = Counter(target for target, pred in pairs if target == pred)
    if recipe == "balanced_accuracy":
        return fmean(matches[label] / count for label, count in actual.items())
    return fmean(2 * matches[label] / (actual[label] + predicted[label]) for label in actual.keys() | predicted.keys())


def validate_metrics(definitions, task_type, *, has_targets=True, distance="euclidean"):
    """核对指标与数据契约及冻结的预期样例，返回运行时合法分数范围。"""
    compatible = {
        "classification": {"accuracy", "exact_match", "macro_f1", "balanced_accuracy"},
        "regression": {"mae", "rmse", "mean_formula", "exact_match"},
        "structured": {"exact_match"},
        "clustering": CLUSTER_RECIPES if has_targets else {"silhouette"},
    }
    ranges = {}
    for name, definition in definitions.items():
        recipe = definition["recipe"]
        canonical = CLUSTER_ALIASES.get(name, name)
        if canonical in DIRECTIONS and canonical != recipe:
            raise ValueError(f"已知指标 {name} 必须使用同名计算配方")
        built_in = DIRECTIONS.get(recipe)
        if recipe not in compatible[task_type] or (built_in and definition["direction"] != built_in):
            raise ValueError(f"指标 {name} 与实验类型或方向不匹配")
        if recipe == "mean_formula" and len(definition.get("checks", [])) < 2:
            raise ValueError("自定义指标至少需要两组预期样例")
        for check in definition.get("checks", []):
            value = score(recipe, check.get("targets"), check["predictions"], definition.get("formula"),
                          features=check.get("features"), distance=distance)
            if not math.isclose(value, check["expected"], rel_tol=1e-9, abs_tol=1e-9):
                raise ValueError(f"指标 {name} 未通过预期样例")
        lower = -1 if recipe in {"ari", "silhouette"} else 0
        ranges[name] = [lower, 1] if built_in == "maximize" else [0, None] if built_in else [None, None]
    return ranges


class GeneratedEvaluator:
    """使用控制器锁定的指标及标签，不依赖训练代码。"""

    def __init__(self, payload):
        """载入 Supervisor 封存的预测、目标与指标定义。"""
        self.candidate_id = payload["candidate_id"]
        self.targets, self.predictions = payload["targets"], payload["predictions"]
        self.features = payload.get("features")
        self.distance = payload.get("distance", "euclidean")
        self.definitions = payload["metric_definitions"]
        self.supported_metrics = tuple(self.definitions)

    def score(self, metric):
        """计算单个注册指标并拒绝非有限成绩。"""
        definition = self.definitions[metric]
        value = score(definition["recipe"], self.targets, self.predictions, definition.get("formula"),
                      features=self.features, distance=self.distance)
        if not math.isfinite(value):
            raise ValueError("指标输出必须是有限数值")
        return value


def create_evaluator(path: Path):
    """由现有 Supervisor Gateway 调用，返回独立评价插件。"""
    return GeneratedEvaluator(json.loads(path.read_text(encoding="utf-8")))
