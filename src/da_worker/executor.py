"""Execute generated Python inside a prepared workspace."""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, Mapping

from .contracts import ExecutionResult, RunPythonAction

_TRUNCATION_MARKER = "\n...[output truncated]...\n"
_SECRET_ENV_WORDS = {
    "APIKEY",
    "AUTHORIZATION",
    "CREDENTIAL",
    "CREDENTIALS",
    "PASSWD",
    "PASSWORD",
    "SECRET",
    "TOKEN",
}


class ExecutionError(RuntimeError):
    """Raised when an execution cannot be set up or persisted."""


class PythonExecutor:
    """Run one generated Python action and record its artifacts."""

    def __init__(
        self,
        timeout_seconds: float = 60.0,
        max_output_chars: int = 10000,
        python_executable: str | Path = sys.executable,
    ) -> None:
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, (int, float))
            or not math.isfinite(float(timeout_seconds))
            or timeout_seconds <= 0
        ):
            raise ExecutionError("timeout_seconds must be a positive number")
        if (
            isinstance(max_output_chars, bool)
            or not isinstance(max_output_chars, int)
            or max_output_chars < 1
        ):
            raise ExecutionError("max_output_chars must be a positive integer")
        if not isinstance(python_executable, (str, Path)):
            raise ExecutionError("python_executable must be a path")
        executable = str(python_executable)
        if not executable.strip():
            raise ExecutionError("python_executable must not be empty")

        self._timeout_seconds = float(timeout_seconds)
        self._max_output_chars = max_output_chars
        self._python_executable = executable

    def execute(
        self, action: RunPythonAction, *, workspace: Path | str
    ) -> ExecutionResult:
        if not isinstance(action, RunPythonAction):
            raise ExecutionError("PythonExecutor only accepts run_python actions")
        workspace_path = _require_workspace(workspace)
        executions = workspace_path / "executions"
        try:
            executions.mkdir(exist_ok=True)
            if executions.is_symlink() or not executions.is_dir():
                raise ExecutionError("executions path must be a real directory")
            artifact_dir = Path(
                tempfile.mkdtemp(prefix="run-python-", dir=executions)
            )
        except ExecutionError:
            raise
        except OSError as exc:
            raise ExecutionError("could not allocate execution artifacts") from exc

        try:
            code_path = artifact_dir / "code.py"
            code_path.write_text(action.code, encoding="utf-8")
            _write_json(artifact_dir / "action.json", action.to_dict())
        except (OSError, UnicodeError, TypeError, ValueError) as exc:
            shutil.rmtree(artifact_dir, ignore_errors=True)
            raise ExecutionError("could not persist generated code") from exc

        return self._run(
            action=action,
            workspace=workspace_path,
            artifact_dir=artifact_dir,
            code_path=code_path,
        )

    def _run(
        self,
        *,
        action: RunPythonAction,
        workspace: Path,
        artifact_dir: Path,
        code_path: Path,
    ) -> ExecutionResult:
        stdout_path = artifact_dir / "stdout.txt"
        stderr_path = artifact_dir / "stderr.txt"
        timed_out = False
        exit_code: int | None = None

        try:
            with stdout_path.open("w", encoding="utf-8") as stdout_file, (
                stderr_path.open("w", encoding="utf-8")
            ) as stderr_file:
                try:
                    process = subprocess.Popen(
                        [self._python_executable, str(code_path)],
                        cwd=workspace,
                        stdin=subprocess.DEVNULL,
                        stdout=stdout_file,
                        stderr=stderr_file,
                        env=_safe_environment(),
                        start_new_session=os.name != "nt",
                    )
                except (OSError, ValueError) as exc:
                    exit_code = None
                    stderr_file.write(f"could not start Python: {exc}\n")
                else:
                    try:
                        exit_code = process.wait(timeout=self._timeout_seconds)
                    except subprocess.TimeoutExpired:
                        timed_out = True
                        exit_code = _stop_process(process)
        except OSError as exc:
            raise ExecutionError("could not create execution logs") from exc

        if timed_out:
            try:
                with stderr_path.open("a", encoding="utf-8") as stderr_file:
                    stderr_file.write(
                        f"\nExecution timed out after {self._timeout_seconds:g}s.\n"
                    )
            except OSError as exc:
                raise ExecutionError("could not persist timeout diagnostics") from exc

        stdout = _read_bounded(stdout_path, self._max_output_chars)
        stderr = _read_bounded(stderr_path, self._max_output_chars)
        result = ExecutionResult(
            ok=exit_code == 0 and not timed_out,
            exit_code=exit_code,
            stdout=stdout,
            stderr=stderr,
            timed_out=timed_out,
            artifact_dir=artifact_dir,
        )
        try:
            _write_json(artifact_dir / "result.json", result.to_dict())
        except (OSError, TypeError, ValueError) as exc:
            raise ExecutionError("could not persist execution result") from exc
        return result


def _require_workspace(workspace: Path | str) -> Path:
    if not isinstance(workspace, (str, Path)):
        raise ExecutionError("workspace must be a path")
    path = Path(workspace)
    try:
        if not path.is_dir():
            raise ExecutionError(f"workspace is not a directory: {path}")
        return path.resolve(strict=True)
    except ExecutionError:
        raise
    except OSError as exc:
        raise ExecutionError(f"could not inspect workspace: {path}") from exc


def _safe_environment() -> Dict[str, str]:
    environment = {
        key: value
        for key, value in os.environ.items()
        if not _is_secret_environment_name(key)
    }
    environment["PYTHONUNBUFFERED"] = "1"
    return environment


def _is_secret_environment_name(name: str) -> bool:
    parts = [part for part in re.split(r"[^A-Z0-9]+", name.upper()) if part]
    if not parts:
        return False
    if "KEY" in parts and (
        "API" in parts or "PRIVATE" in parts or "SECRET" in parts
    ):
        return True
    return any(part in _SECRET_ENV_WORDS for part in parts)


def _stop_process(process: subprocess.Popen[Any]) -> int | None:
    if os.name != "nt":
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except (OSError, ProcessLookupError):
            pass
    else:
        try:
            process.terminate()
        except OSError:
            pass

    try:
        return process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        if os.name != "nt":
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (OSError, ProcessLookupError):
                pass
        else:
            try:
                process.kill()
            except OSError:
                pass
        try:
            return process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            return process.poll()


def _read_bounded(path: Path, limit: int) -> str:
    try:
        size = path.stat().st_size
        if size == 0:
            return ""
        head_budget = (limit + 1) // 2
        tail_budget = limit - head_budget
        with path.open("rb") as handle:
            head_bytes = handle.read(head_budget * 4)
            if size <= len(head_bytes):
                tail_bytes = b""
            elif size > tail_budget * 4:
                handle.seek(max(0, size - tail_budget * 4))
                tail_bytes = handle.read()
            else:
                tail_bytes = b""
    except OSError as exc:
        raise ExecutionError(f"could not read execution output: {path}") from exc

    head_text = head_bytes.decode("utf-8", errors="replace")
    if tail_bytes:
        data_was_fully_read = False
    else:
        data_was_fully_read = len(head_bytes) >= size
    if data_was_fully_read:
        if len(head_text) <= limit:
            return head_text
    marker_budget = limit - len(_TRUNCATION_MARKER)
    if marker_budget <= 0:
        return _TRUNCATION_MARKER[:limit]
    head_budget = (marker_budget + 1) // 2
    tail_budget = marker_budget - head_budget
    head = head_text[:head_budget]
    tail = (
        (
            head_text[-tail_budget:]
            if data_was_fully_read
            else tail_bytes.decode("utf-8", errors="replace")[-tail_budget:]
        )
        if tail_budget
        else ""
    )
    return head + _TRUNCATION_MARKER + tail


def _write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
