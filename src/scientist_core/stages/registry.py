# -*- coding: utf-8 -*-
"""阶段注册表。

默认全部是空实现（测试/离线）；``live=True`` 时接入真实的 LIT 检索阶段。
"""

from __future__ import annotations

from typing import Dict
import os
from pathlib import Path

from .literature import LiteratureStage
from .plan import PlanStage
from .stubs import STAGE_IO, StubStage


def supervisor_root() -> Path:
    """读取 SupervisorSystem 位置，默认查找本机相邻项目。"""
    sibling = Path(__file__).resolve().parents[5] / "SupervisorSystem"
    return Path(os.environ.get("SCIENTIST_SUPERVISOR_ROOT") or sibling)


def build_registry(live: bool = False, research: bool = False) -> Dict[str, object]:
    """按命令选择旧版阶段或首轮科研闭环。"""
    registry: Dict[str, object] = {name: StubStage(name) for name in STAGE_IO}
    if live:
        registry["LIT"] = LiteratureStage()
        registry["PLAN"] = PlanStage()
    if live and research:
        from .research_literature import ResearchLiteratureStage
        from .research_plan import ResearchPlanStage
        from .research_experiment import ResearchExperimentStage
        from .research_write import ResearchWriteStage

        registry["LIT"] = ResearchLiteratureStage()
        registry["PLAN"] = ResearchPlanStage()
        registry["EXP"] = ResearchExperimentStage(supervisor_root=supervisor_root())
        registry["WRITE"] = ResearchWriteStage()
    return registry
