"""EXP 入口，在原编排器中推进研究循环。"""
from functools import partial
from pathlib import Path

from ..contracts.loader import ContractError
from ..research.budget import BudgetError, ResearchChat
from ..research.execution import ExecutionError, SupervisorAdapter
from ..research.generated_worker import DEFAULT_WORKER_REPAIRS
from ..research.intent import INNOVATION, load_research_mode
from ..research.layout import overview_path
from ..research.manager import ExperimentManager
from ..research.planner import PlannerError, ResearchPlanner
from ..research.protocol_management import ProtocolManagement
from .base import Check, GateResult, StageContext


class ResearchExperimentStage:
    """启动 Manager，将研究终态和可行性报告交给现有运行门禁。"""

    name = "EXP"
    reads = ("plan/",)
    writes = ("research/", "H*/", "总览.md")

    def __init__(self, supervisor_root: Path) -> None:
        """记录操作者指定的监督项目位置。"""
        self.supervisor_root = supervisor_root

    def run(self, ctx: StageContext) -> GateResult:
        """执行已规划的候选，遇到缺配置或契约异常时保留检查点。"""
        task = dict(ctx.task)  # 编排器已应用本次运行的预算增量。
        constraints = task.get("constraints", {})
        try:
            chat = ResearchChat(ctx.run_dir)
            protocol = ProtocolManagement(ctx.run_dir, dict(ctx.state), task, chat, chat.config.model)
            planner = ResearchPlanner(
                chat,
                exploration_enabled=bool(constraints.get("exploration_enabled", False)),
            )
            mode = load_research_mode(ctx.run_dir)
            manager = ExperimentManager(
                ctx.run_dir, dict(ctx.state), task,
                planner, SupervisorAdapter(
                    self.supervisor_root, worker_chat=chat.request,
                    generated_chat=partial(chat.request, max_tokens=2048),
                    max_resource_bytes=int(constraints.get("max_dataset_gb", 1) * 10**9),
                    offline=constraints.get("offline", False),
                    max_repairs=ctx.task["budget"].get("max_worker_repairs", DEFAULT_WORKER_REPAIRS),
                    input_run=ctx.run_dir,
                    enable_dataset_audit=True,
                    analysis_protocol_review=protocol.review_analysis,
                    dataset_feasibility_review=planner.assess_dataset,
                    preflight_resources=ctx.run_dir if mode and mode["mode"] == INNOVATION else None,
                ),
                on_event=ctx.on_event,
                protocol=protocol,
            )
            tree = manager.run()
        except (ContractError, BudgetError, PlannerError, ExecutionError, OSError) as exc:
            return GateResult(checks=[Check("RESEARCH-EXP", False, detail=str(exc))])
        if tree["status"] == "WAITING_HUMAN":
            decision = tree.get("pending_decision") or tree.get("pending_protocol_review", {})
            return GateResult(
                checks=[Check("RESEARCH-DECISION", False, detail=decision.get("reason", "需要用户决定下一研究路线。"))],
                artifacts=["research/tree.json", overview_path(ctx.run_dir, ctx.state).relative_to(ctx.run_dir).as_posix()],
                wait_for_human=True,
            )
        if tree["status"] in {"BUDGET_EXHAUSTED", "COMPONENT_PAUSED", "SUPERVISION_BLOCKED", "BUDGET_PAUSED"}:
            return GateResult(
                checks=[Check("RESEARCH-PAUSED", False, detail=tree.get("termination_reason") or tree["status"])],
                artifacts=["research/tree.json", overview_path(ctx.run_dir, ctx.state).relative_to(ctx.run_dir).as_posix()],
                wait_for_human=True,
            )
        complete = tree["status"] in {"FEASIBILITY_COMPLETE", "INCONCLUSIVE", "CONDITIONS_LIMITED"}
        return GateResult(
            checks=[Check("RESEARCH-EXP", complete, "warn", tree["status"] + " " + tree["termination_reason"])],
            artifacts=["research/tree.json", overview_path(ctx.run_dir, ctx.state).relative_to(ctx.run_dir).as_posix()],
        )
