"""Subprocess bridge from the app to Supervisor's analysis gateway and artifact gate."""
from __future__ import annotations

import argparse
from base64 import b64decode
import json
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import subprocess
import sys
import time
from tempfile import TemporaryDirectory
from uuid import uuid4

import da_worker

from ..contracts.loader import read_json, sha256_file, write_json_atomic
from ..supervisor import AnalysisArtifactGate, AnalysisToolGateway, Ledger
from .analysis_runner import ARTIFACT_MARKER, MAX_FILES
from .worker_container import IsolationError, WorkerContainer, execution_mode


class ContainerAnalysisExecutor:
    """Execute da-worker Python and Skill actions in the no-network worker container."""

    def __init__(self, workspace: Path, policy: dict) -> None:
        self.workspace = workspace.resolve()
        self.policy = policy

    def execute(self, action: dict, workspace: Path, policy: dict) -> dict:
        if Path(workspace).resolve() != self.workspace or policy != self.policy:
            raise ValueError("Analysis executor context changed.")
        output = self.workspace / "output"
        output.mkdir(exist_ok=True)
        artifact_dir = self.workspace / "executions" / f"supervisor-{uuid4().hex[:12]}"
        artifact_dir.mkdir(parents=True, exist_ok=False)
        parsed = da_worker.parse_action(action)
        if isinstance(parsed, da_worker.RunPythonAction):
            source_path = artifact_dir / "code.py"
            source_path.write_text(parsed.code, encoding="utf-8")
            stdin_path = None
        elif isinstance(parsed, da_worker.RunSkillAction):
            source = _skill_path(parsed.tool)
            source_path = artifact_dir / "skill.py"
            shutil.copyfile(source, source_path)
            stdin_path = artifact_dir / "input.json"
            write_json_atomic(stdin_path, {"arguments": dict(parsed.arguments)})
        else:
            raise ValueError("Only executable analysis actions may reach the Supervisor executor.")

        timeout = min(float(policy["timeout_seconds"]),
                      float(policy["max_wall_seconds"]) - (time.time() - policy["created_at_epoch"]))
        if timeout <= 0:
            return _failed("Analysis task wall-clock budget has expired.", artifact_dir)
        log_path = artifact_dir / "executor.log"
        runner = Path(__file__).with_name("analysis_runner.py")
        mounts = [(runner, "/runner.py"), (source_path, "/action.py"),
                  (self.workspace / "data", "/analysis-data"), (output, "/analysis-previous")]
        deadline = time.monotonic() + timeout
        try:
            byte_limit = min(int(policy["max_artifact_bytes"]), 20_000_000)
            if execution_mode() == "local":
                exit_code = _run_local_analysis(mounts, stdin_path, log_path, deadline, byte_limit)
            else:
                container = WorkerContainer(deadline)
                exit_code = container.run(["/runner.py", "/action.py", str(byte_limit)], log_path, deadline,
                                          mounts=mounts, stdin_path=stdin_path)
        except (IsolationError, OSError, TimeoutError, subprocess.TimeoutExpired) as error:
            return _failed(f"Isolated analysis execution failed: {type(error).__name__}", artifact_dir)
        output_limit = int(policy["max_output_chars"])
        output_text = (_save_outputs(log_path, output, byte_limit, output_limit)
                       if exit_code == 0 else _tail(log_path, output_limit))
        return {"ok": exit_code == 0, "exit_code": exit_code,
                "stdout": output_text if exit_code == 0 else "",
                "stderr": "" if exit_code == 0 else output_text,
                "timed_out": False, "artifact_dir": str(artifact_dir)}


def _run_local_analysis(mounts: list[tuple[Path, str]], stdin_path: Path | None,
                        log_path: Path, deadline: float, byte_limit: int) -> int:
    """在项目解释器的临时工作目录运行同一分析 Runner。"""
    sources = {target: source for source, target in mounts}
    with TemporaryDirectory(prefix="science-da-") as scratch:
        workspace = Path(scratch)
        shutil.copytree(sources["/analysis-data"], workspace / "data")
        shutil.copytree(sources["/analysis-previous"], workspace / "previous_output")
        (workspace / "output").mkdir()
        command = [sys.executable, "-I", "-X", "utf8", str(sources["/runner.py"]),
                   str(sources["/action.py"]), str(byte_limit)]
        stdin = stdin_path.open("rb") if stdin_path else None
        try:
            with log_path.open("wb") as log:
                environment = os.environ.copy()
                environment["SCIENTIST_ANALYSIS_WORKSPACE"] = str(workspace)
                return subprocess.run(command, cwd=workspace, stdin=stdin or subprocess.DEVNULL,
                                      stdout=log, stderr=subprocess.STDOUT,
                                      timeout=max(0.1, deadline - time.monotonic()), env=environment).returncode
        finally:
            if stdin is not None:
                stdin.close()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("operation", choices=("action", "gate"))
    parser.add_argument("workspace", type=Path)
    parser.add_argument("paths", nargs="*")
    args = parser.parse_args()
    workspace = args.workspace.resolve()
    if args.operation == "action":
        if len(args.paths) != 2:
            raise ValueError("action operation requires action and response paths")
        action_path, response_path = map(Path, args.paths)
        policy = read_json(workspace / "supervisor" / "analysis_protocol.json")
        action = read_json(action_path)
        executor = ContainerAnalysisExecutor(workspace, policy)
        gateway = AnalysisToolGateway(workspace, executor.execute)
        response = gateway.execute_analysis_action(action, workspace=workspace)
        write_json_atomic(response_path, response)
        return

    if args.paths:
        raise ValueError("gate operation does not accept extra paths")
    supervisor_dir = workspace / "supervisor"
    task = read_json(workspace / "analysis_task.json")
    record = read_json(workspace / "analysis_record.json")
    policy = read_json(supervisor_dir / "analysis_protocol.json")
    if (sha256_file(workspace / "analysis_task.json") != policy.get("task_spec_sha256")
            or task.get("task_id") != policy.get("task_id")
            or record.get("task_id") != task.get("task_id")
            or record.get("source_sha256") != policy.get("source_sha256")):
        raise ValueError("Analysis task, protocol, and record bindings differ")
    if "dataset_relpath" in policy:
        gateway = AnalysisToolGateway(workspace, ContainerAnalysisExecutor(workspace, policy).execute)
        receipt = gateway.validate_analysis_artifacts(record, workspace)
    else:
        ledger = Ledger(supervisor_dir, resume=(supervisor_dir / "audit.jsonl").exists())
        receipt = AnalysisArtifactGate(supervisor_dir, workspace, task, policy, ledger).validate(record)
    if receipt["artifact_state"] != "APPROVED":
        raise RuntimeError(receipt["decision"]["reason"])


def _skill_path(tool_name: str) -> Path:
    skills = da_worker.discover_skills(Path(da_worker.__file__).resolve().parent / "skills")
    for skill in skills:
        for tool in skill.tools:
            if tool.name == tool_name:
                return tool.script_path
    raise ValueError("Skill tool is not registered in the bundled package.")


def _tail(path: Path, limit: int) -> str:
    with path.open("rb") as handle:
        size = path.stat().st_size
        handle.seek(max(0, size - max(limit * 4, 1)))
        return handle.read().decode("utf-8", errors="replace")[-limit:]


def _save_outputs(log: Path, destination: Path, byte_limit: int, output_limit: int) -> str:
    """Validate container output before writing any result to the host."""
    body = log.read_bytes()
    messages, marker, payload = body.rpartition(b"\n" + ARTIFACT_MARKER)
    if not marker:
        raise ValueError("The isolated analysis returned no artifact inventory")
    inventory = json.loads(payload)
    if not isinstance(inventory, dict) or len(inventory) > MAX_FILES:
        raise ValueError("Invalid analysis artifact inventory")
    files = {}
    names = set()
    for name, value in inventory.items():
        parts = name.split("/")
        if any(not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_. -]{0,99}", part)
               or part.endswith((".", " ")) or PureWindowsPath(part).is_reserved() for part in parts):
            raise ValueError("Invalid analysis artifact filename")
        path = destination.joinpath(*parts)
        if (path.is_symlink() or not path.resolve().is_relative_to(destination.resolve())
                or name.casefold() in names or (path.exists() and not path.is_file())):
            raise ValueError("Analysis artifact path leaves its output directory or is ambiguous")
        names.add(name.casefold())
        files[path] = b64decode(value, validate=True)
    previous = [path for path in destination.rglob("*") if path.is_file() and path not in files]
    total = sum(map(len, files.values())) + sum(path.stat().st_size for path in previous)
    if total > byte_limit or len(previous) + len(files) > MAX_FILES:
        raise ValueError("Analysis artifacts exceed the cumulative output limit")
    for path, data in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    # Keep the textual log separate from the already persisted file bytes.
    log.write_bytes(messages)
    return messages.decode("utf-8", errors="replace")[-output_limit:]


def _failed(reason: str, artifact_dir: Path) -> dict:
    return {"ok": False, "exit_code": None, "stdout": "", "stderr": reason,
            "timed_out": "expired" in reason.lower(), "artifact_dir": str(artifact_dir)}


if __name__ == "__main__":
    main()
