"""在 Worker 子进程中载入生成源码，并将预测写回固定交付路径。"""
import importlib.util
import json
from pathlib import Path
import sys


def main():
    """执行一组训练。仅把训练行、留出输入、种子和已准备的资产交给代码。"""
    folder = Path(sys.argv[1])
    data = json.loads((folder / "training_data.json").read_text(encoding="utf-8"))
    spec = json.loads((folder / "experiment_spec.json").read_text(encoding="utf-8"))
    module_spec = importlib.util.spec_from_file_location("worker_experiment", folder / "generated_experiment.py")
    module = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(module)
    assets = {name: str(folder.parent.parent / "resources" / relative)
              for name, relative in data["assets"].items()}
    predictions = list(module.predict(data["training_rows"], data["evaluation_features"], spec["seed"], assets))
    if len(predictions) != len(data["evaluation_ids"]):
        raise ValueError("predict 必须逐行返回预测，数量与留出输入相同")
    (folder / "predictions.json").write_text(
        json.dumps({"sample_ids": data["evaluation_ids"], "predictions": predictions}, allow_nan=False),
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
