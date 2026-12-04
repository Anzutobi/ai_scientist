"""选择研究模式，并在补查、重试、恢复之间复用同一决定。"""
from pathlib import Path
import re
from typing import Callable

from ..contracts.loader import validate_artifact, validate_json, write_json_atomic
from .models import ResearchBrief

KNOWLEDGE = "KNOWLEDGE_SYNTHESIS"
EXPLORATORY = "EXPLORATORY_ANALYSIS"
EXPERIMENTAL = "EXPERIMENTAL_VALIDATION"
MODE_PATH = "plan/research_mode.json"
_LEGACY_EFFECT_REASON = "问题要求验证指定指标或基线上的效果"
_EXPERIMENT_ARTIFACTS = ("plan/hypothesis_pool.jsonl", "plan/research_plan.v1.json", "research/tree.json")

_EXPLORATION = re.compile(
    r"(?:这份|该|我的|现有|提供的|上传的).{0,12}(?:数据|样本).{0,16}(?:规律|分布|缺失|质量|能否|适不适合)"
    r"|(?:检查|探索|审计).{0,14}(?:数据|样本)"
    r"|\b(?:inspect|audit|explore|profile)\b.{0,36}\b(?:data|dataset|samples)\b", re.I,
)
_KNOWLEDGE = re.compile(
    r"区别|异同|有什么不同|适用.{0,6}场景|适合.{0,6}场景|综述|怎么(?:理解|定义)"
    r"|(?:有(?:什么|哪些|没有)|哪(?:些|种|类)|推荐)[^。！？!?]{0,16}(?:方法|办法|方案|方向|策略|技巧|思路|手段)"
    r"|^(?:请问[，, ]*)?(?:如何|怎样|怎么)(?:才能|能|更好地)?(?:提升|提高|改善|降低|优化)"
    r"|\b(?:difference|differences|what is|what are|which methods|survey|overview)\b"
    r"|\b(?:what|which)\b.{0,30}\b(?:methods|techniques|approaches|strategies|ways)\b", re.I,
)
_NO_EXPERIMENT = re.compile(
    r"(?:不要|无需|不用|不必|不需要|只做文献).{0,8}(?:实验|实测)"
    r"|\b(?:no need to|do not|don't|without)\b.{0,22}\b(?:experiment|benchmark)\b", re.I,
)
_RUN_REQUEST = re.compile(
    r"实测|跑.{0,4}实验|做.{0,4}实验|开展.{0,4}实验|训练并评估|(?:实证|实验)验证"
    r"|\b(?:run|conduct|perform)\b.{0,18}\b(?:an? )?(?:experiment|benchmark)\b", re.I,
)
_EFFECT = re.compile(
    r"(?:是否|能否|能不能|会不会|优于|验证|比较|评估)[^。！？!?]{0,60}"
    r"(?:准确率|召回率|误差|基线|轮廓系数|F1|ARI|NMI|RMSE)"
    r"|(?:准确率|召回率|误差|基线|轮廓系数|F1|ARI|NMI|RMSE)(?:吗|么)[？?]?$"
    r"|\b(?:does|whether|test|validate|outperform|compare)\b[^.!?]{0,100}"
    r"\b(?:accuracy|baseline|error|f1|ari|nmi|silhouette|rmse)\b", re.I,
)


def load_research_mode(root: Path) -> dict | None:
    path = root / MODE_PATH
    return validate_json(path, "research_mode") if path.is_file() else None


def _rule_decision(question: str) -> dict | None:
    no_experiment = _NO_EXPERIMENT.search(question)
    if _RUN_REQUEST.search(question) and not no_experiment:
        return {"mode": EXPERIMENTAL, "reason": "问题明确要求执行实验"}
    if _EXPLORATION.search(question):
        return {"mode": EXPLORATORY, "reason": "问题要求检查或探索给定数据"}
    if _KNOWLEDGE.search(question) or no_experiment:
        return {"mode": KNOWLEDGE, "reason": "问题要求方法建议、解释、场景比较或综述"}
    if _EFFECT.search(question):
        return {"mode": EXPERIMENTAL, "reason": "问题提出了可检验的比较和评价目标"}
    return None


def select_research_mode(root: Path, brief: ResearchBrief, classify: Callable[[ResearchBrief], dict]) -> dict:
    saved = load_research_mode(root)
    has_experiment = any((root / path).exists() for path in _EXPERIMENT_ARTIFACTS)
    decision = _rule_decision(brief.research_question)
    if saved:
        # 旧效果规则曾把开放式方法建议误判为实证。未建实验计划时可复用原文献纠正。
        if (saved != {"mode": EXPERIMENTAL, "reason": _LEGACY_EFFECT_REASON}
                or has_experiment or not decision or decision["mode"] != KNOWLEDGE):
            return saved
        validate_artifact("research_mode", decision)
        write_json_atomic((root / MODE_PATH).with_suffix(".previous.json"), saved)
    else:
        if has_experiment:
            decision = {"mode": EXPERIMENTAL, "reason": "继续已生成候选假设的研究"}
        elif decision is None:
            decision = classify(brief)
        validate_artifact("research_mode", decision)
    write_json_atomic(root / MODE_PATH, decision)
    return decision
