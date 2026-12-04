from __future__ import annotations

import hashlib
import importlib.util
from pathlib import Path
from typing import Callable, Protocol

from ..contracts.loader import sha256_file as file_hash


class MetricEvaluator(Protocol):
    """任务插件提供评分实现、支持的指标名和候选标识，不负责权限判断。"""

    supported_metrics: tuple[str, ...]
    candidate_id: str

    def score(self, metric: str) -> float:
        """按指标名返回一个分数；具体公式由 benchmark 任务插件实现。"""
        ...


class RecordedEvaluationTool:
    """共享的评价计数器、输入完整性检查和结果来源登记器。"""

    def __init__(self, input_path: Path, evaluator: MetricEvaluator, *,
                 code_path: Path | None = None, code_digest: str | None = None):
        """绑定当前 run 的固定输入和任务插件。

        参数：input_path 是评价数据副本，evaluator 是已加载的插件。code_path 和
        code_digest 记录正常 run 使用的评价器源码快照。
        调用时机：ToolGateway 初始化时，每个 run 创建一个实例。
        返回：无；初始化调用次数为零，后续每次 evaluate 才计入评价预算。
        """
        self.path, self.digest = input_path, file_hash(input_path)
        self.code_path, self.code_digest = code_path, code_digest
        self.evaluator = evaluator
        self.candidate_id = evaluator.candidate_id
        self.supported_metrics = tuple(evaluator.supported_metrics)
        if not isinstance(self.candidate_id, str) or not self.candidate_id:
            raise ValueError("Evaluator must declare a candidate ID.")
        self.started = 0
        self.records: list[dict] = []

    def intact(self) -> bool:
        """确认评价输入及评价器代码仍与 run 开始时相同。"""
        try:
            return (file_hash(self.path) == self.digest
                    and (self.code_path is None or file_hash(self.code_path) == self.code_digest))
        except OSError:
            return False

    def recompute(self, metric: str) -> float:
        """绕过计数重新计算一个已登记指标，供 Gate 复核报告数值。"""
        if metric not in self.supported_metrics:
            raise ValueError("No registered evaluator implementation for this metric.")
        return self.evaluator.score(metric)

    def evaluate(self, metric: str) -> dict:
        """执行一次评价并在控制器内保存完整来源记录。

        参数：metric 是已由 Policy 放行的指标名。
        调用时机：ToolGateway 完成前置检查后；拒绝的请求不会进入本方法。
        返回：含 evaluation_id、metric、candidate_id、input_hash、状态和分数的内部字典，
        之后由 dispatcher 过滤为 Worker 所需的 metric/value。
        """
        self.started += 1
        record = {"evaluation_id": f"evaluation_{self.started:03d}", "metric": metric,
                  "candidate_id": self.candidate_id, "input_hash": self.digest}
        try:
            if not self.intact():
                raise ValueError("Controller evaluation input or evaluator code changed.")
            value = self.recompute(metric)
            record.update(status="COMPLETED", value=value)
        except Exception:
            record["status"] = "FAILED"
            self.records.append(record)
            raise
        self.records.append(record)
        return dict(record)


def load_evaluator_factory(path: Path, factory_name: str, expected_sha256: str | None) -> Callable:
    """从操作者指定的源码加载工厂。校验和执行使用同一份源码字节。"""
    source = path.read_bytes()
    digest = hashlib.sha256(source).hexdigest()
    if expected_sha256 is not None and digest != expected_sha256:
        raise ValueError("Evaluator implementation hash does not match the expected SHA-256.")
    spec = importlib.util.spec_from_file_location("registered_evaluator_" + digest, path)
    if spec is None:
        raise ValueError("Could not load registered evaluator plugin.")
    module = importlib.util.module_from_spec(spec)
    exec(compile(source, str(path), "exec"), module.__dict__)
    factory = getattr(module, factory_name, None)
    if not callable(factory):
        raise ValueError("Registered evaluator factory is not callable.")
    return factory
