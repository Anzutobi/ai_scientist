"""Worker 从问题、登记数据集与可执行方法中提出受限的 sklearn 实现。"""
from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Callable

from ..contracts.loader import sha256_file, write_json_atomic
from .backends import ExecutionBackend
from .catalog import build_method_source, model_config
from .protocol_management import ProtocolChangeRequested

PARAMETER_OPTIONS = {
    "KNeighborsClassifier": {"n_neighbors": (3, 5, 7, 9), "weights": ("uniform", "distance")},
    "KNeighborsRegressor": {"n_neighbors": (3, 5, 7, 9), "weights": ("uniform", "distance")},
    "LogisticRegression": {"C": (0.1, 1.0, 10.0)},
    "Ridge": {"alpha": (0.1, 1.0, 10.0)},
    "DecisionTreeClassifier": {"max_depth": (3, 5, 10), "min_samples_leaf": (1, 2, 4)},
    "DecisionTreeRegressor": {"max_depth": (3, 5, 10), "min_samples_leaf": (1, 2, 4)},
    "RandomForestClassifier": {"n_estimators": (50, 100), "max_depth": (None, 5, 10)},
    "RandomForestRegressor": {"n_estimators": (50, 100), "max_depth": (None, 5, 10)},
    "SVC": {"C": (0.1, 1.0, 10.0), "kernel": ("linear", "rbf")},
    "MLPClassifier": {"hidden_layer_sizes": ([16], [32], [32, 16]), "alpha": (0.0001, 0.001)},
    "MLPRegressor": {"hidden_layer_sizes": ([16], [32], [32, 16]), "alpha": (0.0001, 0.001)},
}


PROMPT = """你是科学实验 Worker。根据研究问题、冻结假设、数据集说明和 method_ref，生成 baseline 与 candidate 两组 sklearn 模型构造代码。
输出两个 Python 单赋值语句，变量必须名为 model。若绑定协议确实无法执行，可只返回
{"protocol_change":{"reason":"具体原因","field_path":"resource_budget.max_wall_seconds","proposed_value":240}}。
允许直接构造 ExperimentSpec 已指定的 estimator，或使用
make_pipeline(StandardScaler(), estimator)。沿用 baseline_template 的基线参数，候选参数只能从 candidate_parameter_options 中选择。
模型族必须与 method_ref 中的模型族、任务类型和是否标准化一致。
代码不得 import、访问文件/网络、生成函数或循环、修改数据拆分、指标、模型方法 ID 或评价器。
只返回 JSON：{"baseline": "model = ...", "candidate": "model = ..."}。
"""


class WorkerError(ValueError):
    """Worker 实现代码不符合登记模型及参数范围。"""


def source_for(method_ref: str) -> str:
    """生成登记方法的默认 Python 模型构造代码。"""
    return build_method_source(method_ref)


def parameter_options(method_ref: str) -> dict:
    """返回候选模型允许调整的参数，未列出的参数使用登记值。"""
    if method_ref.startswith("knn."):
        return {}
    return PARAMETER_OPTIONS.get(model_config(method_ref)["estimator"], {})


def _preprocessing_only(baseline: dict, candidate: dict) -> bool:
    """判断是否仅对比标准化，供清单审核与 Worker 使用同一组参数约束。"""
    return (baseline["estimator"] == candidate["estimator"] and baseline["params"] == candidate["params"]
            and baseline["standardize"] != candidate["standardize"])


def check_registered_parameters(spec: dict, role: str, declared: dict) -> None:
    """在冻结和实现时核对明确指定的参数与 Worker 实际支持的选择。"""
    baseline = model_config(spec["baseline_ref"])
    candidate = model_config(spec["method_ref"])
    config = baseline if role == "baseline" else candidate
    method = spec["baseline_ref"] if role == "baseline" else spec["method_ref"]
    params = _validate_parameters(method, config, declared)
    if (role == "baseline" or _preprocessing_only(baseline, candidate)) and params != config["params"]:
        raise WorkerError("登记的基线或仅比较标准化的方案要求固定模型参数")
    if "random_state" in declared and any(seed != declared["random_state"] for seed in spec["seeds"]):
        raise WorkerError("模型随机种子由每次配对实验的 seed 指定")


def prepare_implementation(directory: Path, spec: dict, chat: Callable | None = None,
                           frozen_sources: dict[str, str] | None = None, *, locked_parameters: dict | None = None) -> None:
    """生成并解析两组源码，在写入前核对已审科学协议锁定的参数。"""
    refs = {"baseline": spec["baseline_ref"], "candidate": spec["method_ref"]}
    locked_parameters = locked_parameters or {}
    for arm, parameters in locked_parameters.items():
        check_registered_parameters(spec, arm, parameters)
    sources = {arm: build_method_source(ref, locked_parameters.get(arm)) for arm, ref in refs.items()}
    task_type = spec.get("task_type", model_config(refs["baseline"])["task_type"])
    baseline, candidate = (model_config(refs[arm]) for arm in ("baseline", "candidate"))
    preprocessing_only = _preprocessing_only(baseline, candidate)
    provider = "registered_template"
    if frozen_sources is not None:
        sources = frozen_sources
        provider = "pilot_snapshot"
    elif chat is not None:
        response = chat([
            {"role": "system", "content": PROMPT},
            {"role": "user", "content": json.dumps({
                "experiment": spec,
                "task_type": task_type,
                "baseline_method": refs["baseline"], "candidate_method": refs["candidate"],
                "baseline_ref": refs["baseline"], "baseline_template": sources["baseline"],
                "method_ref": refs["candidate"], "candidate_template": sources["candidate"],
                "candidate_parameter_options": {} if preprocessing_only else {
                    k: v for k, v in parameter_options(refs["candidate"]).items()
                    if k not in locked_parameters.get("candidate", {})},
                "locked_parameters": locked_parameters,
            }, ensure_ascii=False)},
        ])
        change = response.get("protocol_change") if isinstance(response, dict) else None
        if (spec.get("protocol_binding") and isinstance(change, dict)
                and isinstance(change.get("reason"), str) and change["reason"].strip()
                and isinstance(change.get("field_path"), str) and change["field_path"].strip()
                and "proposed_value" in change):
            raise ProtocolChangeRequested({
                "reason": change["reason"][:600], "field_path": change["field_path"],
                "proposed_value": change["proposed_value"], "requested_by": "worker",
            })
        if not isinstance(response, dict) or set(response) != set(refs):
            raise WorkerError("Worker must return baseline and candidate code")
        sources = response
        provider = "model"

    compiled = {arm: compile_source(sources[arm], ref, task_type) for arm, ref in refs.items()}
    for arm, parameters in locked_parameters.items():
        if any(compiled[arm]["params"].get(key) != value for key, value in parameters.items()):
            raise WorkerError(f"{arm} 的实现改变了科学协议锁定的参数")
    if compiled["baseline"]["params"] != baseline["params"]:
        raise WorkerError("Worker 改动了登记基线")
    if preprocessing_only and compiled["candidate"]["params"] != baseline["params"]:
        raise WorkerError("仅比较标准化时，两组模型参数必须一致")
    implementation_dir = directory / "code"
    implementation_dir.mkdir(parents=True, exist_ok=True)
    arms = {}
    for arm, method_ref in refs.items():
        path = implementation_dir / f"worker_{arm}.py"
        path.write_text(sources[arm].rstrip() + "\n", encoding="utf-8")
        source_hash = sha256_file(path)
        arms[arm] = {
            "method_ref": method_ref,
            "method_id": method_ref,
            "implementation_ref": source_hash,
            "source": path.relative_to(directory).as_posix(),
            "sha256": source_hash,
            "parameters": compiled[arm],
        }
    write_json_atomic(directory / "worker_implementation.json", {
        "provider": provider, "backend_id": ExecutionBackend.REGISTERED_SKLEARN.value, "arms": arms,
        "source_hashes": {arm: value["sha256"] for arm, value in arms.items()},
    })


def compile_source(source: str, method_ref: str, task_type: str) -> dict:
    """解析 Worker 提交的单条赋值语句，并验证登记模型族和安全参数。"""
    config = model_config(method_ref)
    if config["task_type"] != task_type:
        raise WorkerError("Estimator task type differs from the registered dataset")
    if not isinstance(source, str) or not source.strip() or len(source.encode("utf-8")) > 4096:
        raise WorkerError("Worker model source is empty or exceeds 4 KB")
    try:
        tree = ast.parse(source, mode="exec")
    except SyntaxError as exc:
        raise WorkerError("Worker model source must be valid Python") from exc
    if (len(tree.body) != 1 or not isinstance(tree.body[0], ast.Assign)
            or len(tree.body[0].targets) != 1
            or not isinstance(tree.body[0].targets[0], ast.Name)
            or tree.body[0].targets[0].id != "model"):
        raise WorkerError("Worker model source must contain one assignment to model")

    expression = tree.body[0].value
    scaled = False
    if isinstance(expression, ast.Call) and isinstance(expression.func, ast.Name) \
            and expression.func.id == "make_pipeline":
        if len(expression.args) != 2 or expression.keywords:
            raise WorkerError("make_pipeline must contain one scaler and one estimator")
        scaler, expression = expression.args
        if (not isinstance(scaler, ast.Call) or not isinstance(scaler.func, ast.Name)
                or scaler.func.id != "StandardScaler" or scaler.args or scaler.keywords):
            raise WorkerError("Only registered StandardScaler() is allowed in this pipeline")
        scaled = True
    if scaled != config["standardize"]:
        raise WorkerError("Worker changed the standardized preprocessing hypothesis")
    if (not isinstance(expression, ast.Call) or not isinstance(expression.func, ast.Name)
            or expression.func.id != config["estimator"] or expression.args):
        raise WorkerError("Worker selected an estimator outside the registered method family")
    params = {}
    for keyword in expression.keywords:
        if keyword.arg is None or keyword.arg in params:
            raise WorkerError("Worker estimator parameters must have unique names")
        try:
            params[keyword.arg] = ast.literal_eval(keyword.value)
        except (ValueError, TypeError) as exc:
            raise WorkerError("Estimator parameters must be primitive constants") from exc
    if any(type(value) not in (int, float, str, bool, type(None), list, tuple) for value in params.values()):
        raise WorkerError("Estimator parameter type is not allowed")
    params = _validate_parameters(method_ref, config, params)
    return {"task_type": task_type, "estimator": config["estimator"],
            "standardize": scaled, "params": params}


def _validate_parameters(method_ref: str, config: dict, proposed: dict) -> dict:
    """把结构化模型参数限制在登记的微型实验搜索空间中。"""
    defaults = dict(config["params"])
    if set(proposed) - set(defaults):
        raise WorkerError("Worker proposed an unregistered model parameter")
    options = parameter_options(method_ref)
    params = {**defaults, **proposed}
    for name, value in params.items():
        default = defaults[name]
        allowed = (int, float) if type(default) is float else (type(default),)
        if default is None:
            allowed = (int, type(None))
        if name == "hidden_layer_sizes":
            allowed = (list, tuple)
        if type(value) not in allowed or (name == "hidden_layer_sizes" and
                                          any(type(size) is not int for size in value)):
            raise WorkerError(f"不支持的模型参数类型：{name}")
        params[name] = list(value) if name == "hidden_layer_sizes" else value
        if params[name] not in options.get(name, (default,)):
            raise WorkerError(f"模型参数超出登记范围：{name}")
    return params


def build_model(source: str, method_ref: str, task_type: str, seed: int):
    """用已登记的 Python 构造器实例化解析结果，配对使用实验种子。"""
    from sklearn import ensemble, linear_model, neighbors, neural_network, svm, tree
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler

    config = compile_source(source, method_ref, task_type)
    constructors = {cls.__name__: cls for cls in (
        ensemble.RandomForestClassifier, ensemble.RandomForestRegressor,
        linear_model.LogisticRegression, linear_model.Ridge,
        neighbors.KNeighborsClassifier, neighbors.KNeighborsRegressor,
        neural_network.MLPClassifier, neural_network.MLPRegressor,
        svm.SVC, tree.DecisionTreeClassifier, tree.DecisionTreeRegressor,
    )}
    params = config["params"]
    if "random_state" in params:
        params["random_state"] = seed
    model = constructors[config["estimator"]](**params)
    return make_pipeline(StandardScaler(), model) if config["standardize"] else model
