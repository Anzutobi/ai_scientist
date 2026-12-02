"""Worker 根据冻结方案生成模型构造源码，训练器使用登记模板执行。"""
from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Callable

from ..contracts.loader import sha256_file, write_json_atomic
from .catalog import BASELINE, METHODS

PROMPT = """你是实验 Worker。为已冻结的基线和候选生成两条 Python 模型构造语句。
返回 JSON，恰含 baseline、candidate 两个字符串。每条形如
model = KNeighborsClassifier(n_neighbors=5, weights="uniform", n_jobs=1)
方法名有 standardized 时使用 make_pipeline(StandardScaler(), 上述构造调用)。
方法名有 distance 时 weights 用 distance，否则用 uniform。
不得添加任何其他语句、参数或修改实验数据。"""


def recipe(method: str) -> dict:
    """把登记方法映射为唯一允许的训练参数。"""
    if method not in (BASELINE, *METHODS):
        raise ValueError("实验方法未登记")
    return {"method": method, "standardize": "standardized" in method,
            "weights": "distance" if "distance" in method else "uniform", "neighbors": 5}


def source_for(method: str) -> str:
    """构造与训练模板等价的源码，供静态比对与无模型测试使用。"""
    config = recipe(method)
    call = f"KNeighborsClassifier(n_neighbors=5, weights={config['weights']!r}, n_jobs=1)"
    return "model = " + (f"make_pipeline(StandardScaler(), {call})" if config["standardize"] else call)


def prepare_implementation(directory: Path, spec: dict, chat: Callable | None = None) -> None:
    """校验两组源码的 AST，存档后向训练器交付已登记的实现参数。"""
    methods = {"baseline": spec["baseline_ref"], "candidate": spec["method_ref"]}
    expected = {arm: source_for(method) for arm, method in methods.items()}
    sources = expected if chat is None else chat([
        {"role": "system", "content": PROMPT},
        {"role": "user", "content": json.dumps({
            "baseline_method": methods["baseline"], "candidate_method": methods["candidate"],
        })},
    ])
    if not isinstance(sources, dict) or sources.keys() != expected.keys():
        raise ValueError("Worker 生成的实现与冻结方案不一致")
    try:
        arms = {arm: compile_source(sources[arm], method) for arm, method in methods.items()}
    except (SyntaxError, ValueError) as exc:
        raise ValueError("Worker 生成的实现与冻结方案不一致") from exc
    code = directory / "code"
    code.mkdir(exist_ok=True)
    source_hashes = {}
    for arm, source in sources.items():
        path = code / f"worker_{arm}.py"
        path.write_text(source.strip() + "\n", encoding="utf-8")
        source_hashes[arm] = sha256_file(path)
    write_json_atomic(directory / "worker_implementation.json", {
        "provider": "model" if chat is not None else "registered_template",
        "arms": arms,
        "source_hashes": source_hashes,
    })


def compile_source(source: str, method: str) -> dict:
    """从登记的构造表达式读取参数，不求值模型生成的 Python。"""
    if not isinstance(source, str) or len(source) > 1024:
        raise ValueError("Worker 源码超出契约")
    tree = ast.parse(source.strip())
    if ast.dump(tree) != ast.dump(ast.parse(source_for(method))):
        raise ValueError("Worker 源码与预注册方法不等价")
    call = tree.body[0].value
    standardize = call.func.id == "make_pipeline"
    classifier = call.args[1] if standardize else call
    params = {item.arg: ast.literal_eval(item.value) for item in classifier.keywords}
    return {"method": method, "standardize": standardize,
            "weights": params["weights"], "neighbors": params["n_neighbors"]}


def build_model(source: str, method: str):
    """只实例化经 method_ref 核验的 KNN/Scaler/Pipeline 表达式。"""
    from sklearn.neighbors import KNeighborsClassifier
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler

    config = compile_source(source, method)
    classifier = KNeighborsClassifier(
        n_neighbors=config["neighbors"], weights=config["weights"], n_jobs=1,
    )
    return make_pipeline(StandardScaler(), classifier) if config["standardize"] else classifier
