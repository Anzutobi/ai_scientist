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

_EXPLORATION = re.compile(
    r"(?:这份|该|我的|现有|提供的|上传的).{0,12}(?:数据|样本).{0,16}(?:规律|分布|缺失|质量|能否|适不适合)"
    r"|(?:检查|探索|审计).{0,14}(?:数据|样本)"
    r"|\b(?:inspect|audit|explore|profile)\b.{0,36}\b(?:data|dataset|samples)\b", re.I,
)
_KNOWLEDGE = re.compile(
    r"区别|异同|有什么不同|适用.{0,6}场景|适合.{0,6}场景|综述|有哪些(?:方法|方向|策略)"
    r"|有什么(?:方法|方向|策略)|怎么(?:理解|定义)"
    r"|\b(?:difference|differences|what is|what are|which methods|survey|overview)\b", re.I,
)
_NO_EXPERIMENT = re.compile(
    r"(?:不要|无需|不用|不必|不需要|只做文献).{0,8}(?:实验|实测)"
    r"|\b(?:no need to|do not|don't|without)\b.{0,22}\b(?:experiment|benchmark)\b", re.I,
)
_RUN_REQUEST = re.compile(
    r"实测|跑.{0,4}实验|做.{0,4}实验|开展.{0,4}实验|训练并评估"
    r"|\b(?:run|conduct|perform)\b.{0,18}\b(?:an? )?(?:experiment|benchmark)\b", re.I,
)
_EFFECT = re.compile(
    r"(?:是否|能否|能不能|优于|改善|提高|提升|降低|验证|比较|影响|改变).{0,60}"
    r"(?:准确率|召回率|指标|误差|性能|基线|效果|得分|轮廓系数|F1|ARI|NMI)"
    r"|\b(?:does|can|whether|test|validate|improve|change|outperform|compare)\b.{0,100}"
    r"\b(?:accuracy|performance|metric|baseline|error|f1|ari|nmi|silhouette|rmse)\b", re.I,
)


def load_research_mode(root: Path) -> dict | None:
    path = root / MODE_PATH
    return validate_json(path, "research_mode") if path.is_file() else None


def select_research_mode(root: Path, brief: ResearchBrief, classify: Callable[[ResearchBrief], dict]) -> dict:
    if saved := load_research_mode(root):
        return saved
    if any((root / item).is_file() for item in (
        "plan/hypothesis_pool.jsonl", "plan/research_plan.v1.json", "research/tree.json",
    )):
        decision = {"mode": EXPERIMENTAL, "reason": "继续已生成候选假设的研究"}
    else:
        question = brief.research_question
        run_requested = _RUN_REQUEST.search(question) and not _NO_EXPERIMENT.search(question)
        if _EXPLORATION.search(question) and not run_requested:
            decision = {"mode": EXPLORATORY, "reason": "问题要求检查或探索给定数据"}
        elif run_requested:
            decision = {"mode": EXPERIMENTAL, "reason": "问题明确要求执行实验"}
        elif _KNOWLEDGE.search(question) or _NO_EXPERIMENT.search(question):
            decision = {"mode": KNOWLEDGE, "reason": "问题要求解释、比较适用性或综述方法"}
        elif _EFFECT.search(question):
            decision = {"mode": EXPERIMENTAL, "reason": "问题要求验证指定指标或基线上的效果"}
        else:
            decision = classify(brief)
    validate_artifact("research_mode", decision)
    write_json_atomic(root / MODE_PATH, decision)
    return decision
