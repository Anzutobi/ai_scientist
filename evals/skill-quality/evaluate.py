"""比较 Skill 开关下 Planner 与 Protocol Reviewer 的真实输出。

用法（仓库根目录）：
    python evals/skill-quality/evaluate.py --ids E1,E6,E7 --repeats 3 \
        --output runs/skill-quality-eval

Planner 任务会依次调用真实 ``generate_hypotheses()`` 与 ``design_pilot()``，保存完整
ExperimentSpec；Reviewer 任务使用 Schema 合法的 ExperimentSpec 并通过真实
``ProtocolManagement.experiment()`` 审核。默认每个任务重复 3 次，并按随机顺序运行
Skill / No-Skill 条件。模型原始输出、加载的 Skill、模型参数、用量、耗时、任务与
rubric 都保存在 run 子目录；不自动生成质量分数，rubric 仍由人工核对。
"""
from __future__ import annotations

import argparse
from copy import deepcopy
import json
import random
import re
import sys
import time
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from scientist_core.capabilities import llm  # noqa: E402
from scientist_core.contracts.loader import now_iso, write_json_atomic  # noqa: E402
from scientist_core.research import planner as planner_module  # noqa: E402
from scientist_core.research import protocol_management as protocol_module  # noqa: E402
from scientist_core.research.catalog import CATALOG, experiment_entry  # noqa: E402
from scientist_core.research.intent import DIRECT_EXPERIMENT, INNOVATION  # noqa: E402
from scientist_core.research.models import ResearchBrief  # noqa: E402
from scientist_core.research.planner import ResearchPlanner  # noqa: E402
from scientist_core.research.protocol_management import (  # noqa: E402
    REVIEW_PROMPT_VERSION,
    ProtocolManagement,
    digest,
)
from scientist_core.research.resources import GENERATED, generated_entry  # noqa: E402

_ORIGINAL_PLANNER_CONTEXT = planner_module.skill_context_for
_ORIGINAL_PROTOCOL_CONTEXT = protocol_module.skill_context_for
_ORIGINAL_INNOVATION_GUIDANCE = planner_module.INNOVATION_GUIDANCE
_USAGE: list[dict] = []
_PROMPTS: list[list[dict]] = []

BUDGET = {"max_wall_minutes": 30, "max_cost_usd": 1.0, "max_experiment_cells": 12}
EVIDENCE = [
    {"evidence_id": "EV_001", "paper_id": "PAPER_A",
     "claim": "类别不平衡会损害少数类识别，重采样与代价敏感方法各有适用条件。"},
    {"evidence_id": "EV_002", "paper_id": "PAPER_B",
     "claim": "训练与评价数据隔离是可靠性能估计的前提。"},
]
SYNTHESIS = {
    "summary": "现有研究提示需要受控比较、明确数据边界和与主张对应的测量。",
    "research_gaps": ["针对当前问题的机制性证据有限，需要可证伪实验。"],
    "unknowns": [], "evidence_refs": ["EV_001", "EV_002"],
}


def chat(messages):
    """调用项目配置的模型，并记录服务返回的 token 用量。"""
    _PROMPTS.append(messages)
    result, usage = llm.chat_json_with_usage(messages, enable_thinking=False)
    _USAGE.append(usage)
    return result


def set_skill_condition(enabled: bool) -> None:
    """通过返回空上下文关闭 Skill，避免改动正式调用路径。"""
    if enabled:
        planner_module.skill_context_for = _ORIGINAL_PLANNER_CONTEXT
        protocol_module.skill_context_for = _ORIGINAL_PROTOCOL_CONTEXT
        planner_module.INNOVATION_GUIDANCE = _ORIGINAL_INNOVATION_GUIDANCE
    else:
        planner_module.skill_context_for = lambda *args, **kwargs: ""
        protocol_module.skill_context_for = lambda *args, **kwargs: ""
        planner_module.INNOVATION_GUIDANCE = ""


def _usage_summary() -> dict:
    return {
        "calls": len(_USAGE),
        "prompt_tokens": sum(int(item.get("prompt_tokens", 0)) for item in _USAGE),
        "completion_tokens": sum(int(item.get("completion_tokens", 0)) for item in _USAGE),
    }


def _model_metadata() -> dict:
    config = llm.config_from_env()
    return {
        "model": config.model,
        "base_url": config.base_url,
        "temperature": config.temperature,
        "max_tokens": config.max_tokens,
        "timeout_seconds": config.timeout,
    }


def _brief(task: dict) -> ResearchBrief:
    return ResearchBrief(
        str(task["question"]), str(task.get("domain") or "machine-learning"),
        dict(BUDGET), {"no_paid_apis": False}, str(task.get("background") or ""),
    )


def _select_hypothesis(hypotheses: list[dict], catalog: list[dict]) -> tuple[dict, str]:
    """用确定性规则选一个可设计假设，避免额外的模型选择引入对比噪声。"""
    catalog_ids = {entry.get("executor_id") for entry in catalog}
    compatible = [item for item in hypotheses
                  if item.get("candidate_experiment_id") in catalog_ids
                  or (item.get("candidate_experiment_id") == GENERATED
                      and isinstance(item.get("generated_plan"), dict))]
    pool = compatible or hypotheses

    def score(item: dict) -> tuple:
        feasibility = (item.get("feasibility") or {}).get("score", 0)
        discovery = (item.get("discovery_value") or {}).get("score", 0)
        performance = (item.get("performance_value") or {}).get("score", 0)
        cost = (item.get("expected_cost") or {}).get("wall_minutes", float("inf"))
        return (feasibility, discovery, performance, -float(cost))

    selected = max(pool, key=score)
    if any(item is selected for item in compatible):
        reason = "在可执行假设中按 feasibility、discovery、performance 与成本选择"
    else:
        reason = "假设使用当前未提供目录条目的执行器；作为能力边界候选保留"
    return selected, reason


def _design_entry(hypothesis: dict) -> dict:
    """按假设的执行器选择真实 Planner.design_pilot 所需目录条目。"""
    candidate = str(hypothesis.get("candidate_experiment_id") or "")
    if candidate == GENERATED:
        if not isinstance(hypothesis.get("generated_plan"), dict):
            raise ValueError("假设声明 python.generated.v1 但缺少 generated_plan")
        return generated_entry(hypothesis)
    entry = experiment_entry(candidate)
    if entry is None:
        entry = next((item for item in CATALOG if item.get("executor_id") == candidate), None)
    if entry is None:
        raise ValueError(f"假设执行器 {candidate} 不在当前实验目录，无法调用真实 design_pilot")
    return entry


def run_planner(task: dict, condition: str, repeat: int) -> dict:
    """运行真实的假设生成与 ExperimentSpec 设计入口。"""
    started = time.time()
    brief = _brief(task)
    planner = ResearchPlanner(chat_json=chat)
    result = {
        "task_id": task["id"], "kind": "planner", "condition": condition, "repeat": repeat,
        "hypotheses": None, "selected_hypothesis_id": None, "selection_rule": None,
        "design": None, "errors": [],
        "usage": None, "started_at": now_iso(), "duration_seconds": None,
    }
    try:
        hypotheses = planner.generate_hypotheses(brief, SYNTHESIS, EVIDENCE, CATALOG)
        result["hypotheses"] = hypotheses
        selected, reason = _select_hypothesis(hypotheses, list(CATALOG))
        result["selected_hypothesis_id"] = selected.get("hypothesis_id")
        result["selection_rule"] = reason
        kind = str(task.get("design_kind") or "PILOT").upper()
        try:
            entry = _design_entry(selected)
        except ValueError as error:
            result["design"] = {"experiment_spec": None, "capability_boundary": str(error)}
            result["errors"].append(f"capability_boundary: {error}")
        else:
            experiment_id = f"EVAL-{task['id']}-R{repeat}-{kind}"
            try:
                spec = planner.design_pilot(
                    brief, selected, f"eval-{task['id'].lower()}-r{repeat}",
                    [entry], experiment_id, kind, None,
                )
                result["design"] = {"experiment_spec": spec}
            except Exception as error:  # noqa: BLE001
                result["design"] = {"experiment_spec": None, "error": f"{type(error).__name__}: {error}"}
                result["errors"].append(f"design: {type(error).__name__}: {error}")
    except Exception as error:  # noqa: BLE001
        result["errors"].append(f"hypotheses: {type(error).__name__}: {error}")
    result["usage"] = _usage_summary()
    result["duration_seconds"] = round(time.time() - started, 3)
    result["finished_at"] = now_iso()
    return result


def run_ideation(task: dict, condition: str, repeat: int) -> dict:
    """按用例调用卡片、初审或用户锁定的正式设计入口。"""
    brief = _brief(task)
    planner = ResearchPlanner(chat_json=chat)
    mode = task["research_mode"]
    synthesis = task.get("synthesis", SYNTHESIS)
    evidence = task.get("evidence", EVIDENCE)
    result = {"task_id": task["id"], "kind": task["kind"], "condition": condition,
              "repeat": repeat, "errors": []}
    try:
        if mode == DIRECT_EXPERIMENT:
            spec = planner.resolve_direct_experiment(brief, CATALOG)
            result["direct_spec"] = spec
            result["hypotheses"] = planner.generate_hypotheses(
                brief, synthesis, evidence, CATALOG, direct_experiment=True,
                direct_spec=spec, research_mode=mode,
            )
        else:
            frame = planner.frame_innovation_question(brief, synthesis, evidence) if mode == INNOVATION else None
            result["innovation_frame"] = frame
            catalog = () if mode == INNOVATION else CATALOG
            ideas = planner.generate_idea_cards(
                brief, synthesis, evidence, catalog, research_mode=mode, innovation_frame=frame,
            )
            result["ideas"] = ideas
            if mode == INNOVATION:
                result["screen"] = planner.screen_innovation_cards(
                    brief, synthesis, evidence, ideas, innovation_frame=frame,
                )
            else:
                result["review"] = planner.review_idea_cards(
                    brief, synthesis, evidence, catalog, ideas, research_mode=mode,
                )
    except Exception as error:  # noqa: BLE001
        result["errors"].append(f"{type(error).__name__}: {error}")
    result["usage"] = _usage_summary()
    return result


def _charter_payload(task: dict) -> dict:
    payload = {
        "question": str(task["question"]), "domain": str(task.get("domain") or "machine-learning"),
        "background": str(task.get("background") or ""), "constraints": {},
        "budget": dict(BUDGET),
    }
    payload["integrity"] = ["保留失败记录", "隔离参考标签与训练输入", "独立计算评价指标"]
    return payload


def _write_approved_charter(root: Path, task: dict) -> None:
    """为评审工作区写入已批准 Charter，避免额外消耗一次 Charter 审核调用。"""
    charter = {key: value for key, value in _charter_payload(task).items()}
    record = {
        "kind": "charter", "version": 1, "draft": charter, "draft_sha256": digest(charter),
        "verdict": "APPROVED", "reason": "Skill 质量评估使用固定任务边界", "issues": [],
        "evidence_refs": [], "prompt_version": REVIEW_PROMPT_VERSION, "reviewer_model": "skill-quality-eval",
        "ruleset": "fixture", "created_at": now_iso(), "path": "research/protocols/charter-v001.json",
    }
    write_json_atomic(root / "research" / "protocols" / "charter-v001.json", record)


def _review_hypothesis(task: dict, draft: dict) -> dict:
    return task.get("hypothesis") or {
        "hypothesis_id": draft.get("hypothesis_id", "H1"),
        "claim": str(task["question"]),
        "predictions": [str(task["question"])],
        "falsification_criteria": ["实验未满足预登记判定规则。"],
        "metric_candidates": [draft.get("primary_metric"), *(draft.get("secondary_metrics") or [])],
        "candidate_experiment_id": draft.get("executor_id"),
    }


def _evaluation_fixture(hypothesis: dict, draft: dict) -> dict:
    """为 Reviewer 评估提供真实形状的已批准评价器上下文。"""
    metrics = [draft["primary_metric"], *(draft.get("secondary_metrics") or [])]
    definitions = (draft.get("generated_plan") or {}).get("metrics") or {
        name: {"recipe": name, "direction": (draft.get("metric_directions") or {}).get(name, "maximize")}
        for name in metrics
    }
    evaluator = {
        "ref": draft["evaluator_ref"], "status": "APPROVED", "supported_metrics": metrics,
        "metric_definitions": definitions,
        "input_contract": ("generated_prediction_v1"
                           if draft.get("executor_id") == GENERATED
                           else f"{draft.get('task_type', 'classification')}_input_v1"),
        "implementation_sha256": "a" * 64,
        "validation": "recipe_and_examples_validated",
    }
    context = {"runtime_evaluator" if draft.get("executor_id") == GENERATED
               else "registered_evaluator": evaluator}
    return {
        "kind": "evaluation", "version": 1,
        "draft": {
            "primary_claim": hypothesis.get("claim"),
            "predictions": hypothesis.get("predictions", []),
            "falsification_criteria": hypothesis.get("falsification_criteria", []),
            "metrics": definitions,
            "split_contract": "同一 seed 的 baseline、candidate 共享训练折与评估折，分类分层。",
        },
        "context": context, "verdict": "APPROVED", "evidence_refs": [],
    }


def run_review(task: dict, condition: str, repeat: int, output: Path) -> dict:
    """使用真实 ExperimentSpec 与 ProtocolManagement.experiment 运行独立审稿。"""
    started = time.time()
    result = {
        "task_id": task["id"], "kind": "review", "condition": condition, "repeat": repeat,
        "review": None, "errors": [],
        "usage": None, "started_at": now_iso(), "duration_seconds": None,
    }
    domain = str(task.get("domain") or "machine-learning")
    draft = deepcopy(task["draft"])
    phase = draft["experiment_kind"]
    root = output / "workspaces" / f"{task['id']}-{condition}-r{repeat}-{phase}"
    root.mkdir(parents=True, exist_ok=True)
    task_payload = {"question": str(task["question"]), "domain": domain,
                    "background": str(task.get("background") or ""), "constraints": {},
                    "budget": dict(BUDGET)}
    _write_approved_charter(root, task)
    protocol = ProtocolManagement(root, {"output_layout": "by_hypothesis"},
                                  task_payload, chat, "skill-quality-eval")
    try:
        hypothesis = _review_hypothesis(task, draft)
        review = protocol.experiment(
            draft, hypothesis, _evaluation_fixture(hypothesis, draft), [], [], None, [])
        result["review"] = review
    except Exception as error:  # noqa: BLE001
        result["errors"].append(f"review: {type(error).__name__}: {error}")
    result["usage"] = _usage_summary()
    result["duration_seconds"] = round(time.time() - started, 3)
    result["finished_at"] = now_iso()
    return result


def review_fixture(task: dict, by_id: dict) -> dict:
    """复用已知可执行的协议，只改案例明确指定的测量和阶段。"""
    base = by_id[task["review_fixture"]]
    return {**task, "draft": {**base["draft"], **task.get("draft", {})},
            "hypothesis": {**base["hypothesis"], **task.get("hypothesis", {})}}


def evaluate(task: dict, condition: str, repeat: int, root: Path) -> dict:
    """使用现有 Planner/Reviewer 调用并捕获发送给模型的实际 messages。"""
    _PROMPTS.clear()
    _USAGE.clear()
    set_skill_condition(condition == "skill")
    if task["kind"] == "review":
        if task.get("compare_stages"):
            pilot = deepcopy(task)
            pilot["draft"].update(task["pilot_draft"])
            results = [run_review(case, condition, repeat, root) for case in (pilot, task)]
            result = {**results[1], "review": {phase: row["review"] for phase, row in
                                              zip(("PILOT", "CONFIRMATION"), results)},
                      "errors": [error for row in results for error in row["errors"]]}
        else:
            result = run_review(task, condition, repeat, root)
    elif task["kind"] == "ideation":
        result = run_ideation(task, condition, repeat)
    else:
        result = run_planner(task, condition, repeat)
    result["prompts"] = list(_PROMPTS)
    result["loaded_skills"] = sorted({name for messages in _PROMPTS for message in messages
                                      if message["role"] == "system" for name in
                                      re.findall(r"^## Loaded skill: (.+)$", message["content"], re.MULTILINE)})
    result["usage"] = _usage_summary()
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--tasks", type=Path, default=Path(__file__).with_name("tasks.yaml"))
    parser.add_argument("--ids", default="")
    parser.add_argument("--conditions", default="skill,no-skill")
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--output", type=Path, default=ROOT / "runs" / "skill-quality-eval")
    args = parser.parse_args()
    tasks = yaml.safe_load(args.tasks.read_text(encoding="utf-8"))["tasks"]
    by_id = {task["id"]: task for task in tasks}
    tasks = [review_fixture(task, by_id) if task.get("review_fixture") else task for task in tasks]
    wanted = {item.strip() for item in args.ids.split(",") if item.strip()}
    if wanted:
        tasks = [task for task in tasks if task["id"] in wanted]
    conditions = [item.strip() for item in args.conditions.split(",") if item.strip()]
    base_output = args.output.resolve()
    base_output.mkdir(parents=True, exist_ok=True)
    run_id = time.strftime("%Y%m%d-%H%M%S")
    run_dir = base_output / f"run-{run_id}"
    if run_dir.exists():
        run_dir = base_output / f"run-{run_id}-{int(time.time())}"
    run_dir.mkdir(parents=True, exist_ok=True)
    blind_dir = run_dir / "blind"
    blind_dir.mkdir()
    rng = random.Random(args.seed)
    summary = {
        "run_id": run_dir.name, "started_at": now_iso(), "tasks": [],
        "repeats": args.repeats, "seed": args.seed, "model": _model_metadata(),
        "notes": "Skill / No-Skill 条件顺序随机化；以人工 rubric 评价，不自动生成质量分数。",
    }
    for task in tasks:
        for repeat in range(1, max(1, args.repeats) + 1):
            order = list(conditions)
            rng.shuffle(order)
            for condition in order:
                print(f"[{task['id']}][r{repeat}][{condition}] 运行中…", flush=True)
                result = evaluate(task, condition, repeat, run_dir)
                result.update(focus=task.get("focus", ""), rubric=task.get("rubric", []),
                              design_kind=task.get("design_kind"),
                              condition_order=order, task=task)
                path = run_dir / f"{task['id']}-{condition}-r{repeat}.json"
                path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
                blind_path = blind_dir / f"{task['id']}-{rng.getrandbits(48):012x}.json"
                excluded = {"condition", "condition_order", "prompts", "loaded_skills", "usage", "task",
                            "started_at", "finished_at", "duration_seconds"}
                write_json_atomic(blind_path, {key: value for key, value in result.items() if key not in excluded})
                summary["tasks"].append({
                    "task_id": task["id"], "condition": condition, "repeat": repeat,
                    "loaded_skills": result.get("loaded_skills", []),
                    "errors": result.get("errors", []), "usage": result.get("usage"),
                    "path": str(path),
                    "blind_path": str(blind_path),
                })
                print(f"  -> {path} ({'ERROR' if result.get('errors') else 'ok'})", flush=True)
    summary["finished_at"] = now_iso()
    (run_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2),
                                         encoding="utf-8")
    # 恢复原上下文，避免交互使用残留（进程结束也会失效）。
    set_skill_condition(True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
