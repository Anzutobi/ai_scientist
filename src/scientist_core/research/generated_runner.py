"""在 Worker 子进程中载入生成源码，并将预测写回固定交付路径。"""
from contextlib import redirect_stdout
import importlib.util
import inspect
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
    isolated = len(sys.argv) > 2
    resource_path = Path(sys.argv[2]) if isolated else folder.parent.parent / "resources"
    observations = (Path(sys.argv[3]) if isolated and len(sys.argv) > 3
                    else folder.parent / "observations")
    observations.mkdir(parents=True, exist_ok=True)
    assets = {name: str(resource_path / relative) for name, relative in data["assets"].items()}
    with redirect_stdout(sys.stderr):
        module_spec.loader.exec_module(module)
        parameters = inspect.signature(module.predict).parameters
        if data.get("observation_tasks") and len(parameters) < 5 and "observations_dir" not in parameters:
            raise ValueError("需要采集观测时 predict 必须接受第五个参数 observations_dir")
        if len(parameters) >= 5 or "observations_dir" in parameters:
            value = module.predict(data["training_rows"], data["evaluation_features"], spec["seed"],
                                   assets, str(observations))
        else:
            value = module.predict(data["training_rows"], data["evaluation_features"], spec["seed"], assets)
    fields = data.get("output_fields", [])
    if fields:
        if not isinstance(value, dict) or set(value) != {"predictions", *fields}:
            raise ValueError(
                f"输出契约错误：predict 必须返回字典，键集合恰好为 predictions 和 {fields}，"
                f"当前键为 {sorted(value) if isinstance(value, dict) else type(value).__name__}"
            )
        output = value
    else:
        output = {"predictions": list(value)}
    predictions = output["predictions"]
    if len(predictions) != len(data["evaluation_ids"]):
        raise ValueError("predict 必须逐行返回预测，数量与留出输入相同")
    output = json.dumps({"sample_ids": data["evaluation_ids"], **output}, allow_nan=False)
    if isolated:
        print("\nSCIENTIST_PREDICTIONS " + output)
    else:
        (folder / "predictions.json").write_text(output, encoding="utf-8")


if __name__ == "__main__":
    main()
