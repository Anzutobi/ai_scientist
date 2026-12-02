"""固定 CPU 实验入口，仅接收训练数据和已登记的方法配置。"""
from __future__ import annotations

import argparse
from importlib.metadata import version
from pathlib import Path
import platform
import time

from ..contracts.loader import read_json, sha256_file, write_json_atomic
from .worker_agent import build_model


def train_cell(root: Path) -> None:
    """根据仅含训练标签与评估特征的任务文件训练 KNN 并写预测。"""
    import numpy as np

    spec = read_json(root / "experiment_spec.json")
    data = read_json(root / "training_data.json")
    method = spec["method_ref"]
    if len(data["training_labels"]) < 5:
        raise ValueError("训练样本不足以满足已登记的最小邻居数")
    start = time.monotonic()
    features = np.asarray(data["training_features"], dtype=float)
    labels = np.asarray(data["training_labels"], dtype=int)
    evaluation_features = np.asarray(data["evaluation_features"], dtype=float)
    model = build_model((root / "generated_experiment.py").read_text(encoding="utf-8"), method)
    model.fit(features, labels)
    predictions = model.predict(evaluation_features).tolist()
    prediction_path = root / "predictions.json"
    write_json_atomic(prediction_path, {
        "sample_ids": data["evaluation_ids"], "predictions": predictions,
    })
    write_json_atomic(root / "training.json", {
        "method": method, "seed": spec["seed"], "split": spec["experiment_kind"],
        "dataset_sha256": data["dataset_sha256"], "split_sha256": data["split_sha256"],
        "prediction_sha256": sha256_file(prediction_path),
        "worker_sha256": sha256_file(Path(__file__)),
        "worker_code_sha256": sha256_file(root / "generated_experiment.py"),
        "seconds": time.monotonic() - start, "python": platform.python_version(),
        "scikit_learn": version("scikit-learn"),
    })


def main() -> None:
    """由时限子进程执行单个配对实验 cell。"""
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    train_cell(args.directory)


if __name__ == "__main__":
    main()
