"""Subprocess bridge from the app to Supervisor's analysis gateway and artifact gate."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil
import sys
import time
from uuid import uuid4

import da_worker

from ..contracts.loader import read_json, sha256_file, write_json_atomic
from .worker_container import IsolationError, WorkerContainer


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
            arguments = [f"/analysis/{source_path.relative_to(self.workspace).as_posix()}"]
            stdin_path = None
        elif isinstance(parsed, da_worker.RunSkillAction):
            source = _skill_path(parsed.tool)
            source_path = artifact_dir / "skill.py"
            shutil.copyfile(source, source_path)
            stdin_path = artifact_dir / "input.json"
            write_json_atomic(stdin_path, {"arguments": dict(parsed.arguments)})
            arguments = [f"/analysis/{source_path.relative_to(self.workspace).as_posix()}"]
        else:
            raise ValueError("Only executable analysis actions may reach the Supervisor executor.")

        timeout = min(float(policy["timeout_seconds"]),
                      float(policy["max_wall_seconds"]) - (time.time() - policy["created_at_epoch"]))
        if timeout <= 0:
            return _failed("Analysis task wall-clock budget has expired.", artifact_dir)
        log_path = artifact_dir / "executor.log"
        mounts = [(self.workspace, "/analysis")]
        try:
            container = WorkerContainer(time.monotonic() + timeout)
            exit_code = container.run(
                arguments,
                log_path,
                time.monotonic() + timeout,
                mounts=mounts,
                workdir="/analysis",
                tmpfs_mounts=(("/analysis/output", "20m"),),
                copy_from=(None if isinstance(parsed, da_worker.RunSkillAction)
                           and parsed.tool == "audit_dataset_quality" else ("/analysis/output/.", output)),
                stdin_path=stdin_path,
            )
        except (IsolationError, OSError, TimeoutError) as error:
            return _failed(f"Isolated analysis execution failed: {type(error).__name__}", artifact_dir)
        output_text = _tail(log_path, int(policy["max_output_chars"]))
        _validate_output_tree(output, int(policy["max_artifact_bytes"]))
        return {"ok": exit_code == 0, "exit_code": exit_code,
                "stdout": output_text if exit_code == 0 else "",
                "stderr": "" if exit_code == 0 else output_text,
                "timed_out": False, "artifact_dir": str(artifact_dir)}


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
        from supervisor.gateway import ToolGateway

        gateway = ToolGateway.for_analysis(workspace, executor.execute)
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
    from supervisor.artifact import AnalysisArtifactGate
    from supervisor.audit import Ledger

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


def _validate_output_tree(directory: Path, byte_limit: int) -> None:
    total = 0
    files = 0
    for path in directory.rglob("*"):
        if path.is_symlink():
            raise ValueError("Analysis output cannot contain symlinks.")
        if path.is_file():
            total += path.stat().st_size
            files += 1
            if total > byte_limit or files > 512:
                raise ValueError("Analysis output exceeds the approved file-count or byte limit.")


def _failed(reason: str, artifact_dir: Path) -> dict:
    return {"ok": False, "exit_code": None, "stdout": "", "stderr": reason,
            "timed_out": "expired" in reason.lower(), "artifact_dir": str(artifact_dir)}


if __name__ == "__main__":
    main()
