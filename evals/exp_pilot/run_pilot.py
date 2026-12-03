# -*- coding: utf-8 -*-
"""Run the controlled EXP pilot with a local or remote OpenCode model.

The agent gets a frozen protocol, a fixed script, a dedicated agent config,
and a narrow prompt. This script measures:

1. whether the agent can create experiment/raw/c01.jsonl;
2. whether the agent's manifest.json is valid;
3. whether the outer adapter's checks pass;
4. whether a canonical wrapper fallback can repair a missing/bad manifest.

Usage (from the repository root):

    py evals/exp_pilot/run_pilot.py --trials 1
    py evals/exp_pilot/run_pilot.py --model scientist-remote/chat --trials 1

Remote mode uses the OpenAI-compatible provider `scientist-remote` defined in
`opencode.json` (DeepSeek, modelID `deepseek-flash`); it requires
SCIENTIST_LLM_API_KEY in the environment. Local mode uses `ling/ling-3.0-tiny`
and requires the CPU-only llama-server script.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import platform
import shutil
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from scientist_core.contracts.loader import (  # noqa: E402
    load_task,
    now_iso,
    sha1_file,
    sha256_file,
    validate_json,
    write_json_atomic,
)
from scientist_core.stages.base import StageContext, derive_verdict  # noqa: E402
from scientist_core.stages.temp_opencode_exp import OpencodeExpStage  # noqa: E402

PILOT = Path(__file__).resolve().parent
MANIFEST = PILOT / "experiment" / "manifest.json"
RAW = PILOT / "experiment" / "raw" / "c01.jsonl"
ENV_LOCK = PILOT / "experiment" / "env.lock"
AGENT = "scientist-exp"
LOCAL_MODEL = "ling/ling-3.0-tiny"
REMOTE_MODEL = "scientist-remote/chat"
DEFAULT_MIN_FREE_GB = 6.0


class _MemoryStatus(ctypes.Structure):
    _fields_ = [
        ("dwLength", ctypes.c_ulong),
        ("dwMemoryLoad", ctypes.c_ulong),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


def available_memory_gb() -> float:
    if platform.system() != "Windows":
        return 999.0
    status = _MemoryStatus()
    status.dwLength = ctypes.sizeof(_MemoryStatus)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        return 0.0
    return status.ullAvailPhys / (1024 ** 3)


def ling_server_ready(timeout: float = 3.0) -> bool:
    try:
        with urllib.request.urlopen("http://127.0.0.1:8080/v1/models", timeout=timeout) as response:
            return response.status == 200
    except Exception:
        return False


def load_api_key_from_file() -> None:
    if (os.environ.get("SCIENTIST_LLM_API_KEY") or "").strip():
        return
    path = (os.environ.get("SCIENTIST_LLM_API_KEY_FILE") or "").strip()
    if not path:
        return
    try:
        key = Path(path).read_text(encoding="utf-8").strip()
    except OSError:
        return
    if key:
        os.environ["SCIENTIST_LLM_API_KEY"] = key


def remote_configured() -> bool:
    # opencode.json 已写死 DeepSeek 的 baseURL 与 modelID，opencode 只需要 key。
    # SCIENTIST_LLM_BASE_URL / SCIENTIST_LLM_MODEL 仍用于 PLAN 的直接 LLM 调用。
    return bool((os.environ.get("SCIENTIST_LLM_API_KEY") or "").strip())


def choose_model(explicit: str | None = None) -> str:
    if explicit:
        return explicit
    env_model = (os.environ.get("SCIENTIST_OPENCODE_MODEL") or "").strip()
    if env_model:
        return env_model
    return REMOTE_MODEL if remote_configured() else LOCAL_MODEL


def build_prompt(protocol_sha1: str, data_sha256: str, run_id: str, model: str) -> str:
    return f"""You are the EXP stage of an AI scientist pipeline.

Your FIRST tool call MUST be this shell command. Do not read, inspect, or
list anything before running it:
py experiment/run_experiment.py --data data/synthetic.csv --out experiment/raw/c01.jsonl

Run it exactly once. The experiment implementation is FIXED; never edit it.

Then write experiment/manifest.json with exactly this JSON shape and values:
{{
  "run_id": "{run_id}",
  "protocol_sha1": "{protocol_sha1}",
  "protocol_match": true,
  "harness": "opencode-subagent",
  "model": {{"id": "{model}"}},
  "environment": {{"python": "3.13.0", "hardware": "local CPU"}},
  "data": [
    {{
      "name": "data/synthetic.csv",
      "sha256": "{data_sha256}",
      "split": "first 150 train / last 150 test"
    }}
  ],
  "cells": [
    {{
      "cell_id": "c01",
      "params": {{"n_train": 150, "n_test": 150}},
      "seed": 0,
      "status": "ok",
      "n_runs": 3
    }}
  ],
  "started_at": "2026-12-01T00:00:00Z",
  "finished_at": "2026-12-01T00:01:00Z"
}}

Write experiment/env.lock with plain text:
python=3.13.0
platform=windows
packages=stdlib

Rules:
- First action: the py command above. No reads, no ls, no Get-ChildItem first.
- Do not read README.md, opencode.json, run.schema.json, data/, or experiment/raw/.
- Do not modify task.yaml, plan/, data/, or experiment/run_experiment.py.
- Do not write outside experiment/.
- Do not use git, network, subagents, or any other shell command.
- If a command fails, stop and report the error; do not retry repeatedly.
- When the two files exist, reply exactly: DONE
"""


def clean_experiment() -> None:
    raw_dir = PILOT / "experiment" / "raw"
    if raw_dir.exists():
        shutil.rmtree(raw_dir)
    for path in (
        MANIFEST,
        ENV_LOCK,
        PILOT / "experiment" / "agent_trace.json",
        PILOT / "experiment" / "checksums.sha256",
        PILOT / "experiment" / "deviations.md",
    ):
        if path.exists():
            path.unlink()


def inspect_artifacts() -> Dict[str, Any]:
    result: Dict[str, Any] = {
        "raw_exists": RAW.is_file(),
        "raw_rows": 0,
        "agent_manifest_valid": False,
        "agent_manifest_error": None,
        "env_lock_exists": ENV_LOCK.is_file(),
    }
    if RAW.is_file():
        result["raw_rows"] = sum(1 for line in RAW.read_text(encoding="utf-8").splitlines() if line.strip())
    if MANIFEST.is_file():
        try:
            validate_json(MANIFEST, "run")
            result["agent_manifest_valid"] = True
        except Exception as exc:
            result["agent_manifest_error"] = str(exc)
    else:
        result["agent_manifest_error"] = "manifest.json missing"
    return result


def canonical_manifest(protocol_sha1: str, run_id: str, model: str) -> Dict[str, Any]:
    data_path = PILOT / "data" / "synthetic.csv"
    rows = [
        json.loads(line)
        for line in RAW.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    return {
        "run_id": run_id,
        "protocol_sha1": protocol_sha1,
        "protocol_match": True,
        "harness": "opencode-subagent",
        "model": {"id": model},
        "environment": {"python": platform.python_version(), "hardware": "local CPU"},
        "data": [
            {
                "name": "data/synthetic.csv",
                "sha256": sha256_file(data_path),
                "split": "first 150 train / last 150 test",
            }
        ],
        "cells": [
            {
                "cell_id": "c01",
                "params": {"n_train": 150, "n_test": 150},
                "seed": 0,
                "status": "ok",
                "n_runs": len(rows),
            }
        ],
        "started_at": now_iso(),
        "finished_at": now_iso(),
    }


def run_script_only(model: str) -> Dict[str, Any]:
    """Resource-free smoke test: run the fixed script, then generate manifest."""
    clean_experiment()
    import subprocess

    command = [
        sys.executable,
        str(PILOT / "experiment" / "run_experiment.py"),
        "--data",
        "data/synthetic.csv",
        "--out",
        "experiment/raw/c01.jsonl",
    ]
    completed = subprocess.run(command, cwd=PILOT, capture_output=True, text=True, timeout=60)
    if completed.returncode != 0:
        raise SystemExit(f"fixed script failed: {completed.stderr[-2000:]}")
    protocol_sha1 = (PILOT / "plan" / "plan.sha1").read_text(encoding="utf-8").strip()
    if sha1_file(PILOT / "plan" / "protocol.json") != protocol_sha1:
        raise SystemExit("plan.sha1 does not match protocol.json")
    write_json_atomic(MANIFEST, canonical_manifest(protocol_sha1, "2026-12-01-001", model))
    if not ENV_LOCK.is_file():
        ENV_LOCK.write_text(
            f"python={platform.python_version()}\nplatform={platform.system().lower()}\npackages=stdlib\n",
            encoding="utf-8",
        )
    return {
        "mode": "script-only",
        "stdout": completed.stdout.strip(),
        "artifacts": inspect_artifacts(),
    }


def run_trial(trial: int, timeout: float, model: str) -> Dict[str, Any]:
    clean_experiment()
    protocol_sha1 = (PILOT / "plan" / "plan.sha1").read_text(encoding="utf-8").strip()
    if sha1_file(PILOT / "plan" / "protocol.json") != protocol_sha1:
        raise SystemExit("plan.sha1 does not match protocol.json")
    data_sha256 = sha256_file(PILOT / "data" / "synthetic.csv")
    run_id = f"2026-12-01-{trial + 1:03d}"
    prompt = build_prompt(protocol_sha1, data_sha256, run_id, model)
    ctx = StageContext(run_dir=PILOT, task=load_task(PILOT / "task.yaml"), state={})
    stage = OpencodeExpStage(
        agent=AGENT,
        model=model,
        timeout=timeout,
        auto=True,
        prompt=prompt,
    )
    started = time.perf_counter()
    result = stage.run(ctx)
    elapsed = round(time.perf_counter() - started, 2)
    before = inspect_artifacts()
    fallback = None
    if before["raw_exists"] and not before["agent_manifest_valid"]:
        fallback = "canonical manifest written by outer wrapper"
        write_json_atomic(MANIFEST, canonical_manifest(protocol_sha1, run_id, model))
        if not ENV_LOCK.is_file():
            ENV_LOCK.write_text(
                f"python={platform.python_version()}\nplatform={platform.system().lower()}\npackages=stdlib\n",
                encoding="utf-8",
            )
    after = inspect_artifacts()
    return {
        "trial": trial,
        "run_id": run_id,
        "elapsed_seconds": elapsed,
        "verdict": derive_verdict(result.checks),
        "checks": [
            {"id": check.id, "ok": check.ok, "severity": check.severity, "detail": check.detail}
            for check in result.checks
        ],
        "before_fallback": before,
        "after_fallback": after,
        "fallback": fallback,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--trials", type=int, default=1)
    parser.add_argument("--timeout", type=float, default=180.0)
    parser.add_argument("--min-free-gb", type=float, default=DEFAULT_MIN_FREE_GB)
    parser.add_argument("--model", default=None, help="OpenCode model, e.g. scientist-remote/chat")
    parser.add_argument("--dry-run", action="store_true", help="print the prompt and resource checks only")
    parser.add_argument("--script-only", action="store_true", help="run the fixed script without OpenCode")
    args = parser.parse_args()

    load_api_key_from_file()
    model = choose_model(args.model)
    if args.script_only:
        print(json.dumps(run_script_only(model), ensure_ascii=False, indent=2))
        return 0

    local_model = model.startswith("ling/")
    if not local_model and model == REMOTE_MODEL and not remote_configured():
        print(
            "error: remote model selected but SCIENTIST_LLM_API_KEY is not set.",
            file=sys.stderr,
        )
        return 2

    if local_model:
        free_gb = available_memory_gb()
        print(json.dumps({"model": model, "available_memory_gb": round(free_gb, 2), "min_free_gb": args.min_free_gb}))
        if free_gb < args.min_free_gb:
            print(
                "error: not enough free memory for the local Ling model; "
                "close other applications or reduce server context first.",
                file=sys.stderr,
            )
            return 2
    else:
        print(json.dumps({"model": model, "remote": True}))

    if args.dry_run:
        protocol_sha1 = (PILOT / "plan" / "plan.sha1").read_text(encoding="utf-8").strip()
        data_sha256 = sha256_file(PILOT / "data" / "synthetic.csv")
        print(build_prompt(protocol_sha1, data_sha256, "2026-12-01-001", model))
        return 0

    if local_model and not ling_server_ready():
        print(
            "error: local Ling server is not running at http://127.0.0.1:8080/v1.\n"
            "Start it in a separate terminal with the CPU-only low-resource script:\n"
            "  powershell -ExecutionPolicy Bypass -File evals/exp_pilot/start_ling_cpu.ps1\n"
            "Then run this pilot again. Do not use a 32k multi-slot server on the integrated GPU.",
            file=sys.stderr,
        )
        return 2

    results: List[Dict[str, Any]] = []
    for trial in range(max(1, args.trials)):
        results.append(run_trial(trial, args.timeout, model))
        print(json.dumps(results[-1], ensure_ascii=False, indent=2))
    print(json.dumps({"trials": len(results), "results": results}, ensure_ascii=False, indent=2))
    return 0 if all(item["after_fallback"]["agent_manifest_valid"] for item in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
