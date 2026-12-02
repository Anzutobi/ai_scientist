"""科研工作流使用的轻量数据对象和稳定状态名。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping


@dataclass(frozen=True)
class ResearchBrief:
    """从现有 task.yaml 提取一次研究任务的最小输入。"""

    research_question: str
    domain: str
    budget: Mapping[str, Any]
    hard_constraints: Mapping[str, Any]
    background: str = ""
    dataset_format: str | None = None

    @classmethod
    def from_task(cls, task: Mapping[str, Any]) -> "ResearchBrief":
        """将平台现有任务契约映射为 Planner 和 Manager 共用的研究简报。"""
        return cls(
            research_question=str(task.get("question", "")).strip(),
            domain=str(task.get("domain", "")).strip(),
            budget=dict(task.get("budget", {}) or {}),
            hard_constraints=dict(task.get("constraints", {}) or {}),
            background=str(task.get("background", "")).strip(),
            dataset_format=(task.get("dataset_input") or {}).get("format"),
        )
