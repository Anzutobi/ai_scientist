"""比较 Skill 开关下 Planner 与 Protocol Reviewer 的真实输出。

用法（仓库根目录）：
    python evals/skill-quality/evaluate.py --ids E1,E6,E7 --conditions skill,no-skill \
        --output runs/skill-quality-eval

脚本调用真实 Planner.generate_hypotheses 与 ProtocolManagement._review，并分别
在加载 Skill / 清空 Skill 上下文两种条件下运行，保存原始输出用于比较。
不做不稳定的自动质量打分；使用 tasks.yaml 中的 rubric 人工核对。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from scientist_core.capabilities import llm  # noqa: E402
from scientist_core.capabilities.skills import resolve_skills  # noqa: E402
from scientist_core.contracts.loader import now_iso  # noqa: E402
from scientist_core.research import planner as planner_module  # noqa: E402
from scientist_core.research import protocol_management as protocol_module  # noqa: E402
from scientist_core.research.models import ResearchBrief  # noqa: E402
from scientist_core.research.planner import ResearchPlanner  # noqa: E402
from scientist_core.research.protocol_management import ProtocolManagement  # noqa: E402

_ORIGINAL_PLANNER_CONTEXT = planner_module.skill_context_for
_ORIGINAL_PROTOCOL_CONTEXT = protocol_module.skill_context_for


def chat(messages):
    """调用项目配置的模型；保持与正式流程相同的 JSON 接口。"""
    return llm.chat_json(messages, enable_thinking=False)


def set_skill_condition(enabled: bool) -> None:
    """通过返回空上下文关闭 Skill，避免改动正式调用路径。"""
    if enabled:
        planner_module.skill_context_for = _ORIGINAL_PLANNER_CONTEXT
        protocol_module.skill_context_for = _ORIGINAL_PROTOCOL_CONTEXT
    else:
        planner_module.skill_context_for = lambda *args, **kwargs: ""
        protocol_module.skill_context_for = lambda *args, **kwargs: ""


def loaded_skill_names(stage: str, brief: ResearchBrief, purpose: str) -> list[str]:
    return [skill.name for skill in resolve_skills(stage, brief, purpose)]


def run_planner(task: dict, condition: str) -> dict:
    """在指定条件下运行真实的假设生成调用。"""
    question = str(task["question"])
    domain = str(task.get("domain") or "machine-learning")
    budget = {"max_wall_minutes": 30, "max_cost_usd": 1.0, "max_experiment_cells": 12}
    brief = ResearchBrief(question, domain, budget, {"no_paid_apis": False})
    synthesis = {
        "summary": "现有研究提示需要受控比较、明确数据边界和与主张对应的测量。",
        "research_gaps": ["针对当前问题的机制性证据有限，需要可证伪实验。"],
        "unknowns": [], "evidence_refs": ["EV_001", "EV_002"],
    }
    evidence = [
        {"evidence_id": "EV_001", "paper_id": "PAPER_A", "claim": "类别不平衡会损害少数类识别，重采样与代价敏感方法各有适用条件。"},
        {"evidence_id": "EV_002", "paper_id": "PAPER_B", "claim": "训练与评价数据隔离是可靠性能估计的前提。"},
    ]
    planner = ResearchPlanner(chat_json=chat)
    set_skill_condition(condition == "skill")
    try:
        hypotheses = planner.generate_hypotheses(brief, synthesis, evidence, [])
        return {"loaded_skills": loaded_skill_names("PLAN", brief, "hypothesis") if condition == "skill" else [],
                "hypotheses": hypotheses}
    except Exception as error:  # noqa: BLE001
        return {"loaded_skills": loaded_skill_names("PLAN", brief, "hypothesis") if condition == "skill" else [],
                "error": f"{type(error).__name__}: {error}"}


def run_review(task: dict, condition: str, output: Path) -> dict:
    """在指定条件下运行真实的独立协议审稿调用。"""
    question = str(task["question"])
    domain = str(task.get("domain") or "machine-learning")
    draft = task.get("draft") or {}
    charter = {"question": question, "domain": domain, "background": "",
               "constraints": {}, "budget": {"max_wall_minutes": 30, "max_cost_usd": 1.0}}
    root = output / "_review_root"
    root.mkdir(parents=True, exist_ok=True)
    task_payload = {"question": question, "domain": domain, "background": "",
                    "constraints": {}, "budget": {"max_wall_minutes": 30, "max_cost_usd": 1.0}}
    protocol = ProtocolManagement(root, {"output_layout": "by_hypothesis"},
                                  task_payload, chat, "skill-quality-eval")
    set_skill_condition(condition == "skill")
    brief = {"domain": domain, "research_question": question, "background": ""}
    try:
        review = protocol._review("experiment", draft, charter, [], [], {})
        return {"loaded_skills": loaded_skill_names("EXP", brief, "protocol_review") if condition == "skill" else [],
                "review": review}
    except Exception as error:  # noqa: BLE001
        return {"loaded_skills": loaded_skill_names("EXP", brief, "protocol_review") if condition == "skill" else [],
                "error": f"{type(error).__name__}: {error}"}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--tasks", type=Path, default=Path(__file__).with_name("tasks.yaml"))
    parser.add_argument("--ids", default="")
    parser.add_argument("--conditions", default="skill,no-skill")
    parser.add_argument("--output", type=Path, default=ROOT / "runs" / "skill-quality-eval")
    args = parser.parse_args()
    tasks = yaml.safe_load(args.tasks.read_text(encoding="utf-8"))["tasks"]
    wanted = {item.strip() for item in args.ids.split(",") if item.strip()}
    if wanted:
        tasks = [task for task in tasks if task["id"] in wanted]
    conditions = [item.strip() for item in args.conditions.split(",") if item.strip()]
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    summary = {"started_at": now_iso(), "tasks": []}
    for task in tasks:
        for condition in conditions:
            print(f"[{task['id']}][{condition}] 运行中…", flush=True)
            result = (run_review(task, condition, output) if task["kind"] == "review"
                      else run_planner(task, condition))
            result.update(task_id=task["id"], kind=task["kind"], condition=condition,
                          focus=task.get("focus", ""), rubric=task.get("rubric", []),
                          at=now_iso())
            path = output / f"{task['id']}-{condition}.json"
            path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
            summary["tasks"].append({"task_id": task["id"], "condition": condition,
                                     "loaded_skills": result.get("loaded_skills", []),
                                     "error": result.get("error"), "path": str(path)})
            print(f"  -> {path} ({'ERROR' if result.get('error') else 'ok'})", flush=True)
    summary["finished_at"] = now_iso()
    (output / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2),
                                         encoding="utf-8")
    # 恢复原上下文，避免交互使用残留（进程结束也会失效）。
    set_skill_condition(True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
