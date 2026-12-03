# -*- coding: utf-8 -*-
"""Acceptance checks for the DIAG stage on the pilot fixture.

Usage (from the repository root):

    py evals/exp_pilot/verify_diag.py
    py evals/exp_pilot/verify_diag.py --llm   # also test LLM narration

The script copies the pilot inputs to a temporary directory, runs DiagStage,
and checks: gates, schemas, cases/factors/feedback, frozen inputs, confirmation
preservation, and that a negative result is preserved instead of being rerun.

Exit code 0 means every check passed; 1 means at least one check failed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Tuple

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from scientist_core.capabilities import llm  # noqa: E402
from scientist_core.contracts.loader import (  # noqa: E402
    load_task,
    validate_jsonl,
)
from scientist_core.stages.base import StageContext, derive_verdict  # noqa: E402
from scientist_core.stages.diag import DiagStage  # noqa: E402

PILOT = Path(__file__).resolve().parent


class Report:
    def __init__(self) -> None:
        self.rows: List[Tuple[bool, str, str]] = []

    def add(self, ok: bool, name: str, detail: str = "") -> None:
        self.rows.append((ok, name, detail))

    def render(self) -> str:
        width = max(len(name) for _, name, _ in self.rows) if self.rows else 0
        lines = ["DIAG verification", ""]
        for ok, name, detail in self.rows:
            mark = "ok  " if ok else "FAIL"
            lines.append(f"[{mark}] {name:<{width}}  {detail}".rstrip())
        passed = sum(1 for ok, _, _ in self.rows if ok)
        lines += ["", f"{passed}/{len(self.rows)} checks passed"]
        return "\n".join(lines)

    def ok(self) -> bool:
        return all(ok for ok, _, _ in self.rows)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _snapshot(root: Path) -> Dict[str, str]:
    return {
        path.relative_to(root).as_posix(): _sha256(path)
        for folder in ("experiment", "plan")
        for path in (root / folder).rglob("*")
        if path.is_file()
    }


def _copy_inputs(dst: Path) -> None:
    for name in ("task.yaml", "plan", "experiment"):
        source = PILOT / name
        target = dst / name
        if source.is_dir():
            shutil.copytree(source, target)
        elif source.is_file():
            shutil.copyfile(source, target)
    shutil.rmtree(dst / "experiment" / "logs", ignore_errors=True)
    # 试点目录里可能残留上次的分析结果；验收从干净状态开始。
    shutil.rmtree(dst / "analysis", ignore_errors=True)


def _run(root: Path, narrator=None):
    ctx = StageContext(run_dir=root, task=load_task(root / "task.yaml"), state={})
    result = DiagStage(narrator=narrator).run(ctx)
    return result, derive_verdict(result.checks)


def _read_jsonl(path: Path) -> List[Dict[str, Any]]:
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows


def _no_narration(_payload):
    raise RuntimeError("narration disabled in verification")


def _check_stage(report: Report, root: Path) -> None:
    before = _snapshot(root)
    result, verdict = _run(root, narrator=_no_narration)
    after = _snapshot(root)
    analysis = root / "analysis"

    report.add(verdict == "PASS", "verdict", verdict)
    failed = [check.id for check in result.checks if not check.ok]
    report.add(not failed, "gates", f"{len(result.checks)} checks" if not failed else ",".join(failed))

    names = ("report.md", "stats.json", "issues.jsonl", "cases.jsonl", "factors.jsonl", "confirmations.md")
    missing = [name for name in names if not (analysis / name).is_file()]
    report.add(not missing, "artifacts", "all present" if not missing else ",".join(missing))

    counts = {}
    schema_errors = []
    for name, artifact in (("issues.jsonl", "issue"), ("cases.jsonl", "case"), ("factors.jsonl", "factor")):
        try:
            counts[artifact] = validate_jsonl(analysis / name, artifact)
        except Exception as exc:
            schema_errors.append(f"{name}: {exc}")
            counts[artifact] = 0
    report.add(not schema_errors, "schemas", "issue/case/factor valid" if not schema_errors else schema_errors[0])

    cases = _read_jsonl(analysis / "cases.jsonl")
    bad = [case for case in cases if case.get("kind") == "bad"]
    good = [case for case in cases if case.get("kind") == "good"]
    cases_ok = bool(bad) and bool(good) and all(
        case.get("selection_rule") and case.get("evidence") for case in cases
    )
    report.add(cases_ok, "cases", f"bad={len(bad)}, good={len(good)}")

    factors = _read_jsonl(analysis / "factors.jsonl")
    factors_ok = bool(factors) and all(
        factor.get("supports")
        and factor.get("controls")
        and factor.get("falsification")
        and factor.get("feedback", {}).get("status") in ("proposed", "no_action")
        and factor.get("feedback", {}).get("target")
        and factor.get("feedback", {}).get("verification")
        and factor.get("status") == "exploratory"
        and factor.get("human_confirmed") is False
        for factor in factors
    )
    report.add(factors_ok, "factors/feedback", f"{len(factors)} factor(s), proposal-only")

    report.add(before == after, "frozen inputs", "experiment/ and plan/ unchanged")

    confirmations = analysis / "confirmations.md"
    confirmation = "# Confirmations\n\n| fac-001 | adopted | human | 2026-12-03 | rev-2 |\n"
    confirmations.write_text(confirmation, encoding="utf-8")
    _run(root, narrator=_no_narration)
    report.add(confirmations.read_text(encoding="utf-8") == confirmation, "confirmations", "human edit preserved")


def _check_negative(report: Report) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        _copy_inputs(root)
        raw = root / "experiment" / "raw" / "c01.jsonl"
        rows = _read_jsonl(raw)
        for row in rows:
            baseline = (row.get("baseline_metrics") or {}).get("macro_f1", 0.4)
            row.setdefault("metrics", {})["macro_f1"] = float(baseline) - 0.1
        raw.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")

        _, verdict = _run(root, narrator=_no_narration)
        issues = _read_jsonl(root / "analysis" / "issues.jsonl")
        scientific = [issue for issue in issues if issue.get("root_cause") == "scientific"]
        ok = (
            verdict == "PASS"
            and len(scientific) == 1
            and scientific[0].get("scientific_outcome") == "negative"
            and scientific[0].get("retryable") is False
            and scientific[0].get("needs_rerun") is False
        )
        report.add(ok, "negative result", "scientific=negative, not rerun")


def _check_narration(report: Report) -> None:
    cfg = llm.config_from_env()
    if not llm.is_configured(cfg):
        report.add(True, "llm narration", "skipped: SCIENTIST_LLM_* not configured")
        return
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        _copy_inputs(root)
        _, verdict = _run(root)
        if verdict != "PASS":
            report.add(False, "llm narration", "stage did not pass")
            return
        stats = json.loads((root / "analysis" / "stats.json").read_text(encoding="utf-8"))
        narrative = stats.get("narrative") or {}
        factors = _read_jsonl(root / "analysis" / "factors.jsonl")
        ok = bool(factors) and all(
            factor.get("status") == "exploratory" and factor.get("human_confirmed") is False
            for factor in factors
        )
        report.add(ok, "llm narration", json.dumps(narrative, ensure_ascii=False))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--llm", action="store_true", help="also test LLM narration (uses SCIENTIST_LLM_*)")
    args = parser.parse_args()

    report = Report()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        _copy_inputs(root)
        report.add(True, "fixture", "pilot inputs copied to a temp run")
        _check_stage(report, root)

    _check_negative(report)
    if args.llm:
        _check_narration(report)

    print(report.render())
    return 0 if report.ok() else 1


if __name__ == "__main__":
    raise SystemExit(main())
