# -*- coding: utf-8 -*-
"""阶段注册表。

默认全部是空实现（测试/离线）；``live=True`` 时接入真实的 LIT 检索阶段。

PLAN / EXP 支持临时后端，便于在正式实现完成前先跑通：

* ``SCIENTIST_PLAN_BACKEND=rules``（默认）→ ``PlanStage``；
* ``SCIENTIST_PLAN_BACKEND=llm`` → ``LLMPlanStage``（规则评估 + LLM 协议）；
* ``SCIENTIST_PLAN_BACKEND=stub`` → 空实现；
* ``SCIENTIST_EXP_BACKEND=stub``（默认）→ 空实现；
* ``SCIENTIST_EXP_BACKEND=opencode`` → ``OpencodeExpStage``。

未知值按安全默认处理：PLAN 回退 ``rules``，EXP 回退 ``stub``。
临时适配器是独立模块，正式实现到位后删掉对应 import 即可。
"""

from __future__ import annotations

import os
from typing import Dict

from .literature import LiteratureStage
from .plan import PlanStage
from .stubs import STAGE_IO, StubStage

PLAN_BACKEND_ENV = "SCIENTIST_PLAN_BACKEND"
EXP_BACKEND_ENV = "SCIENTIST_EXP_BACKEND"


def build_registry(live: bool = False) -> Dict[str, object]:
    registry: Dict[str, object] = {name: StubStage(name) for name in STAGE_IO}
    if not live:
        return registry

    registry["LIT"] = LiteratureStage()

    plan_backend = _backend(PLAN_BACKEND_ENV, "rules")
    if plan_backend == "llm":
        from .temp_llm_plan import LLMPlanStage

        registry["PLAN"] = LLMPlanStage()
    elif plan_backend == "stub":
        pass
    else:
        registry["PLAN"] = PlanStage()

    exp_backend = _backend(EXP_BACKEND_ENV, "stub")
    if exp_backend == "opencode":
        from .temp_opencode_exp import OpencodeExpStage

        registry["EXP"] = OpencodeExpStage()

    return registry


def _backend(env_name: str, default: str) -> str:
    value = (os.environ.get(env_name) or default).strip().lower()
    return value or default
