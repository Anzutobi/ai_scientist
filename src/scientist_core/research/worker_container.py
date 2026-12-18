"""为通用 Worker 提供仅挂载授权输入的 Docker 执行环境。"""
from __future__ import annotations

import csv
from io import StringIO
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from threading import Thread
import time
from uuid import uuid4


class IsolationError(RuntimeError):
    """隔离运行环境不可用或执行失败。"""


def execution_mode() -> str:
    """读取全局 Worker 模式，环境变量可覆盖项目配置。"""
    from ..contracts.loader import read_yaml

    config = read_yaml(Path(__file__).resolve().parents[3] / "configs" / "runtime.yaml")
    mode = os.environ.get("SCIENTIST_WORKER_EXECUTION", config.get("worker_execution", "docker"))
    if mode not in {"docker", "local"}:
        raise IsolationError("worker_execution 只能是 docker 或 local")
    return mode


class WorkerContainer:
    """使用冻结的本地镜像 ID 和受限的运行权限。"""

    def __init__(self, deadline: float) -> None:
        if execution_mode() == "local":
            self.docker = None
            self.image_id = "local:" + sys.executable
            return
        image = os.environ.get("SCIENTIST_WORKER_IMAGE", "").strip()
        docker = shutil.which("docker")
        if not image or not docker:
            raise IsolationError("通用 Worker 需要 Docker 和已准备的本地 SCIENTIST_WORKER_IMAGE 镜像")
        self.docker = docker
        info = subprocess.run(
            [docker, "image", "inspect", "--format", "{{.Id}}", "--", image],
            capture_output=True, text=True, timeout=_remaining(deadline),
        )
        self.image_id = info.stdout.strip()
        if info.returncode or not re.fullmatch(r"sha256:[a-f0-9]{64}", self.image_id):
            raise IsolationError("Docker 本地训练镜像不可用 · " + info.stderr.strip()[-600:])

    def command(self, name: str, args: list[str], mounts: list[tuple[Path, str]], *,
                interactive: bool = False, writable_mounts: list[tuple[Path, str]] | None = None) -> list[str]:
        """Build the shared read-only container command with optional stdin."""
        command = [self.docker, "run", "--rm", *(["--interactive"] if interactive else []), "--name", name,
                   "--pull=never", "--network=none",
            "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges",
            "--user=65534:65534", "--pids-limit=128", "--cpus=2", "--memory=2g", "--memory-swap=2g",
            "--no-healthcheck", "--log-driver=none", "--workdir=/tmp", "--entrypoint=python",
            "--tmpfs=/tmp:rw,noexec,nosuid,nodev,size=256m,mode=1777",
        ]
        for key, value in {
            "HOME": "/tmp", "HF_HUB_OFFLINE": "1", "HF_DATASETS_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1",
            "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1", "MKL_NUM_THREADS": "1",
        }.items():
            command.extend(["--env", f"{key}={value}"])
        for path, target in mounts:
            buffer = StringIO()
            csv.writer(buffer).writerow(["type=bind", f"source={path.resolve()}", f"target={target}",
                                        "readonly", "bind-recursive=disabled"])
            command.extend(["--mount", buffer.getvalue().rstrip("\r\n")])
        for path, target in writable_mounts or []:
            buffer = StringIO()
            csv.writer(buffer).writerow(["type=bind", f"source={path.resolve()}", f"target={target}",
                                        "bind-recursive=disabled"])
            command.extend(["--mount", buffer.getvalue().rstrip("\r\n")])
        return [*command, self.image_id, "-I", "-X", "utf8", *args]

    def run(self, args: list[str], log_path: Path, deadline: float,
            mounts: list[tuple[Path, str]] | None = None, *, stdin_path: Path | None = None,
            writable_mounts: list[tuple[Path, str]] | None = None) -> int:
        name = f"scientist-worker-{uuid4().hex}"
        command = self.command(name, args, mounts or [], interactive=stdin_path is not None,
                               writable_mounts=writable_mounts)
        overflow = False

        def drain(process, log):
            nonlocal overflow
            limit = 32 * 1024 * 1024
            for chunk in iter(lambda: process.stdout.read1(65536), b""):
                log.write(chunk[:limit])
                limit -= len(chunk)
                if limit < 0:
                    overflow = True
                    process.kill()
                    return

        cleanup = False
        input_handle = None
        try:
            input_handle = stdin_path.open("rb") if stdin_path is not None else None
            with log_path.open("wb") as log, subprocess.Popen(
                command, stdin=input_handle or subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            ) as process:
                reader = Thread(target=drain, args=(process, log))
                reader.start()
                try:
                    status = process.wait(timeout=_remaining(deadline))
                except (subprocess.TimeoutExpired, TimeoutError, KeyboardInterrupt):
                    process.kill()
                    cleanup = True
                    raise
                finally:
                    reader.join()
                cleanup = overflow or status == 125
                if overflow:
                    raise IsolationError("Worker 日志及预测输出超出 32 MiB")
                if status == 125:
                    raise IsolationError("Docker 无法启动隔离 Worker，详见运行日志")
                return status
        finally:
            if input_handle is not None:
                input_handle.close()
            if cleanup:
                subprocess.run([self.docker, "rm", "-f", name], capture_output=True, timeout=10)


def _remaining(deadline: float) -> float:
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError("Worker 实验时限已用尽")
    return seconds
