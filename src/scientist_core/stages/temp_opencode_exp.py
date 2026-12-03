# -*- coding: utf-8 -*-
"""临时 EXP 适配器：让 opencode 在 run 目录里执行协议。

只负责启动与产物校验；不写 gate、不改 protocol，也不替 DIAG 下结论。
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from ..contracts.loader import (
    now_iso,
    read_json,
    sha1_file,
    validate_artifact,
    write_json_atomic,
)
from .base import Check, GateResult, StageContext

PromptRunner = Callable[[List[str], Path, float], Tuple[int, str, str]]

FROZEN_FILES = ("task.yaml", "plan/protocol.json", "plan/plan.sha1")
RAW_REQUIRED_KEYS = ("cell_id", "seed")
# prompt 通过 --file 附件传入时，命令行上的简短指令
MESSAGE = "Execute the instructions in the attached file exactly."

SYSTEM_PROMPT = """You are the EXP stage of an AI scientist pipeline.
Work only inside this run directory.

Read:
- plan/protocol.json
- task.yaml

Execute exactly the protocol: cells, seeds, environment, and stop rules.
Write only under experiment/. Required artifacts:
- experiment/manifest.json: must match the provided run schema
- experiment/raw/<cell_id>.jsonl: one row per run with cell_id, seed, params, raw output, exit code
- experiment/logs/
- experiment/env.lock
- experiment/deviations.md for any deviation
- experiment/checksums.sha256

Rules:
- Do not modify task.yaml, plan/, gates/, literature/, or analysis/.
- Do not silently retry, skip cells, change models, or change the protocol.
- Record every attempt separately.
- Do not write conclusions; DIAG will analyze the raw records.
"""


class OpencodeExpStage:
    name = "EXP"
    reads: Tuple[str, ...] = ("plan/",)
    writes: Tuple[str, ...] = ("experiment/",)

    def __init__(
        self,
        runner: Optional[PromptRunner] = None,
        binary: Optional[str] = None,
        agent: Optional[str] = None,
        model: Optional[str] = None,
        timeout: Optional[float] = None,
        auto: Optional[bool] = None,
        prompt: Optional[str] = None,
        standalone: Optional[bool] = None,
    ) -> None:
        self.runner = runner or _run_command
        self.binary = binary or os.environ.get("SCIENTIST_OPENCODE_BIN", "opencode")
        self.agent = agent or os.environ.get("SCIENTIST_OPENCODE_AGENT", "general")
        self.model = model or os.environ.get("SCIENTIST_OPENCODE_MODEL") or None
        self.timeout = timeout or float(os.environ.get("SCIENTIST_OPENCODE_TIMEOUT", "1800"))
        if auto is None:
            auto = os.environ.get("SCIENTIST_OPENCODE_AUTO", "").lower() in ("1", "true", "yes")
        self.auto = auto
        # opencode run 默认连后台共享服务；该进程不继承当前 shell 的环境变量，
        # {env:...} 凭证插值会失效（401）。--standalone 起私有服务器并继承本进程环境。
        if standalone is None:
            standalone = os.environ.get("SCIENTIST_OPENCODE_STANDALONE", "").lower() not in (
                "0",
                "false",
                "no",
            )
        self.standalone = standalone
        self.prompt = prompt or SYSTEM_PROMPT

    def run(self, ctx: StageContext) -> GateResult:
        protocol_path = ctx.path("plan", "protocol.json")
        sha_path = ctx.path("plan", "plan.sha1")
        if not protocol_path.is_file() or not sha_path.is_file():
            return GateResult(
                checks=[
                    Check(
                        "EXP-PROTOCOL",
                        False,
                        detail="plan/protocol.json or plan/plan.sha1 is missing",
                    )
                ]
            )

        declared = sha_path.read_text(encoding="utf-8").strip()
        actual = sha1_file(protocol_path)
        if actual != declared:
            return GateResult(
                checks=[
                    Check(
                        "EXP-PROTOCOL",
                        False,
                        detail=f"protocol sha1 mismatch: {actual[:12]} != {declared[:12]}",
                    )
                ]
            )

        frozen_before = _snapshot(ctx)

        cmd = [self.binary, "run"]
        if self.standalone:
            cmd.append("--standalone")
        cmd.extend(["--format", "json", "--agent", self.agent])
        if self.model:
            cmd.extend(["--model", self.model])
        if self.auto:
            cmd.append("--auto")

        # Windows 上 `opencode` 是 npm 的 .CMD shim，会经过 cmd.exe；
        # 命令行里嵌入的换行符会被破坏，模型只能看到 prompt 的第一行。
        # 因此把 prompt 写进临时文件，用 --file 附件传入。
        prompt_file = None
        try:
            fd, prompt_file = tempfile.mkstemp(prefix="scientist_exp_prompt_", suffix=".txt")
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(self.prompt)
            cmd.extend(["--file", prompt_file, MESSAGE])
        except OSError:
            # 极端情况下无法写临时文件：退回内联 prompt（多行可能被截断）
            cmd.append(self.prompt)

        started = now_iso()
        error = None
        try:
            returncode, stdout, stderr = self.runner(cmd, ctx.run_dir, self.timeout)
        except Exception as exc:
            returncode, stdout, stderr = 1, "", str(exc)
            error = str(exc)
        finally:
            if prompt_file:
                try:
                    os.unlink(prompt_file)
                except OSError:
                    pass

        trace = {
            "started_at": started,
            "finished_at": now_iso(),
            "command": cmd,
            "returncode": returncode,
            "stdout": stdout[-200_000:],
            "stderr": stderr[-200_000:],
            "error": error,
            "frozen_before": frozen_before,
        }
        write_json_atomic(ctx.path("experiment", "agent_trace.json"), trace)

        checks = [
            Check("EXP-PROTOCOL", True, detail=f"sha1={actual[:12]}"),
            Check("EXP-AGENT-EXIT", returncode == 0, detail=f"exit={returncode}"),
        ]
        checks.extend(self._validate_outputs(ctx, actual))
        checks.append(_frozen_check(ctx, frozen_before))
        artifacts = [
            "experiment/agent_trace.json",
            "experiment/manifest.json",
            "experiment/raw/",
            "experiment/env.lock",
        ]
        return GateResult(checks=checks, artifacts=artifacts)

    def _validate_outputs(self, ctx: StageContext, protocol_sha1: str) -> List[Check]:
        checks: List[Check] = []
        manifest_path = ctx.path("experiment", "manifest.json")
        if not manifest_path.is_file():
            checks.append(Check("EXP-MANIFEST", False, detail="manifest.json missing"))
        else:
            try:
                manifest = read_json(manifest_path)
                validate_artifact("run", manifest, source="experiment/manifest.json")
                checks.append(Check("EXP-MANIFEST", True))
                matched = (
                    manifest.get("protocol_match") is True
                    and str(manifest.get("protocol_sha1") or "") == protocol_sha1
                )
                checks.append(
                    Check(
                        "EXP-PROTOCOL-MATCH",
                        matched,
                        detail=(
                            "manifest matches frozen protocol"
                            if matched
                            else "manifest protocol_sha1/protocol_match disagrees with plan/plan.sha1"
                        ),
                    )
                )
            except Exception as exc:
                checks.append(Check("EXP-MANIFEST", False, detail=str(exc)))

        raw_files = sorted(ctx.path("experiment", "raw").glob("*.jsonl"))
        if not raw_files:
            checks.append(Check("EXP-RAW", False, detail="experiment/raw/*.jsonl missing"))
        else:
            total = 0
            problems = []
            for raw in raw_files:
                try:
                    total += _validate_raw_file(raw)
                except Exception as exc:
                    problems.append(str(exc))
            if problems:
                checks.append(Check("EXP-RAW", False, detail="; ".join(problems[:3])))
            else:
                checks.append(Check("EXP-RAW", total > 0, detail=f"{total} raw rows"))

        checks.append(
            Check(
                "EXP-ENV",
                ctx.path("experiment", "env.lock").is_file(),
                detail="experiment/env.lock",
            )
        )
        return checks


def _validate_raw_file(path: Path) -> int:
    """按行检查原始记录，返回行数。

    正式 raw 契约尚未定稿，这里只强制最小可分析字段：``cell_id`` + ``seed``。
    """
    count = 0
    with open(path, encoding="utf-8") as handle:
        for lineno, line in enumerate(handle, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"{path.name}:{lineno}: invalid JSON: {exc}") from exc
            if not isinstance(row, dict):
                raise ValueError(f"{path.name}:{lineno}: object expected")
            missing = [key for key in RAW_REQUIRED_KEYS if key not in row]
            if missing:
                raise ValueError(
                    f"{path.name}:{lineno}: missing {', '.join(missing)}"
                )
            count += 1
    return count


def _snapshot(ctx: StageContext) -> Dict[str, Optional[str]]:
    result: Dict[str, Optional[str]] = {}
    for relpath in FROZEN_FILES:
        path = ctx.path(*relpath.split("/"))
        result[relpath] = sha1_file(path) if path.is_file() else None
    return result


def _frozen_check(
    ctx: StageContext, before: Dict[str, Optional[str]]
) -> Check:
    after = _snapshot(ctx)
    changed = [name for name in FROZEN_FILES if before.get(name) != after.get(name)]
    return Check(
        "EXP-FROZEN",
        not changed,
        detail=(
            "task.yaml / plan/ unchanged"
            if not changed
            else "frozen files changed: " + ", ".join(changed)
        ),
    )


def _kill_process_tree(process: subprocess.Popen) -> None:
    """Make timeout effective on Windows: opencode may spawn child processes."""
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(process.pid), "/T", "/F"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        return
    try:
        os.killpg(os.getpgid(process.pid), signal.SIGKILL)
    except Exception:
        process.kill()


def _run_command(cmd: List[str], cwd: Path, timeout: float) -> Tuple[int, str, str]:
    started = time.monotonic()
    # Windows npm installs `opencode.cmd`; passing the bare name to
    # subprocess without a shell does not always resolve it.
    resolved = shutil.which(cmd[0]) if cmd else None
    if resolved:
        cmd = [resolved, *cmd[1:]]
    creationflags = (
        getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if os.name == "nt" else 0
    )
    process = subprocess.Popen(
        cmd,
        cwd=str(cwd),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=creationflags,
    )
    try:
        stdout, stderr = process.communicate(timeout=timeout)
        return process.returncode, stdout or "", stderr or ""
    except subprocess.TimeoutExpired:
        _kill_process_tree(process)
        try:
            stdout, stderr = process.communicate(timeout=10)
        except Exception:
            stdout, stderr = "", ""
        return 124, stdout or "", (stderr or "") + f"\n[timeout after {time.monotonic() - started:.0f}s]"
