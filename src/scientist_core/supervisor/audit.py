from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path

from ..contracts.loader import sha256_file


class Ledger:
    """按时间顺序记录一次 run 的工具和监督事件。"""

    def __init__(self, run_dir: Path, *, resume: bool = False):
        """创建本 run 的审计文件。共享的 run 和协议字段在 manifest 中读取。"""
        self.path = run_dir / "audit.jsonl"
        self.sequence = 0
        self._hasher = hashlib.sha256()
        if resume and self.path.exists():
            with self.path.open("rb") as handle:
                for expected_sequence, line in enumerate(handle, start=1):
                    record = json.loads(line.decode("utf-8"))
                    if record.get("sequence") != expected_sequence:
                        raise ValueError("Audit sequence is not contiguous.")
                    self.sequence = expected_sequence
                    self._hasher.update(line)
        else:
            self.path.touch(exist_ok=False)

    def append(self, kind: str, **payload) -> None:
        """追加事件类型和判定或结果字段，并更新本进程维护的哈希。"""
        self.sequence += 1
        record = {**payload, "sequence": self.sequence,
                  "timestamp_utc": datetime.now(timezone.utc).isoformat(), "kind": kind}
        line = (json.dumps(record, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n").encode("utf-8")
        with self.path.open("ab") as handle:
            handle.write(line)
        self._hasher.update(line)

    @property
    def digest(self) -> str:
        """返回本进程追加过的审计内容的 SHA-256。"""
        return self._hasher.hexdigest()

    def intact(self) -> bool:
        """按块重新计算文件哈希，检测审计文件被改动或删除。"""
        try:
            return sha256_file(self.path) == self.digest
        except OSError:
            return False
