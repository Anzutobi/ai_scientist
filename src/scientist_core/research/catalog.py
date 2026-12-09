"""可扩展的数据集、Executor、Evaluator 与模型族注册表。"""
from __future__ import annotations

from typing import Any, Dict, Tuple

from .backends import ExecutionBackend


MODEL_CONFIGS: Dict[str, Dict[str, Any]] = {
    "classification.knn": {"task_type": "classification", "estimator": "KNeighborsClassifier",
                           "params": {"n_neighbors": 5, "weights": "uniform", "metric": "minkowski",
                                      "p": 2, "n_jobs": 1}},
    "classification.scaled_knn": {"task_type": "classification", "estimator": "KNeighborsClassifier",
                                   "standardize": True,
                                   "params": {"n_neighbors": 5, "weights": "uniform", "metric": "minkowski",
                                              "p": 2, "n_jobs": 1}},
    "classification.logistic": {"task_type": "classification", "estimator": "LogisticRegression",
                                 "params": {"C": 1.0, "max_iter": 1000, "random_state": 42}},
    "classification.scaled_logistic": {"task_type": "classification", "estimator": "LogisticRegression",
                                       "standardize": True,
                                       "params": {"C": 1.0, "max_iter": 1000, "random_state": 42}},
    "classification.decision_tree": {"task_type": "classification", "estimator": "DecisionTreeClassifier",
                                     "params": {"max_depth": 5, "min_samples_leaf": 2, "random_state": 42}},
    "classification.random_forest": {"task_type": "classification", "estimator": "RandomForestClassifier",
                                     "params": {"n_estimators": 50, "max_depth": None, "n_jobs": 1,
                                                "random_state": 42}},
    "classification.svc": {"task_type": "classification", "estimator": "SVC", "standardize": True,
                           "params": {"C": 1.0, "kernel": "rbf"}},
    "classification.mlp": {"task_type": "classification", "estimator": "MLPClassifier", "standardize": True,
                           "params": {"hidden_layer_sizes": [32], "alpha": 0.001,
                                      "max_iter": 500, "random_state": 42}},
    "regression.ridge": {"task_type": "regression", "estimator": "Ridge", "params": {"alpha": 1.0}},
    "regression.scaled_ridge": {"task_type": "regression", "estimator": "Ridge", "standardize": True,
                                "params": {"alpha": 1.0}},
    "regression.decision_tree": {"task_type": "regression", "estimator": "DecisionTreeRegressor",
                                 "params": {"max_depth": 5, "min_samples_leaf": 2, "random_state": 42}},
    "regression.random_forest": {"task_type": "regression", "estimator": "RandomForestRegressor",
                                 "params": {"n_estimators": 50, "max_depth": None, "n_jobs": 1,
                                            "random_state": 42}},
    "regression.knn": {"task_type": "regression", "estimator": "KNeighborsRegressor", "standardize": True,
                       "params": {"n_neighbors": 5, "weights": "distance", "n_jobs": 1}},
    "regression.mlp": {"task_type": "regression", "estimator": "MLPRegressor", "standardize": True,
                       "params": {"hidden_layer_sizes": [32], "alpha": 0.001,
                                  "max_iter": 500, "random_state": 42}},
}

CLASSIFICATION_METHODS = tuple(key for key, value in MODEL_CONFIGS.items()
                                if value["task_type"] == "classification")
REGRESSION_METHODS = tuple(key for key, value in MODEL_CONFIGS.items()
                           if value["task_type"] == "regression")

# Existing tests and the first CPU smoke task retain their original aliases.
DATASET = "sklearn.iris"
BASELINE = "knn.raw"
EVALUATOR = "builtin.classification.v1"
METRICS = ("accuracy", "macro_f1", "balanced_accuracy")
METHODS = ("knn.standardized", "knn.distance_weighted", "knn.standardized_distance")
METHOD_ALIASES = {
    "knn.raw": ("classification", "KNeighborsClassifier", False,
                {"n_neighbors": 5, "weights": "uniform", "metric": "minkowski", "p": 2, "n_jobs": 1}),
    "knn.standardized": ("classification", "KNeighborsClassifier", True,
                         {"n_neighbors": 5, "weights": "uniform", "metric": "minkowski", "p": 2, "n_jobs": 1}),
    "knn.distance_weighted": ("classification", "KNeighborsClassifier", False,
                              {"n_neighbors": 5, "weights": "distance", "metric": "minkowski", "p": 2, "n_jobs": 1}),
    "knn.standardized_distance": ("classification", "KNeighborsClassifier", True,
                                  {"n_neighbors": 5, "weights": "distance", "metric": "minkowski", "p": 2,
                                   "n_jobs": 1}),
}
DATASET_LOADERS = {
    "sklearn.iris": "load_iris", "sklearn.wine": "load_wine",
    "sklearn.breast_cancer": "load_breast_cancer",
    "sklearn.digits": "load_digits", "sklearn.diabetes": "load_diabetes",
}


def model_config(method_ref: str) -> dict:
    """读取方法及旧版别名的模型定义。"""
    config = MODEL_CONFIGS.get(method_ref)
    if config is None and method_ref in METHOD_ALIASES:
        task_type, estimator, standardized, params = METHOD_ALIASES[method_ref]
        config = {"task_type": task_type, "estimator": estimator,
                  "standardize": standardized, "params": params}
    if config is None:
        raise ValueError(f"Model family is not registered: {method_ref}")
    return {**config, "standardize": bool(config.get("standardize"))}


def build_method_source(method_ref: str) -> str:
    """将登记方法序列化为默认构造表达式。"""
    config = model_config(method_ref)
    params = dict(config["params"])
    arguments = ", ".join(f"{key}={value!r}" for key, value in params.items())
    expression = f"{config['estimator']}({arguments})"
    if config.get("standardize"):
        expression = f"make_pipeline(StandardScaler(), {expression})"
    return f"model = {expression}"


def load_dataset(dataset_ref: str):
    """从 sklearn 自带数据加载器读取特征和目标，不从网络下载数据。"""
    from sklearn.datasets import load_breast_cancer, load_diabetes, load_digits, load_iris, load_wine

    loaders = {function.__name__: function for function in
               (load_iris, load_wine, load_breast_cancer, load_digits, load_diabetes)}
    loader_name = DATASET_LOADERS.get(dataset_ref)
    loader = loaders.get(loader_name)
    if loader is None:
        raise ValueError(f"Dataset is not registered: {dataset_ref}")
    return loader(return_X_y=True)


def _dataset(executor_id: str, dataset_ref: str, name: str, task_type: str,
             baseline_ref: str, method_refs: Tuple[str, ...], size_bytes: int) -> dict:
    """声明数据集、任务类型、可信评价器、指标和 Executor 实现。"""
    is_classification = task_type == "classification"
    metrics = ("accuracy", "macro_f1", "balanced_accuracy") if is_classification else ("mae", "rmse")
    direction = "maximize" if is_classification else "minimize"
    return {
        "executor_id": executor_id, "dataset_ref": dataset_ref, "dataset_name": name,
        "task_type": task_type, "split_ref": "paired-holdout-v1", "baseline_ref": baseline_ref,
        "method_refs": [method for method in method_refs if method != baseline_ref],
        "evaluator_ref": EVALUATOR if is_classification else "builtin.regression.v1",
        "metrics": list(metrics),
        "metric_directions": {metric: direction for metric in metrics},
        "backend_id": ExecutionBackend.REGISTERED_SKLEARN.value,
        "scope": f"sklearn 内置表格 {task_type} 任务",
        "minimum_wall_seconds": 5, "dataset_bytes": size_bytes,
    }


CATALOG = (
    _dataset("sklearn.iris.v1", "sklearn.iris", "Iris", "classification", "classification.knn",
             CLASSIFICATION_METHODS, 6_000),
    _dataset("sklearn.wine.v1", "sklearn.wine", "Wine", "classification", "classification.logistic",
             CLASSIFICATION_METHODS, 15_000),
    _dataset("sklearn.breast_cancer.v1", "sklearn.breast_cancer", "Breast Cancer Wisconsin",
             "classification", "classification.logistic", CLASSIFICATION_METHODS, 58_000),
    _dataset("sklearn.digits.v1", "sklearn.digits", "Digits", "classification",
             "classification.logistic", CLASSIFICATION_METHODS, 1_200_000),
    _dataset("sklearn.diabetes.v1", "sklearn.diabetes", "Diabetes", "regression",
             "regression.ridge", REGRESSION_METHODS, 40_000),
)


def experiment_entry(executor_id: str) -> dict | None:
    """查找登记任务，兼容首轮 Iris/KNN 的已有计划。"""
    if executor_id == "iris_knn":
        return {**CATALOG[0], "executor_id": executor_id, "split_ref": "stratified-holdout-v1",
                "baseline_ref": BASELINE, "method_refs": list(METHODS)}
    return next((entry for entry in CATALOG if entry["executor_id"] == executor_id), None)
