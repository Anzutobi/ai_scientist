"""用固定研究设计演示本地 CPU 训练、Supervisor 核验和进展报告。"""
from __future__ import annotations

from functools import partial
from importlib.util import find_spec
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

import yaml

from .. import orchestrator
from ..contracts.loader import ContractError, now_iso, read_yaml, validate_artifact, write_json_atomic
from ..stages.base import Check, GateResult
from ..stages.registry import supervisor_root
from .budget import BudgetError, ResearchChat
from .catalog import experiment_entry
from .execution import ExecutionError, SupervisorAdapter
from .layout import overview_path
from .manager import ExperimentManager
from .report import write_report
from .resources import GENERATED, generated_entry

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

    def __init__(self, minimum: float) -> None:
        """记录示例预登记的改善下限。"""
        self.minimum = minimum

    def design_pilot(self, brief, hypothesis, research_id, catalog, experiment_id, kind, previous, **context) -> dict:
        """为示例候选生成可交给真实 Supervisor 的配对实验协议。"""
        data = catalog[0]
        primary, secondary = data["metrics"]
        fixed_refs = ("executor_id", "dataset_ref", "dataset_name", "split_ref", "baseline_ref",
                      "evaluator_ref", "task_type", "metric_directions")
        return {
            **{key: data[key] for key in fixed_refs},
            **({"generated_plan": hypothesis["generated_plan"]} if "generated_plan" in hypothesis else {}),
            "schema_version": 1, "experiment_id": experiment_id, "hypothesis_id": hypothesis["hypothesis_id"],
            "experiment_kind": kind, "research_question": brief.research_question,
            "method_ref": hypothesis["method_candidates"][0],
            "primary_metric": primary, "secondary_metrics": [secondary], "min_effect": self.minimum,
            "seeds": [42] if kind == "PILOT" else [42, 43, 44],
            "resource_budget": {"max_wall_seconds": 180 if data["executor_id"] == GENERATED else 90,
                                "max_evaluator_calls": len(data["metrics"])},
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


def _seed_plan(root: Path, run_id: str, question: str, entry: dict, candidates: tuple,
               external: dict | None = None, minimum: float = 0.0) -> None:
    """写入标明来源的固定候选和演示推荐，供 Manager 正常读取。"""
    case_ref = "LOCAL_DEMO_DESIGN"
    metric = entry["metrics"][0]
    direction = entry.get("metric_directions", {}).get(metric, "maximize")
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
        "scientific_claims": [{
            "claim_id": "C1", "statement": claim, "metric": metric,
            "direction": direction, "required_stage": "CONFIRMATION",
            "role": "primary", "minimum_effect": minimum,
        }],
        **({"generated_plan": external} if external else {}),
    } for index, (method, claim) in enumerate(candidates, 1)]
    plan = {
        "schema_version": 1, "research_id": run_id, "research_question": question,
        "literature_synthesis": {"summary": "在同一留出划分上比较预置模型与登记基线。", "research_gaps": [], "unknowns": [],
                                 "evidence_refs": [case_ref]},
        "hypotheses": hypotheses, "claim_contract": "REQUIRED", "created_at": now_iso(),
    }
    validate_artifact("research_plan", plan)
    write_json_atomic(root / "plan" / "research_plan.v1.json", plan)
    write_json_atomic(root / "plan" / "recommendation.json", {
        "recommended_hypothesis_id": "H1", "reason": "固定示例优先验证第一个候选模型。",
        "risks": [], "evidence_refs": [case_ref],
    })


def _pretrained_demo() -> tuple:
    """给通用 Worker 一个真实的公开 BERT 对照和微调任务。"""
    model = "google/bert_uncased_L-2_H-128_A-2"
    revision = "30b0a37ccaaa32f332884b96992754e246e48c5f"
    dataset_revision = "00ea8ccb7a54b4e3780a3e51aa3f80361ff849c0"
    plan = {
        "task_type": "classification", "packages": ["torch", "transformers", "safetensors"],
        "dataset": {"ref": "SetFit SST2", "format": "jsonl", "target": "label", "features": ["text"],
                    "max_rows": 72, "revision": dataset_revision,
                    "source": f"https://huggingface.co/datasets/SetFit/sst2/resolve/{dataset_revision}/train.jsonl"},
        "assets": [{"name": name, "source": f"https://huggingface.co/{model}/resolve/{revision}/{name}",
                    "revision": revision, "license": "Apache-2.0"}
                   for name in ("config.json", "vocab.txt", "model.safetensors")],
        "metrics": {"accuracy": {"recipe": "accuracy", "direction": "maximize"},
                    "macro_f1": {"recipe": "macro_f1", "direction": "maximize"}},
    }
    common = ("本地小型 Google BERT，torch.manual_seed(seed)，从 config/vocab/safetensors 加载，"
              "使用 BertTokenizer 和 BertModel，CLS 接线性层，AdamW 训练一轮，CPU、batch=8、长度至多32")
    baseline = common + "。冻结 BERT，仅训练线性层，学习率 0.001。"
    candidates = (
        (common + "。微调 BERT 和线性层，学习率 0.001。",
         "全模型微调能改善固定样本情感分类的准确率。"),
        (common + "。仅微调 BERT 最后一层和线性层，学习率 0.001。",
         "微调最后一层能改善固定样本情感分类的准确率。"),
    )
    return "小型预训练 BERT 的微调能否改善英文短句情感分类？", baseline, candidates, plan, 0.01


def run_demo(name: str, output: Path | None) -> int:
    """启动本机演示，保留真实实验与可直接打开的报告。"""
    if name in DEMOS and find_spec("sklearn") is None:
        print('请在当前 Python 环境安装项目研究依赖  python -m pip install -e ".[research]"', file=sys.stderr)
        return 2
    from ..study_cli import _progress

    external = None
    if name == "generated":
        question = "公开红酒质量数据上，自编的二阶岭回归能改善线性对照的质量评分预测吗？"
        baseline = "用 NumPy 实现带截距的线性岭回归，alpha=1，标准化仅用训练集"
        candidates = (
            ("用 NumPy 实现二阶特征岭回归，alpha=1", "二阶特征的岭回归能改善红酒质量预测。"),
            ("用 NumPy 实现 9 邻居的距离加权回归", "距离加权回归能改善红酒质量评分预测。"),
        )
        external = {
            "task_type": "regression", "packages": ["numpy"], "dataset": {
                "ref": "UCI Wine Quality Red", "format": "csv", "target": "quality", "delimiter": ";",
                "source": "https://archive.ics.uci.edu/ml/machine-learning-databases/wine-quality/winequality-red.csv",
                "license": "CC BY 4.0",
            }, "metrics": {
                "mae": {"recipe": "mae", "direction": "minimize"},
                "clipped_mae": {
                    "recipe": "mean_formula", "formula": "min(2, abs(pred - target))", "direction": "minimize",
                    "checks": [
                        {"targets": [0, 0], "predictions": [1, 5], "expected": 1.5},
                        {"targets": [2, 3], "predictions": [2, 3], "expected": 0},
                    ],
                },
            },
        }
        minimum = 0.02
    elif name == "pretrained":
        question, baseline, candidates, external, minimum = _pretrained_demo()
    if external:
        entry = generated_entry({"generated_plan": external, "baseline_candidates": [baseline],
                                 "dataset_candidates": [external["dataset"]["ref"]],
                                 "method_candidates": [method for method, _ in candidates]})
    else:
        executor_id, question, candidates, minimum = DEMOS[name]
        entry = experiment_entry(executor_id)
    task = read_yaml(PROJECT / "configs" / "feasibility_task.yaml")
    note = ("固定问题和实验设计。Worker 使用已配置的 LLM 编写代码，并在本机训练、预测。"
            if external else NOTE)
    task.update(task_id=f"local-demo-{name}", question=question, notes=note, deliverables=["raw_runs", "analysis_report"])
    task.pop("background", None)
    task["constraints"].update(offline=not external, no_paid_apis=not external)
    task["budget"].update(max_cost_usd=1.0 if external else 0, max_wall_minutes=10)
    output = output.expanduser().resolve() if output else PROJECT / "runs" / "demo"
    with TemporaryDirectory(prefix="scientist-demo-") as temporary:
        source = Path(temporary) / "task.yaml"
        source.write_text(yaml.safe_dump(task, allow_unicode=True, sort_keys=False), encoding="utf-8")
        root = orchestrator.create_run(source, output)
    state = orchestrator.load_state(root)
    state["stage"] = "EXP"
    root = orchestrator.name_research_run(root, state, f"{entry['dataset_name']}本地演示")
    print(f"本地训练示例 · {entry['dataset_name']}")
    print(note)
    _seed_plan(root, state["run_id"], question, entry, candidates, external, minimum)
    tree = None
    try:
        chat = partial(ResearchChat(root).request, max_tokens=2048 if name == "pretrained" else 1536) if external else None
        tree = ExperimentManager(root, state, task, DemoPlanner(minimum),
                                 SupervisorAdapter(supervisor_root(), worker_chat=chat),
                                 on_event=_progress).run()
        state.update(status="DONE", stage="DONE")
    except (BudgetError, ExecutionError, ContractError, OSError) as exc:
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
