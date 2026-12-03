"""将 PLAN 保存的知识综合交付为可阅读的报告。"""
from ..contracts.loader import ContractError
from ..research.knowledge import MARKDOWN_PATH, REPORT_PATH, load_knowledge_report
from ..research.report import write_knowledge_markdown
from .base import Check, GateResult, StageContext


class ResearchWriteStage:
    name = "WRITE"
    reads = (REPORT_PATH,)
    writes = (MARKDOWN_PATH,)

    def run(self, ctx: StageContext) -> GateResult:
        try:
            report = load_knowledge_report(ctx.run_dir)
            write_knowledge_markdown(ctx.run_dir, report)
        except (ContractError, OSError) as exc:
            return GateResult(checks=[Check("KNOWLEDGE-REPORT", False, detail=str(exc))])
        return GateResult(
            checks=[Check("KNOWLEDGE-REPORT", True, detail="LITERATURE_ONLY")],
            artifacts=[REPORT_PATH, MARKDOWN_PATH],
        )
