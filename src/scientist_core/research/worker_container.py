"""为通用 Worker 提供仅挂载授权输入的 Docker 执行环境。"""
from __future__ import annotations

import csv
from io import StringIO
import os
from pathlib import Path
import re
import shutil
import subprocess
from threading import Thread
import time
from uuid import uuid4


class IsolationError(RuntimeError):
    """隔离运行环境不可用或执行失败。"""


class WorkerContainer:
    """使用冻结的本地镜像 ID 和受限的运行权限。"""

    def __init__(self, deadline: float) -> None:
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
                workdir: str = "/tmp", writable_targets: tuple[str, ...] = (),
                tmpfs_mounts: tuple[tuple[str, str], ...] = (), keep_container: bool = False) -> list[str]:
        """Build a container command with explicitly named writable bind mounts."""
        targets = {target for _, target in mounts}
        if not isinstance(workdir, str) or not workdir.startswith("/"):
            raise IsolationError("Container workdir must be an absolute path")
        if not set(writable_targets) <= targets:
            raise IsolationError("Writable container paths must match declared bind mounts")
        if any(not target.startswith("/") or target in targets or not re.fullmatch(r"[1-9][0-9]*[kmgt]", size)
               for target, size in tmpfs_mounts):
            raise IsolationError("Tmpfs mounts must use unique absolute targets and bounded sizes")
        command = [self.docker, "run", *([] if keep_container else ["--rm"]), "--name", name,
                   "--pull=never", "--network=none",
            "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges",
            "--user=65534:65534", "--pids-limit=128", "--cpus=2", "--memory=2g", "--memory-swap=2g",
            "--no-healthcheck", "--log-driver=none", f"--workdir={workdir}", "--entrypoint=python",
            "--tmpfs=/tmp:rw,noexec,nosuid,nodev,size=256m,mode=1777",
        ]
        for key, value in {
            "HOME": "/tmp", "HF_HUB_OFFLINE": "1", "HF_DATASETS_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1",
            "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1", "MKL_NUM_THREADS": "1",
        }.items():
            command.extend(["--env", f"{key}={value}"])
        for path, target in mounts:
            buffer = StringIO()
            options = ["type=bind", f"source={path.resolve()}", f"target={target}"]
            if target not in writable_targets:
                options.append("readonly")
            options.append("bind-recursive=disabled")
            csv.writer(buffer).writerow(options)
            command.extend(["--mount", buffer.getvalue().rstrip("\r\n")])
        for target, size in tmpfs_mounts:
            command.append(f"--tmpfs={target}:rw,noexec,nosuid,nodev,size={size},mode=1777")
        return [*command, self.image_id, "-I", "-X", "utf8", *args]

    def run(self, args: list[str], log_path: Path, deadline: float,
            mounts: list[tuple[Path, str]] | None = None, *, workdir: str = "/tmp",
            writable_targets: tuple[str, ...] = (), tmpfs_mounts: tuple[tuple[str, str], ...] = (),
            copy_from: tuple[str, Path] | None = None, stdin_path: Path | None = None) -> int:
        name = f"scientist-worker-{uuid4().hex}"
        keep_container = copy_from is not None
        command = self.command(name, args, mounts or [], workdir=workdir, writable_targets=writable_targets,
                               tmpfs_mounts=tmpfs_mounts, keep_container=keep_container)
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
                cleanup = overflow or status == 125 or keep_container
                if overflow:
                    raise IsolationError("Worker 日志及预测输出超出 32 MiB")
                if status == 125:
                    raise IsolationError("Docker 无法启动隔离 Worker，详见运行日志")
                if copy_from is not None:
                    source, destination = copy_from
                    copied = subprocess.run([self.docker, "cp", f"{name}:{source}", str(destination)],
                                             capture_output=True, timeout=_remaining(deadline))
                    if copied.returncode:
                        detail = copied.stderr.decode("utf-8", errors="replace")[-600:]
                        raise IsolationError("无法从隔离容器取回分析产物 · " + detail)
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
