"""为新研究生成可辨识的短标题。"""
from __future__ import annotations

import json
from pathlib import Path

from ..contracts.loader import ContractError
from .budget import BudgetError, ResearchChat
from .layout import title_slug


def study_title(root: Path, question: str, domain: str) -> str:
    """通过共享预算生成短标题，模型不可用时使用研究问题。"""
    try:
        response = ResearchChat(root).request([
            {"role": "system", "content": "给研究问题取一个简短、具体的目录标题。只返回 JSON 对象，字段 title。"
                                           "标题用与问题一致的语言，保留研究对象和比较方法，最多 20 个字符。"},
            {"role": "user", "content": json.dumps({"question": question[:1000], "domain": domain[:100]},
                                                    ensure_ascii=False)},
        ], timeout=12)
    except (BudgetError, ContractError, TimeoutError, ValueError):
        return title_slug(question)
    title = response.get("title") if isinstance(response, dict) else None
    if isinstance(title, str) and title.strip() and title_slug(title) != "研究任务":
        return title_slug(title)
    return title_slug(question)
