"""独立的生成实验评价器。Supervisor 将本文件作为登记插件加载。"""
from __future__ import annotations

import ast
from collections import Counter
import json
import math
from pathlib import Path
from itertools import combinations
from statistics import fmean

DIRECTIONS = {"accuracy": "maximize", "macro_f1": "maximize", "balanced_accuracy": "maximize",
              "exact_match": "maximize", "mae": "minimize", "rmse": "minimize",
              "ari": "maximize", "nmi": "maximize", "silhouette": "maximize",
              "class_precision": "maximize", "class_recall": "maximize",
              "brier_score": "minimize", "ece": "minimize",
              "pseudo_label_coverage": "maximize", "pseudo_label_accuracy": "maximize",
              "selection_stability_jaccard": "maximize"}

PROBABILITY_METRICS = {"brier_score", "ece", "probability_formula"}
AUDIT_METRICS = {"pseudo_label_accuracy", "pseudo_label_coverage", "audit_formula"}
FORMULA_GLOBALS = {"__builtins__": {}, "abs": abs, "min": min, "max": max}
CLUSTER_RECIPES = {"ari", "nmi", "silhouette"}
CLUSTER_ALIASES = {
    "adjusted_rand_score": "ari", "adjusted_rand_index": "ari",
    "normalized_mutual_info": "nmi", "normalized_mutual_info_score": "nmi",
    "silhouette_score": "silhouette",
}
MAX_SILHOUETTE_ROWS = 5000


def formula_code(text, variables=("pred", "target")):
    """把受限算术表达式编译成评分函数使用的代码。"""
    tree = ast.parse(text, mode="eval")
    allowed = (ast.Expression, ast.Load, ast.Add, ast.Sub, ast.Mult, ast.Div, ast.UAdd, ast.USub,
               ast.BinOp, ast.UnaryOp, ast.Compare, ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE)
    for node in ast.walk(tree):
        if type(node) in allowed:
            continue
        if type(node) is ast.Name and node.id in {*variables, "abs", "min", "max"}:
            continue
        if type(node) is ast.Constant and type(node.value) in (int, float) and math.isfinite(node.value):
            continue
        if (type(node) is ast.Call and isinstance(node.func, ast.Name) and node.func.id in {"abs", "min", "max"}
                and not node.keywords):
            continue
        raise ValueError("自定义指标仅支持有限算术、pred、target、abs、min 与 max")
    return compile(tree, "<metric-formula>", "eval")


def _probability_score(recipe, targets, predictions, rows, bins, formula):
    """从独立留出的标签和完整概率向量计算多类 Brier 或等宽 top-label ECE。"""
    if not rows or not targets or len(rows) != len(targets) or len(rows) != len(predictions):
        raise ValueError("概率评分需要逐样本对齐的真实标签、预测及概率")
    width = len(rows[0])
    if type(bins) is not int or not 1 <= bins <= 100:
        raise ValueError("ECE 等宽分箱数须为 1 至 100")
    gaps = [0.0] * bins
    total_loss = 0.
    code = formula_code(formula, {"p_true", "confidence", "correct", "squared_error"}) if recipe == "probability_formula" else None
    for target, prediction, row in zip(targets, predictions, rows):
        if (width < 2 or len(row) != width or type(target) is not int or not 0 <= target < width
                or type(prediction) is not int or not 0 <= prediction < width
                or any(type(p) not in (int, float) or not 0 <= p <= 1 for p in row)
                or not math.isclose(sum(row), 1., abs_tol=1e-6) or row[prediction] != max(row)):
            raise ValueError("概率列须按类别编码排列，和为 1，预测须为最大概率类别")
        squared_error = sum((p - (label == target)) ** 2 for label, p in enumerate(row))
        confidence = row[prediction]
        if code is not None:
            total_loss += eval(code, FORMULA_GLOBALS, {"p_true": row[target], "confidence": confidence,
                                                       "correct": int(target == prediction), "squared_error": squared_error})
        else:
            total_loss += squared_error
        gaps[min(int(confidence * bins), bins - 1)] += (prediction == target) - confidence
    if recipe in {"brier_score", "probability_formula"}:
        return total_loss / len(rows)
    return sum(abs(gap) for gap in gaps) / len(rows)


def _audit_score(recipe, audit, formula):
    """根据控制器封存的训练池和审计真值评分，留出测试标签不参与。"""
    if not isinstance(audit, dict):
        raise ValueError("需要独立的伪标签审计记录")
    pool, actual, predicted = audit["pool_size"], audit["targets"], audit["predictions"]
    if (type(pool) is not int or pool < 1 or len(actual) != len(predicted) or len(actual) > pool
            or any(type(x) is not int or x < 0 for x in [*actual, *predicted])):
        raise ValueError("伪标签审计的训练池、真实标签与伪标签数量不符")
    if recipe == "pseudo_label_coverage":
        return len(predicted) / pool
    if recipe == "audit_formula":
        counts = {"pool_size": pool, "selected": len(predicted), "correct": sum(a == p for a, p in zip(actual, predicted))}
        return float(eval(formula_code(formula, counts), FORMULA_GLOBALS, counts))
    if not predicted:
        raise ValueError("没有选中伪标签，准确率无定义")
    return fmean(a == p for a, p in zip(actual, predicted))


def score(recipe, targets, predictions, formula=None, *, positive_label=None, features=None, distance="euclidean",
          probabilities=None, bins=10, pseudo_label_audit=None, selection_sets=None):
    """对独立参考目标和 Worker 预测计算指定指标。"""
    if recipe in PROBABILITY_METRICS:
        return _probability_score(recipe, targets, predictions, probabilities, bins, formula)
    if recipe in AUDIT_METRICS:
        return _audit_score(recipe, pseudo_label_audit, formula)
    if recipe == "selection_stability_jaccard":
        if not isinstance(selection_sets, list) or not 2 <= len(selection_sets) <= 100:
            raise ValueError("特征稳定性评分需要至少两次训练子采样的特征集合")
        if any(not isinstance(row, list) or not row or any(not isinstance(name, str) for name in row)
               or len(row) != len(set(row)) for row in selection_sets):
            raise ValueError("特征集合必须包含唯一的特征名")
        sets = [set(row) for row in selection_sets]
        return fmean(len(left & right) / len(left | right) for left, right in combinations(sets, 2))
    if recipe == "silhouette":
        from sklearn.metrics import silhouette_score

        if not features or len(features) != len(predictions) or len(features) > MAX_SILHOUETTE_ROWS:
            raise ValueError(f"silhouette 要求一一配对的数值特征，至多 {MAX_SILHOUETTE_ROWS} 条")
        if not 2 <= len(set(predictions)) < len(predictions):
            raise ValueError("silhouette 至少需要两个簇，且簇数少于留出样本数")
        return float(silhouette_score(features, predictions, metric=distance))
    if not predictions or (targets is None and recipe != "mean_formula") or (targets is not None and len(targets) != len(predictions)):
        raise ValueError("评价要求非空且一一配对的预测")
    if recipe in {"ari", "nmi"}:
        from sklearn.metrics import adjusted_rand_score, normalized_mutual_info_score

        metric = adjusted_rand_score if recipe == "ari" else normalized_mutual_info_score
        return float(metric(targets, predictions))
    pairs = list(zip(targets, predictions)) if targets is not None else [(None, pred) for pred in predictions]
    if recipe in {"accuracy", "exact_match"}:
        return fmean(target == pred for target, pred in pairs)
    if recipe in {"class_precision", "class_recall", "confusion_formula"}:
        if type(positive_label) is not int or positive_label < 0:
            raise ValueError(f"{recipe} 必须指定 positive_label")
        actual_positive = sum(target == positive_label for target, _ in pairs)
        predicted_positive = sum(pred == positive_label for _, pred in pairs)
        true_positive = sum(target == positive_label and pred == positive_label for target, pred in pairs)
        if recipe == "confusion_formula":
            counts = {"tp": true_positive, "fp": predicted_positive - true_positive,
                      "fn": actual_positive - true_positive,
                      "tn": len(pairs) - predicted_positive - actual_positive + true_positive}
            code = formula_code(formula, counts)
            return float(eval(code, FORMULA_GLOBALS, counts))
        denominator = predicted_positive if recipe == "class_precision" else actual_positive
        return true_positive / denominator if denominator else 0.0
    if recipe in {"mae", "rmse"}:
        errors = [abs(float(target) - float(pred)) for target, pred in pairs]
        return fmean(errors) if recipe == "mae" else math.sqrt(fmean(value * value for value in errors))
    if recipe == "mean_formula":
        code = formula_code(formula)
        if targets is None and "target" in code.co_names:
            raise ValueError("指标公式使用 target 时，预期样例必须提供 targets")
        values = [eval(code, FORMULA_GLOBALS, {"pred": float(pred), **({"target": float(target)} if target is not None else {})})
                  for target, pred in pairs]
        return fmean(values)
    if recipe not in {"balanced_accuracy", "macro_f1"}:
        raise ValueError("未知评价指标")
    actual = Counter(targets)
    predicted = Counter(predictions)
    matches = Counter(target for target, pred in pairs if target == pred)
    if recipe == "balanced_accuracy":
        return fmean(matches[label] / count for label, count in actual.items())
    return fmean(2 * matches[label] / (actual[label] + predicted[label]) for label in actual.keys() | predicted.keys())


def supported_recipes(task_type, *, has_targets=True):
    """返回当前任务类型与标签条件允许的指标配方，供 Planner 与评价器共用。"""
    return {
        "classification": {"accuracy", "exact_match", "macro_f1", "balanced_accuracy", "class_precision",
                           "class_recall", "mean_formula", "confusion_formula",
                           "selection_stability_jaccard"} | PROBABILITY_METRICS | AUDIT_METRICS,
        "regression": {"mae", "rmse", "mean_formula", "exact_match"},
        "structured": {"exact_match"},
        "clustering": CLUSTER_RECIPES if has_targets else {"silhouette"},
    }[task_type]


def validate_metrics(definitions, task_type, *, has_targets=True, distance="euclidean"):
    """核对指标与数据契约及冻结的预期样例，返回运行时合法分数范围。"""
    compatible = supported_recipes(task_type, has_targets=has_targets)
    ranges = {}
    for name, definition in definitions.items():
        recipe = definition["recipe"]
        canonical = CLUSTER_ALIASES.get(name, name)
        if canonical in DIRECTIONS and canonical != recipe:
            raise ValueError(f"已知指标 {name} 必须使用同名计算配方")
        built_in = DIRECTIONS.get(recipe)
        if recipe not in compatible:
            raise ValueError(f"指标 {name} 与实验类型或方向不匹配")
        if built_in and definition["direction"] != built_in:
            raise ValueError(f"指标 {name} 与实验类型或方向不匹配")
        if recipe in {"class_precision", "class_recall"} and "positive_label" not in definition:
            raise ValueError(f"指标 {name} 必须指定 positive_label")
        if type(definition.get("bins", 10)) is not int or not 1 <= definition.get("bins", 10) <= 100:
            raise ValueError("ECE 等宽分箱数须为 1 至 100")
        if recipe == "confusion_formula":
            if type(definition.get("positive_label")) is not int or not definition.get("paper_id"):
                raise ValueError("论文公式须指定编码后的正类和定义来源 paper_id")
            if len({check["expected"] for check in definition.get("checks", [])}) < 2:
                raise ValueError("论文公式需要至少两个预期值不同的样例")
        if recipe.endswith("_formula") and len(definition.get("checks", [])) < 2:
            raise ValueError("自定义指标至少需要两组预期样例")
        checks = metric_fixtures(recipe, task_type, definition.get("positive_label"))
        if not built_in:
            checks = [*checks, *definition.get("checks", [])]
        for check in checks:
            value = score(recipe, check.get("targets"), check.get("predictions"), definition.get("formula"),
                          positive_label=definition.get("positive_label"),
                          features=check.get("features"), distance=distance, probabilities=check.get("probabilities"),
                          bins=definition.get("bins", 10), pseudo_label_audit=check.get("pseudo_label_audit"),
                          selection_sets=check.get("selection_sets"))
            if not math.isfinite(value) or ("expected" in check
                    and not math.isclose(value, check["expected"], rel_tol=1e-9, abs_tol=1e-9)):
                raise ValueError(f"指标 {name} 未通过预期样例")
        lower = -1 if recipe in {"ari", "silhouette"} else 0
        ranges[name] = [lower, 1] if built_in == "maximize" else [0, None] if built_in else [None, None]
        if recipe in {"ece", "brier_score"}:
            ranges[name] = [0, 2 if recipe == "brier_score" else 1]
    return ranges


def metric_fixtures(recipe, task_type, positive_label=None):
    """生成固定的已知指标验算样例，以及论文公式的独立边界输入。"""
    labels = {"targets": [0, 0, 0, 1], "predictions": [0, 0, 1, 1]}
    expected = {"accuracy": .75, "macro_f1": (4 / 5 + 2 / 3) / 2,
                "balanced_accuracy": (2 / 3 + 1) / 2}
    if recipe in expected:
        return [{**labels, "expected": expected[recipe]}]
    if recipe == "exact_match":
        return [{"targets": ["a", "b"], "predictions": ["a", "a"], "expected": .5}]
    if recipe in {"mae", "rmse", "mean_formula"} and task_type != "classification":
        sample = {"targets": [1, 3], "predictions": [1, 1]}
        return ([sample, {"targets": [-1, 0, 2], "predictions": [0, 0, 0]}]
                if recipe == "mean_formula" else
                [{**sample, "expected": 1 if recipe == "mae" else math.sqrt(2)}])
    if recipe in {"class_precision", "class_recall", "confusion_formula"}:
        other = positive_label + 1
        sample = {"targets": [positive_label, positive_label, other], "predictions": [positive_label, other, other]}
        if recipe == "confusion_formula":
            return [sample, {"targets": [positive_label, other], "predictions": [other, other]}]
        return [{**sample, "expected": 1 if recipe == "class_precision" else .5}]
    if recipe in PROBABILITY_METRICS:
        sample = {"targets": [0, 1], "predictions": [0, 1], "probabilities": [[.75, .25], [.25, .75]]}
        return ([sample, {"targets": [1], "predictions": [0], "probabilities": [[.5, .5]]}]
                if recipe == "probability_formula" else
                [{**sample, "expected": .125 if recipe == "brier_score" else .25}])
    if recipe in AUDIT_METRICS:
        sample = {"pseudo_label_audit": {"pool_size": 4, "targets": [0, 1], "predictions": [1, 1]}}
        return ([sample, {"pseudo_label_audit": {"pool_size": 4, "targets": [], "predictions": []}}]
                if recipe == "audit_formula" else [{**sample, "expected": .5}])
    if recipe == "selection_stability_jaccard":
        return [{"selection_sets": [["a"], ["a", "b"], ["b"]], "expected": 1 / 3}]
    if recipe in {"ari", "nmi"}:
        return [{"targets": [0, 0, 1, 1], "predictions": [1, 1, 0, 0], "expected": 1.0}]
    if recipe == "silhouette":
        return [{"features": [[0], [0], [2], [2]], "predictions": [0, 0, 1, 1], "expected": 1.0}]
    return [labels, {"targets": [1, 0], "predictions": [0, 0]}]


class GeneratedEvaluator:
    """使用控制器锁定的指标及标签，不依赖训练代码。"""

    def __init__(self, payload):
        """载入 Supervisor 封存的预测、目标与指标定义。"""
        self.candidate_id = payload["candidate_id"]
        self.targets, self.predictions = payload["targets"], payload["predictions"]
        self.features = payload.get("features")
        self.distance = payload.get("distance", "euclidean")
        self.definitions = payload["metric_definitions"]
        self.probabilities = payload.get("probabilities")
        self.audit = payload.get("pseudo_label_audit")
        self.selection_sets = payload.get("selection_sets")
        self.supported_metrics = tuple(self.definitions)

    def score(self, metric):
        """计算单个注册指标并拒绝非有限成绩。"""
        definition = self.definitions[metric]
        value = score(definition["recipe"], self.targets, self.predictions, definition.get("formula"),
                      positive_label=definition.get("positive_label"),
                      features=self.features, distance=self.distance, probabilities=self.probabilities,
                      bins=definition.get("bins", 10), pseudo_label_audit=self.audit,
                      selection_sets=self.selection_sets)
        if not math.isfinite(value):
            raise ValueError("指标输出必须是有限数值")
        return value


def create_evaluator(path: Path):
    """由现有 Supervisor Gateway 调用，返回独立评价插件。"""
    return GeneratedEvaluator(json.loads(path.read_text(encoding="utf-8")))
