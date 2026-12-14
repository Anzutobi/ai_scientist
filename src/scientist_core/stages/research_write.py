"""按研究模式交付知识报告或哈希约束的实验 Writer 产物。"""
import os

from ..contracts.loader import ContractError
from ..research.budget import BudgetError, BudgetExhausted, ResearchChat
from ..research.intent import KNOWLEDGE, load_research_mode
from ..research.knowledge import MARKDOWN_PATH, REPORT_PATH, load_knowledge_report
from ..research.paper_artifacts import write_academic_paper_artifacts
from ..research.report import write_knowledge_markdown
from ..research.writer import write_research_report
from .base import Check, GateResult, StageContext


class ResearchWriteStage:
    """将终态可写研究的冻结证据交给 Writer，并保持知识综合旧入口。"""

    name = "WRITE"
    reads = (REPORT_PATH, "research/tree.json", "H*/runs/*/analysis/dossier.json")
    writes = (MARKDOWN_PATH, "paper/")

    def run(self, ctx: StageContext) -> GateResult:
        """按 research_mode 生成知识报告或实验型论文章节与 claims 清单。"""
        try:
            mode = load_research_mode(ctx.run_dir)
            if mode and mode["mode"] == KNOWLEDGE:
                report = load_knowledge_report(ctx.run_dir)
                write_knowledge_markdown(ctx.run_dir, report)
                return GateResult(checks=[Check("KNOWLEDGE-REPORT", True, detail="LITERATURE_ONLY")],
                                  artifacts=[REPORT_PATH, MARKDOWN_PATH])

            tree_path = ctx.path("research", "tree.json")
            if not tree_path.is_file():
                return GateResult(checks=[Check("WRITER-INPUT", True,
                                                detail="没有 Research Tree，跳过实验型 Writer")])
            tree = ctx.read_json("research", "tree.json")
            if tree.get("status") not in {"FEASIBILITY_COMPLETE", "INCONCLUSIVE", "CONDITIONS_LIMITED"}:
                return GateResult(checks=[Check("WRITER-ELIGIBILITY", True,
                                                detail=f"{tree.get('status')} 不是可写作终态")],
                                  artifacts=["research/tree.json"])
            if not any(node.get("status") == "VERIFIED" and node.get("result") for node in tree["nodes"]):
                return GateResult(checks=[Check("WRITER-NO-SCIENTIFIC-RESULT", True, "warn",
                                                "当前只有执行条件/治理记录，未生成科学负结果报告。")],
                                  artifacts=["research/tree.json"])
            result = write_research_report(ctx.run_dir, ResearchChat(ctx.run_dir))
        except BudgetError as error:
            waiting_budget = isinstance(error, BudgetExhausted)
            return GateResult(checks=[Check("RESEARCH-WRITER", False, detail=str(error))],
                              artifacts=["paper/writer_input.json"], wait_for_human=waiting_budget)
        except (ContractError, OSError, TypeError, ValueError) as error:
            return GateResult(checks=[Check("RESEARCH-WRITER", False, detail=str(error))],
                              artifacts=["paper/writer_input.json"], wait_for_human=True)
        artifacts = ["paper/writer_input.json", result["paper"], result["claims"], result["checklist"]]
        if (ctx.run_dir / "paper" / "result_claims.jsonl").is_file():
            artifacts.append("paper/result_claims.jsonl")
        writer_check = Check("RESEARCH-WRITER", True, detail=f"claims={result['claim_count']}")
        configured = bool((ctx.task.get("writing") or {}).get("generate_academic_paper", False))
        override = os.environ.get("SCIENTIST_GENERATE_ACADEMIC_PAPER", "").strip().casefold()
        academic_enabled = configured or override in {"1", "true", "yes", "on"}
        if not academic_enabled:
            return GateResult(
                checks=[writer_check, Check("PAPER-LATEX-SKIPPED", True, "warn",
                                            "writing.generate_academic_paper=false，保留 Markdown、claims 和 checklist")],
                artifacts=artifacts,
            )
        try:
            paper_artifacts = write_academic_paper_artifacts(ctx.run_dir)
        except (ContractError, OSError, TypeError, ValueError) as error:
            return GateResult(checks=[writer_check, Check("PAPER-LATEX-SOURCE", False, detail=str(error))],
                              artifacts=artifacts, wait_for_human=True)
        return GateResult(
            checks=[writer_check]
                   + [Check(item["id"], item["ok"], item["severity"], item["detail"])
                      for item in paper_artifacts["checks"]],
            artifacts=[*artifacts, *paper_artifacts["artifacts"]],
        )
