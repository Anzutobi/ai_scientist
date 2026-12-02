"""使用模型生成、执行并修复通用 Python 训练实现。"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import subprocess
import sys
import time

from ..contracts.loader import ContractError, read_json, sha256_file, write_json_atomic
from .protocol_management import ProtocolChangeRequested
from .resources import load_rows, split_rows

DEFAULT_WORKER_REPAIRS = 5

WORKER_PROMPT = """你是科研实验 Worker。针对 arm 写完整 Python 源码，只返回 JSON 对象 {"source":"..."}。如果具备 protocol_version 且锁定协议确实无法执行，可改为返回
{"protocol_change":{"reason":"具体原因","field_path":"resource_budget.max_wall_seconds","proposed_value":240} }。字段路径和建议值必须精确，等待审理。
实现 predict(train_rows, test_rows, seed, resources)。train_rows 的行格式 {"features":{...},"target":...}；
test_rows 每行只有特征字典。返回与 test_rows 顺序一致的 Python 标量或 JSON 结构列表。分类返回整数标签，回归返回有限数值。
训练代码可自行定义训练算法、函数和类，使用标准库及声明过的已安装依赖。使用明确指定的输入特征。禁止下载、安装依赖、执行 shell 或读取参考标签。
resources 是文件名到本地路径的映射。需要预训练权重或 tokenizer 时，从这些冻结文件加载，使用本地模式。
实现本臂方法，遵守数据划分与实验条件。若设置对照和候选只改变一个因素，候选应沿用对照的其他设置。
错误反馈只用于修复工程问题。请将简短的训练步骤、损失或模型更新记录写到标准输出。"""


class GeneratedWorkerError(RuntimeError):
    """训练源码或预测无法按通用协议执行。"""


class WorkerRepairExhausted(GeneratedWorkerError):
    """同一训练代码经过允许的五次修复后仍无法运行。"""


def _environment() -> dict:
    """只把运行 Python 所需环境传给训练进程，省略各服务凭据。"""
    allowed = {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR", "COMSPEC",
               "LD_LIBRARY_PATH", "CUDA_PATH", "CONDA_PREFIX"}
    env = {key: value for key, value in os.environ.items() if key.upper() in allowed}
    env.update(PYTHONUTF8="1", HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", HF_DATASETS_OFFLINE="1",
               OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1", MKL_NUM_THREADS="1")
    return env


def _interpreter() -> str:
    """选择当前解释器或操作者独立准备的训练环境。"""
    configured = os.environ.get("SCIENTIST_WORKER_PYTHON")
    return str(Path(configured).expanduser().resolve()) if configured else sys.executable


def _start(args: list[str], folder: Path, log_path: Path, deadline: float) -> int:
    """在限定时限与工作目录内启动训练入口并落盘日志。"""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Worker 实验时限已用尽")
    with log_path.open("wb") as log:
        result = subprocess.run([_interpreter(), "-I", "-X", "utf8", *args], env=_environment(), cwd=folder,
                                stdout=log, stderr=subprocess.STDOUT, timeout=remaining)
    return result.returncode


def _tail(path: Path) -> str:
    """只返回日志末尾，限制模型修复上下文体积。"""
    with path.open("rb") as handle:
        handle.seek(max(0, path.stat().st_size - 3600))
        return handle.read().decode("utf-8", errors="replace")


def _prediction_valid(payload: dict, data: dict, kind: str) -> bool:
    """确认预测身份、数量和任务值类型符合冻结接口。"""
    values = payload.get("predictions")
    if payload.get("sample_ids") != data["evaluation_ids"] or not isinstance(values, list):
        return False
    if len(values) != len(data["evaluation_ids"]):
        return False
    if kind == "classification":
        return all(type(value) is int and value in data["classes"] for value in values)
    if kind == "regression":
        return all(type(value) in (int, float) and math.isfinite(value) for value in values)
    return True


def prepare_cells(directory: Path, spec: dict, manifest: dict) -> tuple[dict, dict]:
    """按种子准备成对输入，把评价标签另存为监督端资产。"""
    config = spec["generated_plan"]
    features, targets, labels = load_rows(directory, config)
    kind = config["task_type"]
    assets = {Path(item["path"]).name: item["path"]
              for item in manifest["files"] if item["path"].startswith("assets/")}
    references = {}
    for index, seed in enumerate(spec["seeds"], 1):
        train, evaluated = split_rows(targets, spec["experiment_kind"], seed, kind == "classification")
        split = {"train_ids": train, "evaluation_ids": evaluated, "seed": seed, "kind": spec["experiment_kind"]}
        for arm, method in (("baseline", spec["baseline_ref"]), ("candidate", spec["method_ref"])):
            cell = directory / f"cell-{index:02d}-{arm}"
            folder = cell / "worker"
            folder.mkdir(parents=True)
            write_json_atomic(folder / "experiment_spec.json", {"seed": seed, "method_ref": method})
            write_json_atomic(folder / "training_data.json", {
                "training_rows": [{"features": features[i], "target": targets[i]} for i in train],
                "evaluation_features": [features[i] for i in evaluated], "evaluation_ids": evaluated,
                "classes": list(labels.values()), "assets": assets,
            })
            write_json_atomic(cell / "split.json", split)
            references[cell] = {"targets": [targets[i] for i in evaluated]}
    profile = {"columns": {key: type(value).__name__ for key, value in features[0].items()},
               "class_ids": list(labels.values()), "dataset_rows": len(features), "assets": list(assets)}
    return profile, references


def train(directory: Path, spec: dict, manifest: dict, profile: dict, chat, deadline: float,
          pilot: Path | None, max_repairs: int) -> None:
    """执行每个臂的源码，失败时保留原始代码和日志供模型修复。"""
    max_repairs = max(0, min(max_repairs, DEFAULT_WORKER_REPAIRS))
    if not chat and pilot is None:
        raise GeneratedWorkerError("通用 Worker 需要共享 LLM 接口")
    max_repairs = max(0, min(int(max_repairs), DEFAULT_WORKER_REPAIRS))
    code_dir = directory / "code"
    attempts = code_dir / "attempts"
    attempts.mkdir()
    packages = spec["generated_plan"].get("packages", [])
    check = """
import importlib.metadata as metadata
import importlib.util
import json
import sys
names = sys.argv[1:]
missing = [name for name in names if importlib.util.find_spec(name) is None]
distributions = metadata.packages_distributions() if names else {}
versions = {name: {dist: metadata.version(dist) for dist in distributions.get(name, [])}
            for name in names if name not in missing}
print(json.dumps({"python": sys.version.split()[0], "versions": versions, "missing": missing}))
"""
    log = code_dir / "dependencies.log"
    if _start(["-c", check, *packages], directory, log, deadline):
        raise GeneratedWorkerError("无法读取训练环境 · " + _tail(log).strip())
    environment = json.loads(log.read_text(encoding="utf-8"))
    if environment["missing"]:
        raise GeneratedWorkerError("训练环境缺少依赖 · " + ", ".join(environment["missing"]))
    if pilot and environment != read_json(pilot / "code/worker_environment.json"):
        raise GeneratedWorkerError("确认实验的解释器或已声明包版本与预实验不一致")
    write_json_atomic(code_dir / "worker_environment.json", environment)
    hashes, arms = {}, {}
    baseline_source = ""
    for arm, method in (("baseline", spec["baseline_ref"]), ("candidate", spec["method_ref"])):
        source = (pilot / "code" / f"worker_{arm}.py").read_text(encoding="utf-8") if pilot else ""
        failures = []
        cells = sorted(directory.glob(f"cell-*-{arm}"))
        for attempt in range(1, (1 if pilot else max_repairs + 1) + 1):
            if not pilot:
                reply = chat([
                    {"role": "system", "content": WORKER_PROMPT},
                    {"role": "user", "content": json.dumps({
                        "arm": arm, "method": method, "task_type": spec["task_type"],
                        "protocol_version": spec.get("protocol_binding", {}).get("version"),
                        "data": profile, "packages": packages,
                        "research_question": spec["research_question"][:400],
                        "baseline_code": baseline_source if arm == "candidate" else "",
                        "prior_source": source, "previous_error": failures[-1] if failures else "",
                    }, ensure_ascii=False)},
                ], timeout=deadline - time.monotonic())
                change = reply.get("protocol_change") if isinstance(reply, dict) else None
                if (spec.get("protocol_binding") and isinstance(change, dict)
                        and isinstance(change.get("reason"), str) and change["reason"].strip()
                        and isinstance(change.get("field_path", change.get("field")), str)
                        and ("proposed_value" in change or "proposal" in change)):
                    raise ProtocolChangeRequested({
                        "reason": change["reason"][:600],
                        "field_path": change.get("field_path", change.get("field")),
                        "proposed_value": change.get("proposed_value", change.get("proposal")),
                        "value_is_exact": "proposed_value" in change,
                        "arm": arm, "requested_by": "worker",
                    })
                source = reply.get("source", "") if isinstance(reply, dict) else ""
            if not isinstance(source, str) or not source.strip() or len(source) > 35000:
                failures.append("source 必须是非空、至多 35000 字符的 Python 源码")
                continue
            version = attempts / f"{arm}-{attempt}.py"
            version.write_text(source.rstrip() + "\n", encoding="utf-8")
            try:
                compile(source, str(version), "exec")
                for cell in cells:
                    _train_cell(cell, version, spec, manifest, attempt, deadline)
            except (GeneratedWorkerError, SyntaxError) as exc:
                failures.append(str(exc))
                (attempts / f"{arm}-{attempt}.txt").write_text(str(exc), encoding="utf-8")
                continue
            approved = code_dir / f"worker_{arm}.py"
            approved.write_bytes(version.read_bytes())
            hashes[arm] = sha256_file(approved)
            if arm == "baseline":
                baseline_source = source
            arms[arm] = {"method_ref": method, "source": f"code/{approved.name}", "attempts": attempt}
            break
        else:
            raise WorkerRepairExhausted(
                f"{arm} 在初次尝试及 {max_repairs} 次修复后仍未完成训练，"
                f"当前方向受执行条件限制 · 最后失败条件：{failures[-1]}"
            )
    write_json_atomic(directory / "worker_implementation.json", {
        "provider": "pilot_snapshot" if pilot else "generated_python", "arms": arms, "source_hashes": hashes,
    })


def _train_cell(cell: Path, source: Path, spec: dict, manifest: dict, attempt: int, deadline: float) -> None:
    """启动实际训练并由控制器生成源码、输入和预测的绑定记录。"""
    folder = cell / "worker"
    generated = folder / "generated_experiment.py"
    output = folder / "predictions.json"
    data_path = folder / "training_data.json"
    data = read_json(data_path)
    input_hash = sha256_file(data_path)
    output.unlink(missing_ok=True)
    generated.write_bytes(source.read_bytes())
    start = time.monotonic()
    log = folder / f"attempt-{attempt}.log"
    status = _start([str(Path(__file__).with_name("generated_runner.py")), str(folder)], folder, log, deadline)
    if status or not output.is_file():
        raise GeneratedWorkerError(_tail(log) or f"训练进程退出码 {status}")
    try:
        prediction = read_json(output)
    except (ContractError, ValueError) as exc:
        raise GeneratedWorkerError("预测输出不是有效的 JSON") from exc
    if not _prediction_valid(prediction, data, spec["task_type"]):
        raise GeneratedWorkerError("预测身份、数量或类型不符合协议")
    if sha256_file(data_path) != input_hash or sha256_file(generated) != sha256_file(source):
        raise GeneratedWorkerError("训练输入或源码发生改动")
    cell_spec = read_json(folder / "experiment_spec.json")
    write_json_atomic(folder / "training.json", {
        "seed": cell_spec["seed"], "method": cell_spec["method_ref"],
        "dataset_sha256": manifest["files"][0]["sha256"],
        "resources_sha256": sha256_file(cell.parent / "resources/manifest.json"),
        "environment_sha256": sha256_file(cell.parent / "code/worker_environment.json"),
        "worker_sha256": sha256_file(Path(__file__).with_name("generated_runner.py")),
        "worker_code_sha256": sha256_file(generated), "training_sha256": input_hash,
        "prediction_sha256": sha256_file(output), "seconds": time.monotonic() - start, "attempt": attempt,
    })
