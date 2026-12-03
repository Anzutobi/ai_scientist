"""Research LIT：重用现有检索、抽取和深读管线，增加共享调用预算。"""

from __future__ import annotations

from dataclasses import replace

from ..capabilities.claim_extraction import extract_claims
from ..capabilities.deep_read import deep_read
from ..capabilities.query_planner import plan_query
from ..research.budget import BudgetError, ResearchChat
from .base import Check, GateResult, StageContext
from .literature import LiteratureStage


class ResearchLiteratureStage:
    """只替换模型入口，不另造文献检索服务。"""

    name = "LIT"
    reads = ("task.yaml",)
    writes = ("literature/",)

    def run(self, ctx: StageContext) -> GateResult:
        """在一次研究调用账本内执行初筛或 Planner 请求的深读/补查。"""
        if ctx.task.get("constraints", {}).get("offline"):
            return GateResult(checks=[Check("RESEARCH-OFFLINE", False, detail="任务约束禁止联网检索")])
        try:
            chat = ResearchChat(ctx.run_dir)

            def query_plan(question: str, domain: str = ""):
                """要求 LLM 整理查询，不读全局覆盖查询策略的环境变量。"""
                return plan_query(question, domain, planner="llm", chat=chat, respect_env=False)

            def claims(papers):
                """从摘要提取带原文引文的论断。"""
                return extract_claims(papers, use_llm=True, chat=chat)

            def reader(paper):
                """使用共享预算调用全文方法和实验细节抽取。"""
                return deep_read(paper, use_llm=True, chat=chat)

            result = LiteratureStage(planner=query_plan, claim_extractor=claims, deep_reader=reader).run(ctx)
            # PLAN 可补查，或将零证据明确写入报告。来源追溯和预算错误仍会阻断。
            result.checks = [replace(check, severity="warn") if check.id == "LIT-SOURCES" else check
                             for check in result.checks]
            return result
        except BudgetError as exc:
            return GateResult(checks=[Check("RESEARCH-MODEL-BUDGET", False, detail=str(exc))])
