"""用固定研究设计演示本地 CPU 训练、Supervisor 核验和进展报告。"""
from __future__ import annotations

from importlib.util import find_spec
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

import yaml

from .. import orchestrator
from ..contracts.loader import ContractError, now_iso, read_yaml, validate_artifact, write_json_atomic
from ..stages.base import Check, GateResult
from ..stages.registry import supervisor_root
from .catalog import experiment_entry
from .execution import ExecutionError, SupervisorAdapter
from .layout import overview_path
from .manager import ExperimentManager
from .report import write_report

PROJECT = Path(__file__).resolve().parents[3]
DEMOS = {
    "iris": (
        "sklearn.iris.v1", "在 Iris 鸢尾花分类中，使用随机森林能比基本 KNN 提高准确率吗？",
        (("classification.random_forest", "随机森林能比基本 KNN 提高 Iris 分类准确率。"),
         ("classification.scaled_logistic", "标准化后的逻辑回归能比基本 KNN 提高 Iris 分类准确率。")),
        0.01,
    ),
    "diabetes": (
        "sklearn.diabetes.v1", "在 Diabetes 表格回归中，随机森林能比岭回归降低预测误差吗？",
        (("regression.random_forest", "随机森林能比岭回归降低 Diabetes 数据的平均绝对误差。"),
         ("regression.decision_tree", "决策树能比岭回归降低 Diabetes 数据的平均绝对误差。")),
        1.0,
    ),
}
NOTE = "本地演示使用预置候选与固定判断规则，省略在线检索和模型调用。训练、指标计算和交付核验均在本机真实执行。"


class DemoPlanner:
    """把固定示例设计交给真实 Manager，并按示例预登记条件判断结果。"""

    def __init__(self, entry: dict, minimum: float) -> None:
        """记录示例的数据目录条目和预登记改善下限。"""
        self.entry, self.minimum = entry, minimum

    def design_pilot(self, brief, hypothesis, research_id, catalog, experiment_id, kind, previous, **context) -> dict:
        """为示例候选生成可交给真实 Supervisor 的配对实验协议。"""
        data = self.entry
        primary, secondary = data["metrics"]
        fixed_refs = ("executor_id", "dataset_ref", "dataset_name", "split_ref", "baseline_ref",
                      "evaluator_ref", "task_type", "metric_directions")
        return {
            **{key: data[key] for key in fixed_refs},
            "schema_version": 1, "experiment_id": experiment_id, "hypothesis_id": hypothesis["hypothesis_id"],
            "experiment_kind": kind, "research_question": brief.research_question,
            "method_ref": hypothesis["method_candidates"][0],
            "primary_metric": primary, "secondary_metrics": [secondary], "min_effect": self.minimum,
            "seeds": [42] if kind == "PILOT" else [42, 43, 44],
            "resource_budget": {"max_wall_seconds": 90, "max_evaluator_calls": len(data["metrics"])},
            "controls": {"same_data_split": True, "paired_seed": True},
            "promotion_conditions": [f"{primary} 朝更优方向的平均改善至少为 {self.minimum:g}。"],
            "stop_conditions": ["当前实验的改善量低于预置条件时，尝试下一个候选。"],
            "source_plan_version": "RP_v1", "benchmark_context": "示例采用同一划分上重新训练的本地基线。",
        }

    def analyze_experiment(self, spec, result, context) -> dict:
        """依据真实可信指标返回演示建议，由 Manager 应用状态迁移。"""
        improvement = result["metrics"][f"improvement_{spec['primary_metric']}"]
        meets = improvement >= self.minimum
        return {
            "schema_version": 1, "assessment_id": result["run_id"] + "-assessment",
            "run_id": result["run_id"], "experiment_id": spec["experiment_id"],
            "verification_status": result["verification_status"], "metrics": result["metrics"],
            "supporting_evidence_ids": result["evaluation_ids"] if meets else [],
            "contradicting_evidence_ids": [],
            "scientific_status": "PRELIMINARY_SUPPORT" if meets else "INCONCLUSIVE",
            "recommended_action": "PROMOTE_TO_FEASIBILITY" if meets else "SWITCH_HYPOTHESIS",
            "limitations": ["仅用于本地流程演示，结果限于此数据集和划分。"],
            "reasoning_summary": f"本次主指标改善量为 {improvement:+.4f}，演示条件要求至少 {self.minimum:g}。",
        }


def _seed_plan(root: Path, run_id: str, question: str, entry: dict, candidates: tuple) -> None:
    """写入标明来源的固定候选和演示推荐，供 Manager 正常读取。"""
    case_ref = "LOCAL_DEMO_DESIGN"
    hypotheses = [{
        "hypothesis_id": f"H{index}", "claim": claim,
        "mechanism": "比较两种已登记模型在固定划分上的预测表现。",
        "novelty_gap": "演示检验可复现的局部比较，研究创新性留待文献验证。",
        "related_evidence_ids": [case_ref], "predictions": [claim],
        "falsification_criteria": ["观察到候选相对基线未达到预登记的改善量。"], "confounders": [],
        "dataset_candidates": [entry["dataset_ref"]], "baseline_candidates": [entry["baseline_ref"]],
        "method_candidates": [method], "metric_candidates": entry["metrics"],
        "expected_cost": {"wall_minutes": 2, "api_cost_usd": 0},
        **{name: {"score": 0.5, "reason": "固定本地示例，适合检验训练与核验流程。"}
           for name in ("feasibility", "performance_value", "discovery_value")},
        "candidate_experiment_id": entry["executor_id"],
    } for index, (method, claim) in enumerate(candidates, 1)]
    plan = {
        "schema_version": 1, "research_id": run_id, "research_question": question,
        "literature_synthesis": {"summary": "在同一留出划分上比较预置模型与登记基线。", "research_gaps": [], "unknowns": [],
                                 "evidence_refs": [case_ref]},
        "hypotheses": hypotheses, "created_at": now_iso(),
    }
    validate_artifact("research_plan", plan)
    write_json_atomic(root / "plan" / "research_plan.v1.json", plan)
    write_json_atomic(root / "plan" / "recommendation.json", {
        "recommended_hypothesis_id": "H1", "reason": "固定示例优先比较随机森林与登记基线。",
        "risks": [], "evidence_refs": [case_ref],
    })


def run_demo(name: str, output: Path | None) -> int:
    """启动本机演示，保留真实实验与可直接打开的报告。"""
    if find_spec("sklearn") is None:
        print('请在当前 Python 环境安装项目研究依赖  python -m pip install -e ".[research]"', file=sys.stderr)
        return 2
    from ..study_cli import _progress

    executor_id, question, candidates, minimum = DEMOS[name]
    entry = experiment_entry(executor_id)
    task = read_yaml(PROJECT / "configs" / "feasibility_task.yaml")
    task.update(task_id=f"local-demo-{name}", question=question, notes=NOTE, deliverables=["raw_runs", "analysis_report"])
    task.pop("background", None)
    task["constraints"].update(offline=True, no_paid_apis=True)
    task["budget"].update(max_cost_usd=0, max_wall_minutes=10)
    output = output.expanduser().resolve() if output else PROJECT / "runs" / "demo"
    with TemporaryDirectory(prefix="scientist-demo-") as temporary:
        source = Path(temporary) / "task.yaml"
        source.write_text(yaml.safe_dump(task, allow_unicode=True, sort_keys=False), encoding="utf-8")
        root = orchestrator.create_run(source, output)
    state = orchestrator.load_state(root)
    state["stage"] = "EXP"
    root = orchestrator.name_research_run(root, state, f"{entry['dataset_name']}本地演示")
    print(f"本地训练示例 · {entry['dataset_name']}")
    print(NOTE)
    _seed_plan(root, state["run_id"], question, entry, candidates)
    tree = None
    try:
        tree = ExperimentManager(root, state, task, DemoPlanner(entry, minimum),
                                 SupervisorAdapter(supervisor_root()), on_event=_progress).run()
        state.update(status="DONE", stage="DONE")
    except (ExecutionError, ContractError, OSError) as exc:
        state["status"] = "BLOCKED"
        gate = orchestrator.build_gate("EXP", GateResult(checks=[Check("DEMO-EXP", False, detail=str(exc))]))
        write_json_atomic(root / "gates" / orchestrator.GATE_FILES["EXP"], gate)
        print(f"示例暂停 · {exc}", file=sys.stderr)
    orchestrator.save_state(root, state)
    write_report(root, state, tree)
    print(f"运行总览      {overview_path(root, state)}")
    if tree is None:
        return 2
    verified = sum(node["status"] == "VERIFIED" for node in tree["nodes"] if node.get("spec"))
    print(f"已核验实验    {verified} 项")
    return 0 if verified else 2
