# -*- coding: utf-8 -*-
"""阶段协议与门禁结果。

设计约束（见 docs/07-contracts.md）：

* 模块只返回 ``GateResult``，不直接写 ``gates/*.json``；
* ``verdict`` 由编排层根据预定义检查项和这里返回的 checks 推导。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Protocol, Tuple


@dataclass(frozen=True)
class Check:
    """一条可机器核验的检查结果。"""

    id: str
    ok: bool
    severity: str = "fail"  # fail | warn
    detail: str = ""

    def __post_init__(self) -> None:
        if self.severity not in ("fail", "warn"):
            raise ValueError(f"invalid severity: {self.severity}")


@dataclass
class GateResult:
    """阶段返回给编排层的全部信息。"""

    checks: List[Check] = field(default_factory=list)
    artifacts: List[str] = field(default_factory=list)
    issue_ids: List[str] = field(default_factory=list)
    skipped_reason: str = ""
    wait_for_human: bool = False


def derive_verdict(checks: List[Check]) -> str:
    """FAIL > WARN > PASS。"""
    if any(not c.ok and c.severity == "fail" for c in checks):
        return "FAIL"
    if any(not c.ok for c in checks):
        return "WARN"
    return "PASS"


@dataclass(frozen=True)
class StageContext:
    """阶段运行时的只读上下文。

    ``state`` 是编排层传入的快照；阶段不能靠它回写状态，所有状态变更由编排层完成。
    """

    run_dir: Path
    task: Mapping[str, Any]
    state: Mapping[str, Any]
    on_event: Callable[[dict], None] | None = None

    def path(self, *parts: str) -> Path:
        return self.run_dir.joinpath(*parts)

    def read_json(self, *parts: str) -> Dict[str, Any]:
        with open(self.path(*parts), encoding="utf-8") as f:
            return json.load(f)

    def read_jsonl(self, *parts: str) -> List[Dict[str, Any]]:
        rows: List[Dict[str, Any]] = []
        with open(self.path(*parts), encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    rows.append(json.loads(line))
        return rows


class Stage(Protocol):
    """所有阶段实现的最小接口。"""

    name: str
    reads: Tuple[str, ...]
    writes: Tuple[str, ...]

    def run(self, ctx: StageContext) -> GateResult:
        ...
