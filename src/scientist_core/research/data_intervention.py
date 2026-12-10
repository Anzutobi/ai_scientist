"""在控制器中生成配对实验共享的数据干预。"""
from __future__ import annotations

from collections import Counter
from math import isfinite
import random
import re
from statistics import median


BREAST_CANCER_FEATURES = (
    "mean radius", "mean texture", "mean perimeter", "mean area", "mean smoothness", "mean compactness",
    "mean concavity", "mean concave points", "mean symmetry", "mean fractal dimension",
)


def task_interventions(question: str) -> dict:
    """从明确指定的合成干预中提取跨候选共用的实验条件。"""
    noise = re.search(
        r"(?:对称标签噪声|对称噪声|symmetric label noise)[^。；;.!?\n]{0,40}?"
        r"(\d+(?:\.\d+)?)\s*[%％]|"
        r"(\d+(?:\.\d+)?)\s*[%％]\s*(?:的\s*)?(?:对称标签噪声|对称噪声|symmetric label noise)",
        question, re.IGNORECASE,
    )
    downsample = re.search(
        r"(?:类别|编码)\s*(\d+)\s*[^。；;.!?\n]{0,18}?"
        r"(?:下采样|移除)\s*(\d+(?:\.\d+)?)\s*[%％]", question,
    )
    shared = []
    if noise and 0 < (rate := float(noise.group(1) or noise.group(2)) / 100) < 1:
        shared.append({"type": "label_noise", "mechanism": "symmetric", "rate": rate, "scope": "training_fold"})
    if downsample and 0 < (rate := float(downsample.group(2)) / 100) < 1:
        shared.append({"type": "class_downsampling", "mechanism": "stratified", "rate": rate,
                       "class_id": int(downsample.group(1)), "scope": "training_fold"})
    upper = question.upper()
    mechanisms = ("MCAR", "MAR", "MNAR")
    if not all(re.search(rf"\b{mechanism}\b", upper) for mechanism in mechanisms) or not re.search(
        r"(?:模拟|注入|合成|inject|simulat|amputat)", question, re.IGNORECASE
    ):
        return {"data_intervention_mode": "sequence", "data_interventions": shared} if shared else {}
    requests = re.findall(r"(\d+(?:\.\d+)?)\s*[%％]", question)
    rates = list(dict.fromkeys(float(rate) / 100 for rate in requests if 0 < float(rate) < 100))
    rates = rates or ([.15, .30] if re.search(r"不同缺失比例|varying missing|different missing", question, re.I) else [.30])
    missingness = [
        {"type": "missingness", "mechanism": mechanism, "rate": rate, "scope": "both_folds"}
        for mechanism in mechanisms for rate in rates
    ]
    return {"data_intervention_mode": "separate", "data_interventions": [*shared, *missingness]}


def normalize_interventions(config: dict) -> dict:
    """将内置数据的公开列名映射到快照字段，并校验 MAR 驱动列。"""
    if not config.get("data_interventions"):
        return config
    aliases = {}
    if config["dataset"]["source"] == "builtin:sklearn.breast_cancer":
        aliases = {name: f"feature_{index}" for index, name in enumerate(BREAST_CANCER_FEATURES)}
        aliases.update({f"{name[5:]} error": f"feature_{index + 10}"
                        for index, name in enumerate(BREAST_CANCER_FEATURES)})
        aliases.update({f"worst {name[5:]}": f"feature_{index + 20}"
                        for index, name in enumerate(BREAST_CANCER_FEATURES)})
    interventions = []
    for entry in config["data_interventions"]:
        item = dict(entry)
        columns = item.get("columns")
        if columns:
            item["columns"] = [aliases.get(column, column) for column in columns]
        if driver := item.get("driver_column"):
            item["driver_column"] = aliases.get(driver, driver)
        if item["mechanism"] == "MAR" and columns:
            if not item.get("driver_column") or item["driver_column"] in item["columns"]:
                raise ValueError("MAR 的 driver_column 必须保持可见，且不能在缺失目标列中")
        interventions.append(item)
    return {**config, "data_interventions": interventions}


def experiment_pairs(spec: dict):
    """列出预算与执行共用的配对种子及干预条件。"""
    config = spec.get("generated_plan", {})
    interventions = config.get("data_interventions", [])
    groups = [[item] for item in interventions] if config.get("data_intervention_mode") == "separate" else []
    for condition, group in enumerate(groups or [interventions], 1):
        for seed in spec["seeds"]:
            yield condition, seed, group


def apply_interventions(config: list[dict], training: list[dict], evaluation: list[dict], seed: int,
                        classes: list[int]) -> tuple[list[dict], list[dict], list[dict]]:
    """按冻结配置处理每个种子的两份特征，评价真值由调用方保管。"""
    training = [{**row, "features": dict(row["features"])} for row in training]
    evaluation = [dict(row) for row in evaluation]
    original_training = [dict(row["features"]) for row in training]
    original_evaluation = [dict(row) for row in evaluation]
    receipts = []
    for index, item in enumerate(config):
        rng = random.Random(f"{seed}:intervention:{index}")
        kind, rate = item["type"], item["rate"]
        receipt = {"condition": item}
        if kind == "label_noise":
            if len(classes) < 2:
                raise ValueError("标签噪声需要至少两类")
            labeled = [i for i, row in enumerate(training) if "target" in row]
            chosen = sorted(rng.sample(labeled, round(len(labeled) * rate)))
            for i in chosen:
                row = training[i]
                row["target"] = rng.choice([label for label in classes if label != row["target"]])
            receipt["training_positions"] = chosen
        elif kind == "class_downsampling":
            group = [i for i, row in enumerate(training) if row.get("target") == item["class_id"]]
            if len(group) < 2:
                raise ValueError("下采样目标类至少需要两条训练样本")
            count = min(len(group) - 1, max(1, round(len(group) * rate)))
            chosen = sorted(rng.sample(group, count))
            for i in reversed(chosen):
                del training[i]
                del original_training[i]
            receipt["training_positions"] = chosen
            receipt["training_class_counts"] = dict(Counter(row["target"] for row in training if "target" in row))
        else:
            mechanism = item["mechanism"]
            numeric = [name for name in original_training[0] if all(
                type(row.get(name)) in (int, float) and isfinite(row[name]) for row in original_training
            )]
            driver = item.get("driver_column")
            default_columns = not item.get("columns")
            if default_columns:
                # 各机制使用同一训练折规则选列，优先采用中位数两侧均有观测的特征。
                support = {}
                for name in numeric:
                    values = [row[name] for row in original_training]
                    threshold = median(values)
                    above = sum(value > threshold for value in values)
                    support[name] = min(above, len(values) - above)
                usable = sorted((name for name in numeric if support[name]), key=support.get, reverse=True)
                reserved = driver or next(iter(usable), None)
                if mechanism == "MAR":
                    driver = reserved
                columns = [name for name in usable if name != reserved][:3]
            else:
                columns = item["columns"]
            if not columns:
                raise ValueError("缺失注入需要至少一个可使用的目标列")
            if mechanism == "MAR" and (not driver or driver in columns
                                       or any(row.get(driver) is None for row in original_training)):
                raise ValueError("MAR 需要指定始终可见且未被遮盖的驱动列")
            folds = [("training", original_training, [row["features"] for row in training])]
            if item["scope"] == "both_folds":
                folds.append(("evaluation", original_evaluation, evaluation))
            for column in columns:
                if column not in original_training[0]:
                    raise ValueError(f"缺失注入目标列不存在 · {column}")
                threshold = None
                source = driver if mechanism == "MAR" else column
                if mechanism != "MCAR":
                    values = [row.get(source) for row in original_training]
                    if any(type(value) not in (int, float) or not isfinite(value) for value in values):
                        raise ValueError(f"{mechanism} 缺失注入要求有限数值驱动列 · {source}")
                    threshold = median(values)
                    if max(values) <= threshold:
                        raise ValueError(f"{mechanism} 驱动列 {source} 在训练折的中位数以上没有样本，不能产生依赖")
                for name, complete, masked in folds:
                    chosen = []
                    eligible = 0
                    above = masked_above = 0
                    for i, (before, after) in enumerate(zip(complete, masked)):
                        if after.get(column) is None:
                            continue
                        eligible += 1
                        probability = rate
                        above_threshold = False
                        if threshold is not None:
                            value = before.get(source)
                            if type(value) not in (int, float) or not isfinite(value):
                                raise ValueError(f"{mechanism} 留出驱动列不可用 · {source}")
                            shift = min(rate, 1 - rate) / 2
                            above_threshold = value > threshold
                            above += int(above_threshold)
                            probability += shift if above_threshold else -shift
                        if rng.random() < probability:
                            after[column] = None
                            chosen.append(i)
                            masked_above += int(above_threshold)
                    receipt.setdefault(name + "_mask", {})[column] = chosen
                    receipt.setdefault(name + "_diagnostics", {})[column] = {
                        "eligible": eligible, "masked": len(chosen),
                        "observed_rate": len(chosen) / eligible if eligible else None,
                        **({"above_threshold": above, "masked_above_threshold": masked_above,
                            "at_or_below_threshold": eligible - above,
                            "masked_at_or_below_threshold": len(chosen) - masked_above}
                           if threshold is not None else {}),
                    }
                if threshold is not None:
                    receipt.setdefault("training_thresholds", {})[column] = threshold
            if driver is not None:
                receipt["driver_column"] = driver
        receipts.append(receipt)
    return training, evaluation, receipts
