"""保存 Planner 的研究意图，并在补查和恢复时复用。"""
from pathlib import Path
from typing import Callable

from ..contracts.loader import validate_artifact, validate_json, write_json_atomic
from .models import ResearchBrief

KNOWLEDGE = "KNOWLEDGE_SYNTHESIS"
EXPLORATORY = "EXPLORATORY_ANALYSIS"
EXPERIMENTAL = "EXPERIMENTAL_VALIDATION"
INNOVATION = "INNOVATION_DISCOVERY"
SOLUTION_OPTIMIZATION = "SOLUTION_OPTIMIZATION"
REPRODUCTION = "REPRODUCTION"
DIRECT_EXPERIMENT = "DIRECT_EXPERIMENT"
DATA_EXPLORATION = "DATA_EXPLORATION"
MODE_PATH = "plan/research_mode.json"
_LEGACY_EFFECT_REASON = "问题要求验证指定指标或基线上的效果"
_EXPERIMENT_ARTIFACTS = ("plan/hypothesis_pool.jsonl", "plan/research_plan.v1.json", "research/tree.json")


def load_research_mode(root: Path) -> dict | None:
    path = root / MODE_PATH
    return validate_json(path, "research_mode") if path.is_file() else None


def select_research_mode(root: Path, brief: ResearchBrief, classify: Callable[[ResearchBrief], dict]) -> dict:
    saved = load_research_mode(root)
    legacy_effect = saved == {"mode": EXPERIMENTAL, "reason": _LEGACY_EFFECT_REASON}
    if saved and not legacy_effect:
        return saved
    has_experiment = any((root / path).exists() for path in _EXPERIMENT_ARTIFACTS)
    if saved and has_experiment:
        return saved
    if has_experiment:
        decision = {"mode": EXPERIMENTAL, "reason": "继续已生成候选假设的研究", "source": "EXISTING_EXPERIMENT"}
    else:
        decision = {**classify(brief), "source": "PLANNER"}
    validate_artifact("research_mode", decision)
    path = root / MODE_PATH
    if legacy_effect:
        # 保留旧关键词规则的判断，便于追溯已暂停任务的改判。
        write_json_atomic(path.with_suffix(".previous.json"), saved)
    write_json_atomic(path, decision)
    return decision
