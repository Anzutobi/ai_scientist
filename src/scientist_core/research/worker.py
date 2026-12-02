"""从登记数据适配器提供的训练数据训练 Worker 生成的受限 sklearn 模型。"""
from __future__ import annotations

import argparse
from importlib.metadata import version
from pathlib import Path
import platform
import time

from ..contracts.loader import read_json, sha256_file, write_json_atomic
from .catalog import model_config
from .worker_agent import build_model


def train_cell(root: Path) -> None:
    """执行结构化模型构造代码并保存与 evaluation label 分离的预测结果。"""
    import numpy as np

    spec = read_json(root / "experiment_spec.json")
    data = read_json(root / "training_data.json")
    task_type = spec.get("task_type", model_config(spec["method_ref"])["task_type"])
    features = np.asarray(data["training_features"], dtype=float)
    targets = np.asarray(data.get("training_targets", data.get("training_labels")))
    evaluation_features = np.asarray(data["evaluation_features"], dtype=float)
    if targets.ndim != 1 or not len(targets):
        raise ValueError("train partition must contain samples")
    model = build_model(
        (root / "generated_experiment.py").read_text(encoding="utf-8"),
        spec["method_ref"], task_type, spec["seed"],
    )
    start = time.monotonic()
    model.fit(features, targets)
    predictions = model.predict(evaluation_features).tolist()
    if task_type == "classification":
        predictions = [int(value) for value in predictions]
    else:
        predictions = [float(value) for value in predictions]
    prediction_path = root / "predictions.json"
    write_json_atomic(root / "predictions.json", {
        "sample_ids": data["evaluation_ids"], "predictions": predictions,
    })
    write_json_atomic(root / "training.json", {
        "method": spec["method_ref"], "seed": spec["seed"],
        "split": spec["experiment_kind"], "dataset_sha256": data["dataset_sha256"],
        "split_sha256": data["split_sha256"],
        "prediction_sha256": sha256_file(prediction_path),
        "worker_sha256": sha256_file(Path(__file__)),
        "worker_code_sha256": sha256_file(root / "generated_experiment.py"),
        "seconds": time.monotonic() - start, "python": platform.python_version(),
        "scikit_learn": version("scikit-learn"),
    })


def main() -> None:
    """由限时子进程执行单个登记的训练单元。"""
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    train_cell(args.directory)


if __name__ == "__main__":
    main()
