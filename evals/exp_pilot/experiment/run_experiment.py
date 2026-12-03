# -*- coding: utf-8 -*-
"""Fixed pilot experiment: threshold rule vs majority baseline.

This file is intentionally deterministic and uses only the Python standard
library. The EXP agent is not supposed to edit it; it only runs it and records
the artifacts.
"""

from __future__ import annotations

import argparse
import csv
import json
import random
import time
from pathlib import Path
from typing import Iterable, List, Sequence, Tuple

Row = Tuple[str, float, int]


def load_rows(path: Path) -> List[Row]:
    rows: List[Row] = []
    with open(path, encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        for item in reader:
            rows.append((str(item["row_id"]), float(item["x"]), int(item["y"])))
    return rows


def macro_f1(y_true: Sequence[int], y_pred: Sequence[int]) -> float:
    labels = sorted(set(y_true) | set(y_pred))
    scores = []
    for label in labels:
        tp = sum(1 for truth, pred in zip(y_true, y_pred) if truth == label and pred == label)
        fp = sum(1 for truth, pred in zip(y_true, y_pred) if truth != label and pred == label)
        fn = sum(1 for truth, pred in zip(y_true, y_pred) if truth == label and pred != label)
        precision = tp / (tp + fp) if tp + fp else 0.0
        recall = tp / (tp + fn) if tp + fn else 0.0
        scores.append(2 * precision * recall / (precision + recall) if precision + recall else 0.0)
    return sum(scores) / len(scores) if scores else 0.0


def accuracy(y_true: Sequence[int], y_pred: Sequence[int]) -> float:
    if not y_true:
        return 0.0
    return sum(1 for truth, pred in zip(y_true, y_pred) if truth == pred) / len(y_true)


def minority_recall(y_true: Sequence[int], y_pred: Sequence[int]) -> float:
    positives = sum(1 for truth in y_true if truth == 1)
    hits = sum(1 for truth, pred in zip(y_true, y_pred) if truth == 1 and pred == 1)
    return hits / positives if positives else 0.0


def majority_label(rows: Sequence[Row]) -> int:
    positives = sum(1 for _, _, y in rows if y == 1)
    return 1 if positives > len(rows) - positives else 0


def predict_threshold(rows: Sequence[Row], threshold: float) -> List[int]:
    return [1 if x >= threshold else 0 for _, x, _ in rows]


def select_threshold(rows: Sequence[Row]) -> float:
    candidates = sorted({x for _, x, _ in rows})
    if not candidates:
        return 0.0
    best_score = -1.0
    best_threshold = candidates[0]
    truth = [y for _, _, y in rows]
    for threshold in candidates:
        score = macro_f1(truth, predict_threshold(rows, threshold))
        if score > best_score or (score == best_score and threshold < best_threshold):
            best_score = score
            best_threshold = threshold
    return best_threshold


def evaluate(rows: Sequence[Row], predictions: Sequence[int]) -> dict:
    truth = [y for _, _, y in rows]
    return {
        "accuracy": round(accuracy(truth, predictions), 6),
        "macro_f1": round(macro_f1(truth, predictions), 6),
        "minority_recall": round(minority_recall(truth, predictions), 6),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", default="data/synthetic.csv")
    parser.add_argument("--out", default="experiment/raw/c01.jsonl")
    parser.add_argument("--seeds", default="0,1,2")
    args = parser.parse_args()

    data_path = Path(args.data)
    rows = load_rows(data_path)
    split = len(rows) // 2
    train, test = rows[:split], rows[split:]
    baseline_label = majority_label(train)
    baseline_predictions = [baseline_label] * len(test)
    baseline_metrics = evaluate(test, baseline_predictions)

    seeds = [int(item.strip()) for item in args.seeds.split(",") if item.strip()]
    output_rows = []
    for seed in seeds:
        started = time.perf_counter()
        rng = random.Random(seed)
        bootstrap = [train[rng.randrange(len(train))] for _ in range(len(train))]
        threshold = select_threshold(bootstrap)
        predictions = predict_threshold(test, threshold)
        metrics = evaluate(test, predictions)
        examples = [
            {
                "example_id": row_id,
                "y_true": y,
                "y_pred": pred,
                "baseline_pred": baseline_label,
                "score": round(x, 6),
            }
            for (row_id, x, y), pred in zip(test, predictions)
        ]
        output_rows.append(
            {
                "cell_id": "c01",
                "seed": seed,
                "params": {
                    "data": data_path.as_posix(),
                    "n_train": len(train),
                    "n_test": len(test),
                    "threshold": round(threshold, 6),
                    "threshold_selection": "bootstrap_train_only",
                },
                "metrics": metrics,
                "baseline_metrics": baseline_metrics,
                "n_examples": len(test),
                "examples": examples,
                "status": "ok",
                "exit_code": 0,
                "latency_ms": round((time.perf_counter() - started) * 1000, 3),
            }
        )

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", encoding="utf-8", newline="\n") as handle:
        for row in output_rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    print(json.dumps({"out": out_path.as_posix(), "rows": len(output_rows), "seeds": seeds}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
