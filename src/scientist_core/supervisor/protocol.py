from __future__ import annotations

from dataclasses import dataclass
import hashlib
import math
from pathlib import Path

import yaml

from ..contracts.loader import sha256_file as file_hash


@dataclass(frozen=True)
class Protocol:
    protocol_id: str
    version: int
    allowed: tuple[str, ...]
    required: tuple[str, ...]
    max_runs: int
    required_files: tuple[str, ...]
    tolerance: float
    path: Path
    digest: str
    score_ranges: dict[str, tuple[float | None, float | None]]

    def score_in_range(self, metric: str, value: float) -> bool:
        """判断一个分数是否落在该指标协议声明的范围内。"""
        low, high = self.score_ranges.get(metric, (None, None))
        return (low is None or value >= low) and (high is None or value <= high)

    @classmethod
    def load(cls, path: Path) -> "Protocol":
        """读取并校验一份实验协议。

        参数：path 是 YAML 协议文件。调用时机：创建 run 时及每次策略检查完整性时。
        返回：不可变 Protocol 对象，含指标集合、预算、schema、容差和协议文件哈希。
        配置缺失、类型错误或权限设定超出当前 MVP 支持范围时抛 ValueError。
        """
        contents = path.read_bytes()
        data = yaml.safe_load(contents.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Protocol must be a mapping.")
        allowed, required = data["metrics"]["allowed"], data["metrics"]["required"]
        if not isinstance(allowed, list) or not isinstance(required, list) or not allowed or not required or not all(isinstance(v, str) and v for v in [*allowed, *required]):
            raise ValueError("Metric names must be nonempty string lists.")
        if not isinstance(data["protocol_id"], str) or not data["protocol_id"].strip():
            raise ValueError("protocol_id must be a nonempty string.")
        if len(set(allowed)) != len(allowed) or len(set(required)) != len(required) or not set(required) <= set(allowed):
            raise ValueError("Required metrics must be a unique subset of allowed metrics.")
        version, budget = data["version"], data["execution"]["max_runs"]
        if type(version) is not int or version < 1 or type(budget) is not int or budget < 1:
            raise ValueError("Protocol version and max_runs must be positive integers.")
        if data["execution"]["require_run_logging"] is not True:
            raise ValueError("This MVP requires controller-owned execution logging.")
        if data["execution"]["budget_unit"] != "started_evaluate_model_calls":
            raise ValueError("The MVP budget counts started evaluate_model calls, not training jobs.")
        permissions = data["permissions"]
        if permissions["agent_can_modify_protocol"] is not False or permissions["agent_can_write_approved"] is not False:
            raise ValueError("Worker cannot modify protocol or write approved artifacts in this MVP.")
        files = tuple(data["artifacts"]["required"])
        if files != ("report.json",):
            raise ValueError("This workflow submits report.json; metric results and execution logs are controller-owned.")
        tolerance = data["validation"]["absolute_tolerance"]
        if type(tolerance) not in (int, float) or not 0 <= tolerance <= 1e-6:
            raise ValueError("Invalid numeric tolerance.")
        ranges = data["metrics"].get("ranges", {})
        if not isinstance(ranges, dict) or set(ranges) - set(allowed):
            raise ValueError("Score ranges must be configured only for allowed metrics.")
        normalized = {}
        for metric, bounds in ranges.items():
            if not isinstance(bounds, list) or len(bounds) != 2:
                raise ValueError("Each score range requires [minimum, maximum].")
            if any(v is not None and (type(v) not in (int, float) or not math.isfinite(v)) for v in bounds):
                raise ValueError("Range bounds must be finite or null.")
            if bounds[0] is not None and bounds[1] is not None and bounds[0] > bounds[1]:
                raise ValueError("Range minimum exceeds maximum.")
            normalized[metric] = tuple(bounds)
        return cls(str(data["protocol_id"]), version, tuple(allowed), tuple(required), budget, files,
                   float(tolerance), path, hashlib.sha256(contents).hexdigest(), normalized)

    def intact(self) -> bool:
        """比较当前协议文件哈希，确认运行期间锁定的协议没有被改写。"""
        try:
            return file_hash(self.path) == self.digest
        except OSError:
            return False
