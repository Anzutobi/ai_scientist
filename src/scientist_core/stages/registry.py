# -*- coding: utf-8 -*-
"""阶段注册表。

默认全部是空实现（测试/离线）；``live=True`` 时接入真实的 LIT 检索阶段。
"""

from __future__ import annotations

from typing import Dict

from .literature import LiteratureStage
from .plan import PlanStage
from .stubs import STAGE_IO, StubStage


def build_registry(live: bool = False) -> Dict[str, object]:
    registry: Dict[str, object] = {name: StubStage(name) for name in STAGE_IO}
    if live:
        registry["LIT"] = LiteratureStage()
        registry["PLAN"] = PlanStage()
    return registry
