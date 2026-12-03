# -*- coding: utf-8 -*-
"""Run the DIAG stage on the pilot fixture and print the gate verdict.

Usage (from the repository root):

    py evals/exp_pilot/run_diag.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from scientist_core.contracts.loader import load_task  # noqa: E402
from scientist_core.stages.base import StageContext, derive_verdict  # noqa: E402
from scientist_core.stages.diag import DiagStage  # noqa: E402

PILOT = Path(__file__).resolve().parent


def main() -> int:
    ctx = StageContext(run_dir=PILOT, task=load_task(PILOT / "task.yaml"), state={})
    result = DiagStage().run(ctx)
    verdict = derive_verdict(result.checks)

    print(
        json.dumps(
            {
                "verdict": verdict,
                "checks": [
                    {"id": c.id, "ok": c.ok, "detail": c.detail} for c in result.checks
                ],
                "artifacts": result.artifacts,
                "issue_ids": result.issue_ids,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0 if verdict != "FAIL" else 1


if __name__ == "__main__":
    raise SystemExit(main())
