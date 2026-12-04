# -*- coding: utf-8 -*-
"""DIAG 阶段：在冻结的实验产物上做误差分析。

输出四层记录（见 docs/04-error-analysis.md §1.1）：

* ``analysis/issues.jsonl``   问题（问题级，工程/统计/科学）
* ``analysis/cases.jsonl``    案例（坏例 / 好例，证据级）
* ``analysis/factors.jsonl``  因子 + 反馈提议（解释级）
* ``analysis/confirmations.md`` 人工确认记录（只创建空表，不覆盖已有内容）

本阶段只读 ``experiment/``、``plan/`` 与 ``task.yaml``；只写 ``analysis/``。
不重跑实验、不改协议、不自动采纳反馈。
"""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from ..capabilities import llm
from ..capabilities import statistics as st
from ..contracts.loader import (
    ContractError,
    now_iso,
    read_json,
    sha1_file,
    validate_artifact,
    write_json_atomic,
    write_jsonl_atomic,
)
from .base import Check, GateResult, StageContext

CASE_LIMIT = 3
FALSE_NEGATIVE_SHARE = 0.5
GENERIC_ACTIONS = ("再调调参", "重新想想", "多跑几次", "try again", "tune more")


class DiagStage:
    name = "DIAG"
    reads: Tuple[str, ...] = ("experiment/", "plan/", "task.yaml")
    writes: Tuple[str, ...] = ("analysis/",)

    def __init__(
        self, narrator: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None
    ) -> None:
        # narrator 只允许改因子叙述与反馈措辞，不能改数值、证据或状态。
        self.narrator = narrator

    def run(self, ctx: StageContext) -> GateResult:
        manifest_path = ctx.path("experiment", "manifest.json")
        protocol_path = ctx.path("plan", "protocol.json")
        sha_path = ctx.path("plan", "plan.sha1")
        raw_dir = ctx.path("experiment", "raw")

        if not manifest_path.is_file():
            return _fail("DIAG-COMPLETE", "experiment/manifest.json is missing")
        if not protocol_path.is_file():
            return _fail("DIAG-COMPLETE", "plan/protocol.json is missing")
        try:
            manifest = read_json(manifest_path)
            validate_artifact("run", manifest, source="experiment/manifest.json")
        except ContractError as exc:
            return _fail("DIAG-COMPLETE", f"manifest invalid: {exc}")

        protocol = read_json(protocol_path)
        declared_sha = sha_path.read_text(encoding="utf-8").strip() if sha_path.is_file() else ""
        actual_sha = sha1_file(protocol_path)

        rows = _read_raw_rows(raw_dir)
        if not rows:
            return _fail("DIAG-COMPLETE", "experiment/raw/*.jsonl is missing or empty")

        primary = _primary_metric(rows, protocol, manifest)
        baseline_cell = _baseline_cell(rows, manifest)
        completeness = _completeness_check(manifest, protocol, rows, declared_sha, actual_sha)
        descriptive = _descriptive(rows)
        assumptions = _assumptions(rows, protocol, primary, baseline_cell)
        hypotheses = _hypotheses(protocol, rows, primary, assumptions, baseline_cell)
        correction = _correct(hypotheses, protocol)
        sensitivity = _sensitivity(rows, primary, hypotheses, baseline_cell)
        cases, meta = _select_cases(rows, manifest, primary)
        factors = _build_factors(
            cases, meta, rows, primary, sensitivity, protocol, baseline_cell
        )
        narration = _enrich_factors(
            factors, cases, hypotheses, manifest, primary, narrator=self.narrator
        )
        issues = _build_issues(completeness, assumptions, hypotheses, cases, rows, primary)
        _link_cases_to_issues(cases, issues)

        stats = {
            "run_id": manifest.get("run_id"),
            "protocol_sha1": actual_sha,
            "generated_at": now_iso(),
            "primary_metric": primary,
            "comparison": {
                "mode": "between_cell" if baseline_cell else "within_row",
                "baseline_cell": baseline_cell,
            },
            "completeness": completeness,
            "descriptive": descriptive,
            "assumptions": assumptions,
            "hypotheses": hypotheses,
            "correction": correction,
            "sensitivity": sensitivity,
            "cases": {
                "bad": sum(1 for c in cases if c["kind"] == "bad"),
                "good": sum(1 for c in cases if c["kind"] == "good"),
                "total": len(cases),
            },
            "factors": [
                {
                    "factor_id": f["factor_id"],
                    "status": f["status"],
                    "level": f["level"],
                    "confidence": f["confidence"],
                }
                for f in factors
            ],
            "issues": [
                {"issue_id": i["issue_id"], "root_cause": i["root_cause"], "severity": i["severity"]}
                for i in issues
            ],
            "exploratory": list(protocol.get("exploratory") or []),
            "narrative": narration,
        }

        analysis = ctx.path("analysis")
        analysis.mkdir(parents=True, exist_ok=True)
        (analysis / "figures").mkdir(exist_ok=True)

        write_jsonl_atomic(analysis / "issues.jsonl", issues)
        write_jsonl_atomic(analysis / "cases.jsonl", cases)
        write_jsonl_atomic(analysis / "factors.jsonl", factors)
        write_json_atomic(analysis / "stats.json", stats)
        (analysis / "report.md").write_text(
            _render_report(manifest, protocol, stats, cases, factors, issues),
            encoding="utf-8",
        )
        _ensure_confirmations(analysis / "confirmations.md")

        checks = _checks(
            completeness, descriptive, assumptions, hypotheses, correction,
            sensitivity, cases, factors, issues,
        )
        artifacts = [
            "analysis/report.md",
            "analysis/stats.json",
            "analysis/issues.jsonl",
            "analysis/cases.jsonl",
            "analysis/factors.jsonl",
            "analysis/confirmations.md",
        ]
        return GateResult(
            checks=checks,
            artifacts=artifacts,
            issue_ids=[i["issue_id"] for i in issues],
        )


# ---------------------------------------------------------------------------
# 输入


def _fail(check_id: str, detail: str) -> GateResult:
    return GateResult(checks=[Check(check_id, False, detail=detail)])


def _read_raw_rows(raw_dir: Path) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    if not raw_dir.is_dir():
        return rows
    for path in sorted(raw_dir.glob("*.jsonl")):
        with open(path, encoding="utf-8") as handle:
            for lineno, line in enumerate(handle, start=1):
                text = line.strip()
                if not text:
                    continue
                try:
                    row = json.loads(text)
                except json.JSONDecodeError:
                    row = {"_parse_error": text[:120]}
                if not isinstance(row, dict):
                    row = {"_parse_error": str(row)[:120]}
                row["_line"] = lineno
                row["_path"] = path.relative_to(raw_dir.parents[1]).as_posix()
                rows.append(_normalise_row(row))
    return rows


METRIC_TOKENS = ("accuracy", "f1", "precision", "recall", "auc", "rmse", "mae", "loss", "score")


def _normalise_row(row: Dict[str, Any]) -> Dict[str, Any]:
    """兼容常见 EXP raw 结构：metrics / output / 顶层数值，status/error/exit_code。"""
    result = dict(row)
    status = result.get("status")
    if not status:
        if result.get("error"):
            status = "error"
        elif isinstance(result.get("exit_code"), int) and result["exit_code"] != 0:
            status = "error"
        else:
            status = "ok"
    result["status"] = status

    metrics = _extract_metrics(result)
    if metrics:
        result["metrics"] = metrics
    baseline = result.get("baseline_metrics")
    result["baseline_metrics"] = baseline if isinstance(baseline, dict) else {}
    if not isinstance(result.get("examples"), list):
        result["examples"] = []
    return result


def _extract_metrics(row: Mapping[str, Any]) -> Dict[str, float]:
    sources = []
    for key in ("metrics", "output"):
        value = row.get(key)
        if isinstance(value, Mapping):
            sources.append(value)
    sources.append(
        {
            key: value
            for key, value in row.items()
            if isinstance(value, (int, float)) and not isinstance(value, bool)
        }
    )
    result: Dict[str, float] = {}
    for source in sources:
        for key, value in source.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                continue
            number = float(value)
            if not math.isfinite(number):
                continue
            name = _metric_name(str(key))
            if name and name not in result:
                result[name] = number
    return result


def _metric_name(key: str) -> Optional[str]:
    name = key.strip().lower()
    if name.startswith(("fold_", "std_", "n_")) or name in (
        "n_splits",
        "attempt",
        "seed",
        "exit_code",
        "duration_sec",
    ):
        return None
    if name.startswith("mean_"):
        name = name[5:]
    if any(token in name for token in METRIC_TOKENS):
        return name
    return None


def _primary_metric(
    rows: Sequence[Mapping[str, Any]],
    protocol: Mapping[str, Any],
    manifest: Mapping[str, Any],
) -> str:
    keys: List[str] = []
    for row in rows:
        for key in (row.get("metrics") or {}):
            if key not in keys:
                keys.append(str(key))
    for cell in manifest.get("cells") or []:
        name = (cell.get("params") or {}).get("primary_metric")
        if name and name in keys:
            return str(name)
    for preferred in ("macro_f1", "f1", "auc", "accuracy", "rmse", "mae"):
        if preferred in keys:
            return preferred
    dependent = (protocol.get("variables") or {}).get("dependent") or []
    for text in dependent:
        normalised = re.sub(r"[^a-z0-9]+", "_", str(text).lower()).strip("_")
        for key in keys:
            if key.lower() == normalised or key.lower() in normalised:
                return key
    return keys[0] if keys else "metric"


def _baseline_cell(
    rows: Sequence[Mapping[str, Any]], manifest: Mapping[str, Any]
) -> Optional[str]:
    """没有逐行 baseline_metrics 时，用协议/参数推断基线 cell。"""
    if any(row.get("baseline_metrics") for row in rows):
        return None
    cells = list(manifest.get("cells") or [])
    for cell in cells:
        params = cell.get("params") or {}
        text = " ".join(
            str(params.get(key) or "")
            for key in ("condition", "preprocessing", "cell_condition", "name")
        ).lower()
        if any(word in text for word in ("raw", "none", "baseline", "control")):
            return str(cell.get("cell_id"))
    return str(cells[0].get("cell_id")) if cells else None


def _completeness_check(
    manifest: Mapping[str, Any],
    protocol: Mapping[str, Any],
    rows: Sequence[Mapping[str, Any]],
    declared_sha: str,
    actual_sha: str,
) -> Dict[str, Any]:
    problems: List[Dict[str, Any]] = []
    cells = list(manifest.get("cells") or [])
    expected = sum(int(cell.get("n_runs") or 1) for cell in cells)
    actual = len(rows)
    if expected and expected != actual:
        problems.append(
            {
                "kind": "run_count",
                "detail": f"expected {expected} runs from manifest, found {actual}",
                "cells": [c.get("cell_id") for c in cells],
            }
        )

    expected_seeds = [int(s) for s in (protocol.get("execution") or {}).get("seeds") or []]
    for cell in cells:
        cell_id = cell.get("cell_id")
        seen = sorted(
            {
                int(row.get("seed"))
                for row in rows
                if row.get("cell_id") == cell_id and isinstance(row.get("seed"), int)
            }
        )
        missing = [seed for seed in expected_seeds if seed not in seen]
        if missing:
            problems.append(
                {
                    "kind": "missing_seeds",
                    "detail": f"{cell_id}: missing seeds {missing}",
                    "cells": [cell_id],
                }
            )

    for index, row in enumerate(rows, start=1):
        if "_parse_error" in row:
            problems.append(
                {
                    "kind": "parse_error",
                    "detail": f"raw row {index} is not valid JSON",
                    "cells": [row.get("cell_id")],
                }
            )
            continue
        for key in ("cell_id", "seed", "status"):
            if key not in row:
                problems.append(
                    {
                        "kind": "missing_field",
                        "detail": f"raw row {index} is missing {key}",
                        "cells": [row.get("cell_id")],
                    }
                )
        if row.get("status") not in (None, "ok"):
            problems.append(
                {
                    "kind": "failed_run",
                    "detail": f"{row.get('cell_id')} seed {row.get('seed')} status={row.get('status')}",
                    "cells": [row.get("cell_id")],
                }
            )

    if manifest.get("protocol_match") is not True:
        problems.append(
            {
                "kind": "protocol_match",
                "detail": "manifest.protocol_match is not true",
                "cells": [],
            }
        )
    if declared_sha and manifest.get("protocol_sha1") != declared_sha:
        problems.append(
            {
                "kind": "protocol_sha1",
                "detail": "manifest.protocol_sha1 disagrees with plan/plan.sha1",
                "cells": [],
            }
        )
    if actual_sha != declared_sha:
        problems.append(
            {
                "kind": "protocol_changed",
                "detail": "plan/protocol.json no longer matches plan/plan.sha1",
                "cells": [],
            }
        )

    checksum = str((protocol.get("data") or {}).get("checksum") or "")
    if checksum.startswith("sha256:"):
        expected_digest = checksum.split(":", 1)[1].strip()
        digests = {str(item.get("sha256")) for item in manifest.get("data") or []}
        if expected_digest not in digests:
            problems.append(
                {
                    "kind": "data_checksum",
                    "detail": "manifest data sha256 does not match protocol.data.checksum",
                    "cells": [],
                }
            )

    return {
        "expected_runs": expected,
        "actual_runs": actual,
        "cells": [c.get("cell_id") for c in cells],
        "seeds_expected": expected_seeds,
        "ok": not problems,
        "problems": problems,
    }


def _descriptive(rows: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    metrics: List[str] = []
    for row in rows:
        for source in ("metrics", "baseline_metrics"):
            for key in (row.get(source) or {}):
                if key not in metrics:
                    metrics.append(str(key))
    result: Dict[str, Any] = {}
    for metric in metrics:
        values: List[float] = []
        missing = 0
        for row in rows:
            value = _metric_value(row, metric, baseline=False)
            if value is None:
                missing += 1
            else:
                values.append(value)
        summary = st.describe(values)
        summary["n"] = int(summary["n"])
        summary["missing_rate"] = missing / len(rows) if rows else 0.0
        result[metric] = summary
    return result


def _metric_value(row: Mapping[str, Any], metric: str, baseline: bool) -> Optional[float]:
    source = "baseline_metrics" if baseline else "metrics"
    value = (row.get(source) or {}).get(metric)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _paired_diffs(
    rows: Sequence[Mapping[str, Any]], metric: str, baseline_cell: Optional[str] = None
) -> List[float]:
    if baseline_cell:
        by_seed: Dict[Any, Dict[str, Any]] = {}
        for row in rows:
            value = _metric_value(row, metric, baseline=False)
            if value is None:
                continue
            seed = row.get("seed")
            bucket = by_seed.setdefault(seed, {"baseline": None, "treatments": []})
            if str(row.get("cell_id")) == baseline_cell:
                bucket["baseline"] = value
            else:
                bucket["treatments"].append(value)
        diffs: List[float] = []
        for seed in sorted(by_seed, key=lambda item: str(item)):
            bucket = by_seed[seed]
            base = bucket["baseline"]
            if base is None:
                continue
            diffs.extend(value - base for value in bucket["treatments"])
        return diffs

    pairs = [
        (
            _metric_value(row, metric, baseline=False),
            _metric_value(row, metric, baseline=True),
        )
        for row in rows
    ]
    return st.paired_differences(pairs)


def _assumptions(
    rows: Sequence[Mapping[str, Any]],
    protocol: Mapping[str, Any],
    metric: str,
    baseline_cell: Optional[str] = None,
) -> List[Dict[str, Any]]:
    diffs = _paired_diffs(rows, metric, baseline_cell)
    alpha = float((protocol.get("statistics") or {}).get("alpha") or 0.05)
    result = st.paired_t_test(diffs, alpha=alpha)
    checks = [
        {"name": "n>=2", "ok": len(diffs) >= 2},
        {"name": "non_zero_variance", "ok": st.stdev(diffs) > 0},
        {
            "name": "paired_complete",
            "ok": (len(diffs) > 0) if baseline_cell else (len(diffs) == len(rows)),
        },
    ]
    fallback = None
    if not result["usable"]:
        fallback = "sign test (small n or zero variance)"
        sign = st.sign_test(diffs)
        result = {
            "test": "sign test",
            "n": len(diffs),
            "mean_diff": st.mean(diffs),
            "sd_diff": st.stdev(diffs),
            "t": None,
            "df": None,
            "p_value": sign["p_value"],
            "ci95": [st.mean(diffs), st.mean(diffs)] if diffs else None,
            "effect_size": None,
            "usable": True,
            "reason": fallback,
        }
    return [
        {
            "test": result["test"],
            "metric": metric,
            "n": len(diffs),
            "mean_diff": result.get("mean_diff", st.mean(diffs)),
            "sd_diff": result.get("sd_diff", st.stdev(diffs)),
            "t": result.get("t"),
            "df": result.get("df"),
            "p_value": result.get("p_value"),
            "ci95": result.get("ci95"),
            "effect_size": result.get("effect_size"),
            "checks": checks,
            "met": all(item["ok"] for item in checks),
            "fallback": fallback,
            "note": (
                "small n: normality cannot be checked; p is approximate"
                if len(diffs) < 8
                else ""
            ),
        }
    ]


def _direction(hypothesis: Mapping[str, Any]) -> int:
    """方向只从预注册的 statement/prediction 推断，不看 falsification。"""
    text = " ".join(
        str(hypothesis.get(key) or "") for key in ("statement", "prediction")
    ).lower()
    if any(word in text for word in ("lower", "decrease", "reduce", "smaller", "negative")):
        return -1
    if any(word in text for word in ("higher", "increase", "positive", "greater", "improve")):
        return 1
    return 1


def _hypotheses(
    protocol: Mapping[str, Any],
    rows: Sequence[Mapping[str, Any]],
    metric: str,
    assumptions: Sequence[Mapping[str, Any]],
    baseline_cell: Optional[str] = None,
) -> List[Dict[str, Any]]:
    alpha = float((protocol.get("statistics") or {}).get("alpha") or 0.05)
    result: List[Dict[str, Any]] = []
    for hypothesis in protocol.get("hypotheses") or []:
        diffs = _paired_diffs(rows, metric, baseline_cell)
        test = assumptions[0] if assumptions else {}
        p_value = test.get("p_value")
        mean_diff = st.mean(diffs)
        direction = _direction(hypothesis)
        supported = (
            p_value is not None
            and float(p_value) < alpha
            and mean_diff * direction > 0
        )
        if mean_diff * direction < 0:
            outcome = "not_supported"
        elif supported:
            outcome = "supported"
        else:
            outcome = "inconclusive"
        criterion = str(hypothesis.get("falsification") or "")
        result.append(
            {
                "id": str(hypothesis.get("id") or f"H{len(result) + 1}"),
                "statement": str(hypothesis.get("statement") or ""),
                "falsification": criterion,
                "metric": metric,
                "direction": "greater" if direction > 0 else "less",
                "test": test.get("test"),
                "n": len(diffs),
                "mean_diff": mean_diff,
                "sd_diff": st.stdev(diffs),
                "effect_size": test.get("effect_size") or mean_diff,
                "ci95": test.get("ci95"),
                "p_value": p_value,
                "p_adjusted": p_value,
                "alpha": alpha,
                "supported": supported,
                "outcome": outcome,
                "exploratory": False,
            }
        )
    return result


def _correct(
    hypotheses: List[Dict[str, Any]], protocol: Mapping[str, Any]
) -> Dict[str, Any]:
    requested = str((protocol.get("statistics") or {}).get("correction") or "none").lower()
    pvalues = [h["p_value"] for h in hypotheses]
    adjusted, used = st.adjust_pvalues(pvalues, requested)
    for hypothesis, value in zip(hypotheses, adjusted):
        hypothesis["p_adjusted"] = value
    ok = used != "none" or len(hypotheses) <= 1 or requested in ("none", "")
    return {
        "requested": requested,
        "used": used,
        "n_hypotheses": len(hypotheses),
        "ok": ok,
        "note": "" if ok else "multiple hypotheses without correction",
    }


def _sensitivity(
    rows: Sequence[Mapping[str, Any]],
    metric: str,
    hypotheses: Sequence[Mapping[str, Any]],
    baseline_cell: Optional[str] = None,
) -> Dict[str, Any]:
    diffs = _paired_diffs(rows, metric, baseline_cell)
    if not diffs:
        return {"checks": [], "stable": False, "note": "no paired differences"}
    mu = st.mean(diffs)
    med = st.median(diffs)
    loo = st.leave_one_out(diffs)
    sign = 1 if mu > 0 else -1 if mu < 0 else 0
    stable = all((1 if value > 0 else -1 if value < 0 else 0) == sign for value in loo)
    return {
        "checks": [
            {
                "name": "mean_vs_median",
                "mean": mu,
                "median": med,
                "consistent": sign != 0 and (med > 0) == (mu > 0),
            },
            {
                "name": "leave_one_seed_out",
                "values": loo,
                "stable": stable,
            },
        ],
        "stable": stable,
        "note": "" if loo else "fewer than 2 paired runs",
    }


# ---------------------------------------------------------------------------
# 案例与因子


def _select_cases(
    rows: Sequence[Mapping[str, Any]], manifest: Mapping[str, Any], metric: str
) -> Tuple[List[Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    run_id = str(manifest.get("run_id") or "")
    cases: List[Dict[str, Any]] = []
    meta: Dict[str, Dict[str, Any]] = {}

    failed = [row for row in rows if row.get("status") not in (None, "ok")]
    ok_rows = [row for row in rows if row.get("status") in (None, "ok")]

    if failed:
        for row in failed[:CASE_LIMIT]:
            case = _run_case(cases, run_id, row, metric, kind="bad")
            cases.append(case)
            meta[case["case_id"]] = {"kind": "run", "status": row.get("status"), "row": row}
        best = _best_row(ok_rows, metric)
        if best is not None:
            case = _run_case(cases, run_id, best, metric, kind="good")
            cases.append(case)
            meta[case["case_id"]] = {"kind": "run", "status": best.get("status"), "row": best}
        return cases, meta

    bad_examples: List[Tuple[Mapping[str, Any], Mapping[str, Any]]] = []
    good_examples: List[Tuple[Mapping[str, Any], Mapping[str, Any]]] = []
    for row in rows:
        for example in row.get("examples") or []:
            if not isinstance(example, Mapping):
                continue
            y_true = example.get("y_true")
            y_pred = example.get("y_pred")
            if y_true is None or y_pred is None:
                continue
            if str(y_true) != str(y_pred):
                bad_examples.append((row, example))
            else:
                good_examples.append((row, example))

    if bad_examples:
        bad_examples = _dedupe_examples(bad_examples)
        good_examples = _dedupe_examples(good_examples)
        bad_examples.sort(key=lambda item: _abs_score(item[1]))
        bad_examples = bad_examples[:CASE_LIMIT]
        bad_scores = [_score(example) for _, example in bad_examples if _score(example) is not None]
        pivot = st.median(bad_scores) if bad_scores else 0.0
        good_examples.sort(key=lambda item: abs((_score(item[1]) or 0.0) - pivot))
        good_examples = good_examples[:CASE_LIMIT]
        for row, example in bad_examples:
            case = _example_case(cases, run_id, row, example, kind="bad")
            cases.append(case)
            meta[case["case_id"]] = {"kind": "example", "example": example, "row": row}
        for row, example in good_examples:
            case = _example_case(cases, run_id, row, example, kind="good")
            cases.append(case)
            meta[case["case_id"]] = {"kind": "example", "example": example, "row": row}
        return cases, meta

    if good_examples:
        good_examples = _dedupe_examples(good_examples)[:CASE_LIMIT]
        for row, example in good_examples:
            case = _example_case(cases, run_id, row, example, kind="good")
            cases.append(case)
            meta[case["case_id"]] = {"kind": "example", "example": example, "row": row}
        return cases, meta

    # 没有失败 run、没有误分类样例：只记录好例，不强行制造坏例。
    best = _best_row(rows, metric)
    if best is not None:
        case = _run_case(cases, run_id, best, metric, kind="good")
        cases.append(case)
        meta[case["case_id"]] = {"kind": "run", "status": best.get("status"), "row": best}
    return cases, meta


def _dedupe_examples(
    examples: Sequence[Tuple[Mapping[str, Any], Mapping[str, Any]]]
) -> List[Tuple[Mapping[str, Any], Mapping[str, Any]]]:
    """同一个 example 跨 seed 重复时不重复选，保留首次出现。"""
    seen = set()
    unique: List[Tuple[Mapping[str, Any], Mapping[str, Any]]] = []
    for row, example in examples:
        key = (
            str(example.get("example_id")),
            str(example.get("y_true")),
            str(example.get("y_pred")),
            str(example.get("score")),
        )
        if key in seen:
            continue
        seen.add(key)
        unique.append((row, example))
    return unique


def _score(example: Mapping[str, Any]) -> Optional[float]:
    value = example.get("score")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _abs_score(example: Mapping[str, Any]) -> float:
    value = _score(example)
    return abs(value) if value is not None else float("inf")


def _case_id(cases: Sequence[Mapping[str, Any]]) -> str:
    return f"case-{len(cases) + 1:03d}"


def _source(row: Mapping[str, Any], run_id: str) -> Dict[str, Any]:
    source: Dict[str, Any] = {
        "run_id": run_id,
        "cell_id": str(row.get("cell_id") or "c00"),
        "record": int(row.get("_line") or 1),
        "path": str(row.get("_path") or "experiment/raw"),
    }
    if isinstance(row.get("seed"), int):
        source["seed"] = int(row["seed"])
    return source


def _example_case(
    cases: Sequence[Mapping[str, Any]],
    run_id: str,
    row: Mapping[str, Any],
    example: Mapping[str, Any],
    kind: str,
) -> Dict[str, Any]:
    score = _score(example)
    example_id = str(example.get("example_id") or "")
    if kind == "bad":
        observation = (
            f"example {example_id}: y_true={example.get('y_true')}, "
            f"y_pred={example.get('y_pred')}, score={score}"
        )
        expectation = f"应预测为 {example.get('y_true')}"
        gap = "误分类；分数越接近 0 越接近决策边界"
    else:
        observation = (
            f"example {example_id}: y_true={example.get('y_true')}, "
            f"y_pred={example.get('y_pred')}, score={score}"
        )
        expectation = f"应预测为 {example.get('y_true')}"
        gap = "作为对照：与坏例分数最接近但预测正确"
    return {
        "case_id": _case_id(cases),
        "kind": kind,
        "source": _source(row, run_id),
        "observation": observation,
        "expectation": expectation,
        "gap": gap,
        "selection_rule": (
            "坏例：y_true != y_pred，按 |score| 升序取前 3；"
            "好例：y_true == y_pred，按与坏例 score 中位数的距离升序取前 3"
        ),
        "evidence": [f"{row.get('_path')}:{row.get('_line')}"],
        "linked_issues": [],
        "exploratory": True,
        "created_at": now_iso(),
    }


def _run_case(
    cases: Sequence[Mapping[str, Any]],
    run_id: str,
    row: Mapping[str, Any],
    metric: str,
    kind: str,
) -> Dict[str, Any]:
    value = _metric_value(row, metric, baseline=False)
    baseline = _metric_value(row, metric, baseline=True)
    status = row.get("status")
    if kind == "bad":
        observation = f"{metric}={value}, status={status}"
        expectation = f"{metric} >= {baseline}" if baseline is not None else f"{metric} 正常"
        gap = "运行失败或低于最佳 seed（相对对照，不等于统计显著）"
    else:
        observation = f"{metric}={value}, status={status}"
        expectation = f"{metric} >= {baseline}" if baseline is not None else f"{metric} 正常"
        gap = "作为对照：同一协议下表现最好的 run"
    return {
        "case_id": _case_id(cases),
        "kind": kind,
        "source": _source(row, run_id),
        "observation": observation,
        "expectation": expectation,
        "gap": gap,
        "selection_rule": (
            "按 primary metric 排序：最差 run 作为坏例，最好 run 作为好例"
        ),
        "evidence": [f"{row.get('_path')}:{row.get('_line')}"],
        "linked_issues": [],
        "exploratory": True,
        "created_at": now_iso(),
    }


def _best_row(
    rows: Sequence[Mapping[str, Any]], metric: str
) -> Optional[Mapping[str, Any]]:
    scored = [(row, _metric_value(row, metric, baseline=False)) for row in rows]
    scored = [(row, value) for row, value in scored if value is not None]
    return max(scored, key=lambda item: item[1])[0] if scored else None


def _worst_row(
    rows: Sequence[Mapping[str, Any]], metric: str
) -> Optional[Mapping[str, Any]]:
    scored = [(row, _metric_value(row, metric, baseline=False)) for row in rows]
    scored = [(row, value) for row, value in scored if value is not None]
    return min(scored, key=lambda item: item[1])[0] if scored else None


def _feedback(
    action: str,
    target: str,
    verification: str,
    scope: str,
    requires_plan_revision: bool,
    expected_effect: str = "",
    status: str = "proposed",
) -> Dict[str, Any]:
    return {
        "action": action,
        "target": target,
        "verification": verification,
        "expected_effect": expected_effect,
        "scope": scope,
        "requires_plan_revision": requires_plan_revision,
        "status": status,
    }


def _build_factors(
    cases: Sequence[Mapping[str, Any]],
    meta: Mapping[str, Mapping[str, Any]],
    rows: Sequence[Mapping[str, Any]],
    metric: str,
    sensitivity: Mapping[str, Any],
    protocol: Mapping[str, Any],
    baseline_cell: Optional[str] = None,
) -> List[Dict[str, Any]]:
    bad = [c for c in cases if c["kind"] == "bad"]
    good = [c for c in cases if c["kind"] == "good"]
    if not bad or not good:
        return []

    factors: List[Dict[str, Any]] = []
    failed_meta = [
        meta[c["case_id"]]
        for c in bad
        if meta.get(c["case_id"], {}).get("status") not in (None, "ok")
    ]
    if failed_meta:
        status = str(failed_meta[0].get("status") or "error")
        level = "environment" if status == "timeout" else "data" if status == "empty" else "code"
        factor = _factor(
            factors,
            statement=f"至少一个 cell 未能完成（status={status}）",
            level=level,
            mechanism="失败的 run 没有产出有效指标，会改变样本量与配对结构",
            supports=[c["case_id"] for c in bad if meta.get(c["case_id"], {}).get("status") not in (None, "ok")],
            controls=[c["case_id"] for c in good],
            confidence="high",
            status="exploratory",
            evidence=[bad[0]["evidence"][0], "analysis/stats.json#/completeness"],
            falsification="修复失败 cell 后按同一协议重跑；若失败消失且指标稳定，则原因确认",
            feedback=_feedback(
                action="修复失败 cell 并按同一协议重跑，记录每次尝试",
                target="experiment/raw/",
                verification="该 cell 的 status 变为 ok，manifest 的 n_runs 与 raw 行数一致",
                scope="experiment",
                requires_plan_revision=False,
                expected_effect="失败率降为 0，配对样本恢复完整",
            ),
            metric=metric,
        )
        factors.append(factor)

    example_bad = [
        (c, meta[c["case_id"]]["example"])
        for c in bad
        if meta.get(c["case_id"], {}).get("kind") == "example"
    ]
    if example_bad:
        false_negatives = sum(
            1
            for _, example in example_bad
            if str(example.get("y_true")) == "1" and str(example.get("y_pred")) == "0"
        )
        share = false_negatives / len(example_bad)
        if share >= FALSE_NEGATIVE_SHARE:
            positives = _positive_share(rows)
            factor = _factor(
                factors,
                statement="固定阈值在类别不平衡下系统性产生假阴性",
                level="analysis",
                mechanism=(
                    f"坏例中 {false_negatives}/{len(example_bad)} 为假阴性；"
                    f"评测样本少数类占比约 {positives:.0%}，固定阈值没有按类别调整"
                ),
                supports=[c["case_id"] for c, _ in example_bad],
                controls=[c["case_id"] for c in good],
                confidence="high" if len(example_bad) >= 2 and len(good) >= 2 else "medium",
                status="exploratory",
                evidence=[
                    example_bad[0][0]["evidence"][0],
                    f"analysis/stats.json#/descriptive/{metric}",
                ],
                falsification=(
                    "在同一测试集上做阈值扫描；若最优阈值与协议阈值一致且假阴性不减少，"
                    "则该因子不成立"
                ),
                feedback=_feedback(
                    action="在新 revision 中预注册阈值选择规则与少数类召回诊断",
                    target="plan/protocol.json#/statistics",
                    verification="新 revision 的假阴性数下降且 macro-F1 不降低",
                    scope="plan",
                    requires_plan_revision=True,
                    expected_effect="minority recall 提升，macro-F1 不降",
                ),
                metric=metric,
            )
            factors.append(factor)

    diffs = _paired_diffs(rows, metric, baseline_cell)
    if diffs and not sensitivity.get("stable", True):
        factor = _factor(
            factors,
            statement="seed 级波动与效应量同量级，结论对 seed 选择敏感",
            level="analysis",
            mechanism="留一 seed 后差异方向发生翻转，说明估计不稳定",
            supports=[bad[0]["case_id"]],
            controls=[good[0]["case_id"]],
            confidence="medium",
            status="exploratory",
            evidence=["analysis/stats.json#/sensitivity", "analysis/stats.json#/hypotheses"],
            falsification="增加 seed 数并重算 CI；若方向稳定且 CI 不跨 0，则不成立",
            feedback=_feedback(
                action="在新 revision 中增加 seed 数，并在报告中给出 seed 级 CI",
                target="plan/protocol.json#/execution/seeds",
                verification="新增 seed 后方向稳定且 CI 宽度可接受",
                scope="plan",
                requires_plan_revision=True,
                expected_effect="结论对 seed 选择不再敏感",
            ),
            metric=metric,
        )
        factors.append(factor)

    if not factors:
        factors.append(
            _factor(
                factors,
                statement="在当前抽样规则下未发现可复现的异常因子",
                level="scientific",
                mechanism="坏例与好例的差异没有形成一致模式，可能只是抽样波动",
                supports=[bad[0]["case_id"]],
                controls=[good[0]["case_id"]],
                confidence="low",
                status="exploratory",
                evidence=[bad[0]["evidence"][0], good[0]["evidence"][0]],
                falsification="扩大 seed 或样本后重新选样；若出现一致模式则不成立",
                feedback=_feedback(
                    action="无需改动；保留当前协议并扩大样本复核",
                    target="analysis/report.md",
                    verification="更大样本下结论与当前一致",
                    scope="experiment",
                    requires_plan_revision=False,
                    expected_effect="确认当前结果不是抽样偶然",
                    status="no_action",
                ),
                metric=metric,
            )
        )
    return factors


def _positive_share(rows: Sequence[Mapping[str, Any]]) -> float:
    values = []
    for row in rows:
        for example in row.get("examples") or []:
            if isinstance(example, Mapping) and example.get("y_true") is not None:
                values.append(1 if str(example.get("y_true")) == "1" else 0)
    return sum(values) / len(values) if values else 0.0


def _factor(
    factors: Sequence[Mapping[str, Any]],
    *,
    statement: str,
    level: str,
    mechanism: str,
    supports: Sequence[str],
    controls: Sequence[str],
    confidence: str,
    status: str,
    evidence: Sequence[str],
    falsification: str,
    feedback: Mapping[str, Any],
    metric: str,
) -> Dict[str, Any]:
    return {
        "factor_id": f"fac-{len(factors) + 1:03d}",
        "statement": statement,
        "level": level,
        "mechanism": mechanism,
        "supports": list(supports),
        "controls": list(controls),
        "confidence": confidence,
        "status": status,
        "evidence": list(evidence),
        "falsification": falsification,
        "feedback": dict(feedback),
        "human_confirmed": False,
        "created_at": now_iso(),
    }


# ---------------------------------------------------------------------------
# LLM 辅助叙述（只改措辞，不改数值/证据/状态）


def _enrich_factors(
    factors: List[Dict[str, Any]],
    cases: Sequence[Mapping[str, Any]],
    hypotheses: Sequence[Mapping[str, Any]],
    manifest: Mapping[str, Any],
    metric: str,
    narrator: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    if not factors:
        return {"used": False, "reason": "no factors"}

    payload = {
        "run_id": manifest.get("run_id"),
        "primary_metric": metric,
        "hypotheses": [
            {
                "id": item.get("id"),
                "outcome": item.get("outcome"),
                "mean_diff": item.get("mean_diff"),
                "p_value": item.get("p_value"),
                "ci95": item.get("ci95"),
            }
            for item in hypotheses
        ],
        "cases": [
            {
                "case_id": item.get("case_id"),
                "kind": item.get("kind"),
                "observation": item.get("observation"),
                "gap": item.get("gap"),
            }
            for item in list(cases)[:6]
        ],
        "factors": [
            {
                "factor_id": item.get("factor_id"),
                "statement": item.get("statement"),
                "level": item.get("level"),
                "mechanism": item.get("mechanism"),
                "confidence": item.get("confidence"),
                "status": item.get("status"),
                "falsification": item.get("falsification"),
                "feedback": {
                    "action": (item.get("feedback") or {}).get("action"),
                    "target": (item.get("feedback") or {}).get("target"),
                    "verification": (item.get("feedback") or {}).get("verification"),
                    "estimated_effect": (item.get("feedback") or {}).get("expected_effect"),
                },
            }
            for item in factors
        ],
    }

    runner = narrator or _default_narrator
    try:
        response = runner(payload)
    except Exception as exc:  # LLM 不可用不应让 DIAG 失败
        return {"used": False, "reason": f"{type(exc).__name__}: {exc}"}

    updates = response.get("factors") if isinstance(response, Mapping) else None
    if not isinstance(updates, list):
        return {"used": False, "reason": "narrator returned no factors list"}

    by_id = {factor["factor_id"]: factor for factor in factors}
    changed = 0
    for item in updates:
        if not isinstance(item, Mapping):
            continue
        factor = by_id.get(str(item.get("factor_id") or ""))
        if factor is None:
            continue
        for key in ("statement", "mechanism", "falsification"):
            merged = _safe_narrative(factor.get(key), item.get(key))
            if merged is not None:
                factor[key] = merged
                changed += 1
        feedback = item.get("feedback")
        if isinstance(feedback, Mapping):
            for key in ("action", "verification", "expected_effect"):
                merged = _safe_narrative(
                    (factor.get("feedback") or {}).get(key), feedback.get(key)
                )
                if merged is not None:
                    factor["feedback"][key] = merged
                    changed += 1
    return {"used": changed > 0, "changed_fields": changed}


def _safe_narrative(original: Any, candidate: Any) -> Optional[str]:
    """只接受不丢失原文数字的改写；否则回退到确定性文本。"""
    if not isinstance(candidate, str):
        return None
    text = candidate.strip()
    if len(text) < 8:
        return None
    original_numbers = set(_number_tokens(str(original or "")))
    if original_numbers - set(_number_tokens(text)):
        return None
    return text


def _number_tokens(text: str) -> List[str]:
    return re.findall(r"\d+(?:\.\d+)?%?", text)


def _default_narrator(payload: Mapping[str, Any]) -> Dict[str, Any]:
    cfg = llm.config_from_env()
    if not llm.is_configured(cfg):
        raise llm.LLMError("SCIENTIST_LLM_* is not configured")
    messages = [
        {
            "role": "system",
            "content": (
                "You are the DIAG narrator of an AI scientist pipeline. "
                "Rewrite factor statements, mechanisms, falsification checks and "
                "feedback wording in clear Chinese. Hard rules: do not change any "
                "number, evidence path, factor status, confidence, supports or "
                "controls; do not claim the feedback was applied; keep every "
                "feedback status as proposed/no_action. Return JSON only: "
                '{"factors":[{"factor_id":"fac-001","statement":"...",'
                '"mechanism":"...","falsification":"...","feedback":'
                '{"action":"...","verification":"...","expected_effect":"..."}}]}'
            ),
        },
        {
            "role": "user",
            "content": json.dumps(payload, ensure_ascii=False),
        },
    ]
    return llm.chat_json(messages, cfg=cfg, enable_thinking=False)


def _build_issues(
    completeness: Mapping[str, Any],
    assumptions: Sequence[Mapping[str, Any]],
    hypotheses: Sequence[Mapping[str, Any]],
    cases: Sequence[Mapping[str, Any]],
    rows: Sequence[Mapping[str, Any]],
    metric: str,
) -> List[Dict[str, Any]]:
    issues: List[Dict[str, Any]] = []

    def add(
        root_cause: str,
        severity: str,
        evidence: Sequence[str],
        impact: str,
        action: str,
        retryable: bool,
        learnable: bool,
        needs_rerun: bool = False,
        rerun_cells: Optional[Sequence[str]] = None,
        scientific_outcome: Optional[str] = None,
    ) -> None:
        issue: Dict[str, Any] = {
            "issue_id": f"iss-{len(issues) + 1:03d}",
            "root_cause": root_cause,
            "retryable": retryable,
            "learnable": learnable,
            "severity": severity,
            "evidence": list(evidence) or ["analysis/stats.json"],
            "impact": impact,
            "action": action,
            "needs_rerun": needs_rerun,
            "rerun_cells": list(rerun_cells or []),
        }
        if root_cause == "scientific":
            issue["scientific_outcome"] = scientific_outcome or "inconclusive"
        issues.append(issue)

    if not completeness.get("ok", True):
        problems = completeness.get("problems") or []
        cells = sorted({cell for problem in problems for cell in problem.get("cells") or [] if cell})
        kinds = {problem.get("kind") for problem in problems}
        root = "configuration" if kinds & {"protocol_match", "protocol_sha1"} else "data"
        add(
            root,
            "major",
            ["experiment/manifest.json", "experiment/raw/"],
            "; ".join(str(problem.get("detail")) for problem in problems) or "manifest 与 raw 不一致",
            "按 manifest 补齐缺失的 cell/seed 并重跑；保留每次尝试记录",
            True,
            False,
            needs_rerun=True,
            rerun_cells=cells or ["c01"],
        )

    if not any(row.get("examples") for row in rows):
        add(
            "data",
            "minor",
            ["experiment/raw/"],
            "raw 中没有逐样本记录，无法选坏例/好例",
            "在实验脚本中逐样本记录 y_true/y_pred/score，再重跑受影响 cell",
            True,
            False,
            needs_rerun=True,
            rerun_cells=sorted({str(row.get("cell_id")) for row in rows if row.get("cell_id")}) or ["c01"],
        )

    for assumption in assumptions:
        if not assumption.get("met") and assumption.get("fallback"):
            add(
                "analysis",
                "minor",
                ["analysis/stats.json#/assumptions"],
                f"前提不满足（n={assumption.get('n')}），已回退到 {assumption.get('fallback')}",
                "在 protocol.statistics 中预注册小样本/零方差处理规则，并同时报告回退检验",
                False,
                False,
            )

    for hypothesis in hypotheses:
        if hypothesis.get("outcome") in ("not_supported", "inconclusive"):
            outcome = "negative" if hypothesis.get("outcome") == "not_supported" else "inconclusive"
            add(
                "scientific",
                "major",
                ["analysis/stats.json#/hypotheses", f"experiment/raw/*.jsonl"],
                f"{hypothesis.get('id')} 的效应量为 {hypothesis.get('mean_diff'):.4g}，"
                f"p={hypothesis.get('p_value')}，不能支持原假设",
                f"如实报告为 {outcome}；不得仅为获得显著结果而重跑",
                False,
                False,
                scientific_outcome=outcome,
            )
    return issues


def _link_cases_to_issues(
    cases: List[Dict[str, Any]], issues: Sequence[Mapping[str, Any]]
) -> None:
    data_issue = next(
        (issue["issue_id"] for issue in issues if issue.get("root_cause") == "data"),
        None,
    )
    if not data_issue:
        return
    for case in cases:
        case["linked_issues"] = [data_issue]


# ---------------------------------------------------------------------------
# 门禁


def _checks(
    completeness: Mapping[str, Any],
    descriptive: Mapping[str, Any],
    assumptions: Sequence[Mapping[str, Any]],
    hypotheses: Sequence[Mapping[str, Any]],
    correction: Mapping[str, Any],
    sensitivity: Mapping[str, Any],
    cases: Sequence[Mapping[str, Any]],
    factors: Sequence[Mapping[str, Any]],
    issues: Sequence[Mapping[str, Any]],
) -> List[Check]:
    bad = [case for case in cases if case.get("kind") == "bad"]
    good = [case for case in cases if case.get("kind") == "good"]
    checks = [
        Check("DIAG-COMPLETE", bool(completeness.get("ok")),
              detail=f"runs={completeness.get('actual_runs')}/{completeness.get('expected_runs')}"),
        Check(
            "DIAG-DESCRIPTIVE",
            all(item.get("n", 0) > 0 for item in descriptive.values()) and bool(descriptive),
            detail=f"{len(descriptive)} metric(s)",
        ),
        Check(
            "DIAG-ASSUMPTION",
            bool(assumptions) and all(
                item.get("met") or item.get("fallback") for item in assumptions
            ),
            detail=assumptions[0].get("test", "") if assumptions else "no assumptions recorded",
        ),
        Check(
            "DIAG-EFFECT",
            bool(hypotheses) and all(
                item.get("effect_size") is not None and item.get("ci95")
                for item in hypotheses
            ),
            detail=f"{len(hypotheses)} hypothesis(es)",
        ),
        Check(
            "DIAG-CORRECTION",
            bool(correction.get("ok")),
            detail=f"requested={correction.get('requested')}, used={correction.get('used')}",
        ),
        Check(
            "DIAG-SENSITIVITY",
            bool(sensitivity.get("checks")),
            severity="warn",
            detail="; ".join(str(c.get("name")) for c in sensitivity.get("checks") or []),
        ),
        Check(
            "DIAG-CASES",
            bool(good)
            and (not bad or bool(good))
            and all(
                case.get("selection_rule") and case.get("evidence") for case in cases
            ),
            detail=(
                f"bad={len(bad)}, good={len(good)}"
                if bad
                else f"no bad case; good={len(good)} (all runs passed)"
            ),
        ),
        Check(
            "DIAG-FACTORS",
            (not factors and not bad)
            or (
                bool(factors)
                and all(
                    factor.get("supports")
                    and factor.get("controls")
                    and factor.get("falsification")
                    and factor.get("evidence")
                    for factor in factors
                )
            ),
            detail=f"{len(factors)} factor(s)" if factors else "no anomaly -> no factor required",
        ),
        Check(
            "DIAG-FEEDBACK",
            (not factors and not bad)
            or (
                bool(factors)
                and all(
                    factor.get("feedback", {}).get("status") in ("proposed", "no_action")
                    and factor.get("feedback", {}).get("target")
                    and factor.get("feedback", {}).get("verification")
                    for factor in factors
                )
            ),
            detail=f"{len(factors)} feedback(s)" if factors else "no anomaly -> no feedback required",
        ),
        Check(
            "DIAG-NO-HARK",
            all(
                factor.get("status") == "exploratory"
                or bool(factor.get("hypothesis_ref"))
                for factor in factors
            ),
            detail="all post-hoc factors are exploratory",
        ),
        Check(
            "DIAG-HUMAN-CONFIRM",
            all(
                factor.get("feedback", {}).get("status") in ("proposed", "no_action")
                and factor.get("human_confirmed") is False
                for factor in factors
            ),
            detail="feedback is proposal-only",
        ),
        Check(
            "DIAG-ATTRIBUTION",
            all(
                issue.get("root_cause")
                and isinstance(issue.get("retryable"), bool)
                and isinstance(issue.get("learnable"), bool)
                and issue.get("evidence")
                and (
                    issue.get("root_cause") != "scientific"
                    or issue.get("scientific_outcome") in ("negative", "inconclusive")
                )
                for issue in issues
            ),
            detail=f"{len(issues)} issue(s)",
        ),
        Check(
            "DIAG-ACTIONABLE",
            all(
                len(str(issue.get("action") or "")) >= 8
                and not any(word in str(issue.get("action")) for word in GENERIC_ACTIONS)
                for issue in issues
            ),
            detail=f"{len(issues)} issue action(s)",
        ),
        Check(
            "DIAG-EXPLORATORY",
            all(isinstance(item.get("exploratory"), bool) for item in hypotheses)
            and all(factor.get("status") in ("confirmatory", "exploratory") for factor in factors),
            detail="confirmatory/exploratory labels present",
        ),
        Check(
            "DIAG-NEGATIVE",
            all(
                issue.get("root_cause") != "scientific"
                or issue.get("scientific_outcome") in ("negative", "inconclusive")
                for issue in issues
            ),
            detail="negative results are preserved",
        ),
    ]
    return checks


# ---------------------------------------------------------------------------
# 报告


def _render_report(
    manifest: Mapping[str, Any],
    protocol: Mapping[str, Any],
    stats: Mapping[str, Any],
    cases: Sequence[Mapping[str, Any]],
    factors: Sequence[Mapping[str, Any]],
    issues: Sequence[Mapping[str, Any]],
) -> str:
    lines: List[str] = [
        "# Error Analysis Report",
        "",
        f"- run_id: `{manifest.get('run_id')}`",
        f"- protocol_sha1: `{stats.get('protocol_sha1')}`",
        f"- primary metric: `{stats.get('primary_metric')}`",
        f"- generated_at: {stats.get('generated_at')}",
        "",
        "## 1. 数据质量",
        "",
        f"- expected/actual runs: {stats['completeness'].get('expected_runs')}/"
        f"{stats['completeness'].get('actual_runs')}",
        f"- completeness ok: {stats['completeness'].get('ok')}",
    ]
    for problem in stats["completeness"].get("problems") or []:
        lines.append(f"- [{problem.get('kind')}] {problem.get('detail')}")
    lines += ["", "## 2. 描述统计", "", "| metric | n | mean | std | median | IQR | missing |", "|---|---:|---:|---:|---:|---:|---:|"]
    for name, item in stats.get("descriptive", {}).items():
        lines.append(
            f"| {name} | {item['n']} | {item['mean']:.4g} | {item['std']:.4g} | "
            f"{item['median']:.4g} | {item['iqr']:.4g} | {item['missing_rate']:.0%} |"
        )
    lines += ["", "## 3. 前提检查", ""]
    for item in stats.get("assumptions") or []:
        lines.append(
            f"- {item.get('test')}: n={item.get('n')}, met={item.get('met')}, "
            f"fallback={item.get('fallback') or 'none'}"
        )
        if item.get("note"):
            lines.append(f"  - note: {item.get('note')}")
    lines += ["", "## 4. 主检验", "", "| H | metric | mean diff | 95% CI | p | adjusted p | outcome |", "|---|---|---:|---|---:|---:|---|"]
    for item in stats.get("hypotheses") or []:
        ci = item.get("ci95") or [float("nan"), float("nan")]
        lines.append(
            f"| {item['id']} | {item['metric']} | {item['mean_diff']:.4g} | "
            f"[{ci[0]:.4g}, {ci[1]:.4g}] | {item.get('p_value')} | "
            f"{item.get('p_adjusted')} | {item.get('outcome')} |"
        )
    lines += ["", "## 5. 敏感性分析", ""]
    for item in stats.get("sensitivity", {}).get("checks") or []:
        lines.append(f"- {item.get('name')}: {json.dumps(item, ensure_ascii=False)}")
    lines += ["", "## 6. 坏例 / 好例", "", "| case | kind | cell | seed | observation |", "|---|---|---|---:|---|"]
    for case in cases:
        source = case.get("source") or {}
        lines.append(
            f"| {case['case_id']} | {case['kind']} | {source.get('cell_id')} | "
            f"{source.get('seed', '-')} | {case.get('observation')} |"
        )
    lines += ["", "## 7. 因子", "", "| factor | level | confidence | statement | supports | controls |", "|---|---|---|---|---|---|"]
    for factor in factors:
        lines.append(
            f"| {factor['factor_id']} | {factor['level']} | {factor['confidence']} | "
            f"{factor['statement']} | {', '.join(factor['supports'])} | "
            f"{', '.join(factor['controls'])} |"
        )
    lines += ["", "## 8. 反馈（只提议）", "", "| factor | action | target | verification | status |", "|---|---|---|---|---|"]
    for factor in factors:
        feedback = factor.get("feedback") or {}
        lines.append(
            f"| {factor['factor_id']} | {feedback.get('action')} | {feedback.get('target')} | "
            f"{feedback.get('verification')} | {feedback.get('status')} |"
        )
    lines += ["", "## 9. 问题", "", "| issue | root_cause | severity | action |", "|---|---|---|---|"]
    for issue in issues:
        lines.append(
            f"| {issue['issue_id']} | {issue['root_cause']} | {issue['severity']} | {issue['action']} |"
        )
    lines += [
        "",
        "## 10. 说明",
        "",
        "- 坏例/好例是事后选样，`exploratory=true`；因子均为 `exploratory`，未冒充预注册结论。",
        "- 反馈状态只有 `proposed`/`no_action`；人工确认记录在 `analysis/confirmations.md`。",
        "- 本阶段未重跑实验、未修改协议或代码。",
        "",
    ]
    return "\n".join(lines)


def _ensure_confirmations(path: Path) -> None:
    if path.exists():
        return
    path.write_text(
        "# Confirmations\n\n"
        "| factor_id | decision | reviewer | date | linked_revision | note |\n"
        "|---|---|---|---|---|---|\n",
        encoding="utf-8",
    )
