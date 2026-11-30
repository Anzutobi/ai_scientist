# -*- coding: utf-8 -*-
"""七个空阶段，用于在没有模型调用的情况下跑通状态机。

它们不做任何 IO，只返回一个空的 ``GateResult``（无检查项 = PASS）。
后续把某个阶段的真实实现替换进 registry 即可，其他阶段不受影响。
"""

from __future__ import annotations

from typing import Dict, Tuple

from .base import GateResult, StageContext

# 只用于文档与日志：阶段读什么、写什么（见 docs/07-contracts.md 的读写矩阵）。
STAGE_IO: Dict[str, Tuple[Tuple[str, ...], Tuple[str, ...]]] = {
    "LIT": (("task.yaml",), ("literature/",)),
    "PLAN": (("task.yaml", "literature/"), ("plan/",)),
    "EXP": (("plan/",), ("experiment/",)),
    "DIAG": (("experiment/", "plan/"), ("analysis/",)),
    "WRITE": (("literature/", "plan/", "experiment/", "analysis/"), ("paper/",)),
    "EVOLVE": (
        ("state.json", "gates/", "analysis/", "paper/", "experiment/", "evals/", "memory/"),
        ("evolution/",),
    ),
    "MEM": (("state.json", "gates/", "analysis/", "paper/", "experiment/"), ("memory/",)),
}


class StubStage:
    """空实现：不读、不写、不做检查。"""

    def __init__(self, name: str) -> None:
        if name not in STAGE_IO:
            raise ValueError(f"unknown stage: {name}")
        self.name = name
        self.reads, self.writes = STAGE_IO[name]

    def run(self, ctx: StageContext) -> GateResult:
        return GateResult()
