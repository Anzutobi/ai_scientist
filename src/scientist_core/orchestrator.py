# -*- coding: utf-8 -*-
"""编排层：状态机、门禁落盘、history 与 resume。

编排层不理解科研内容，只负责：
    task.yaml -> runs/<run_id>/ -> 逐阶段调用 Stage -> gates/*.json -> state.json
"""

from __future__ import annotations

import math
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional

from .contracts.ids import next_run_id
from .contracts.loader import (
    load_task,
    now_iso,
    read_json,
    read_yaml,
    sha256_file,
    validate_artifact,
    validate_jsonl,
    write_json_atomic,
)
from .research.intent import KNOWLEDGE, MODE_PATH, load_research_mode
from .research.innovation import WORKFLOW_PATH
from .research.budget import BUDGET_AMENDMENTS, active_wall_seconds, effective_task
from .research.knowledge import REPORT_PATH, validate_knowledge_report
from .stages.base import Check, GateResult, Stage, StageContext, derive_verdict
from .stages.registry import build_registry

STAGES = ("LIT", "PLAN", "EXP", "DIAG", "WRITE", "EVOLVE", "MEM")
STATUSES = ("RUNNING", "WAITING_HUMAN", "BLOCKED", "DONE", "ABORTED")
GATE_FILES = {
    "LIT": "01_lit.json",
    "PLAN": "02_plan.json",
    "EXP": "03_exp.json",
    "DIAG": "04_diag.json",
    "WRITE": "05_write.json",
    "EVOLVE": "06_evolve.json",
    "MEM": "07_memory.json",
}
NEXT_STAGE = {name: STAGES[i + 1] for i, name in enumerate(STAGES[:-1])}
NEXT_STAGE["MEM"] = None
MAX_ATTEMPTS = 2


class OrchestratorError(RuntimeError):
    """状态机无法继续，例如状态与命令不匹配。"""


def create_run(task_path: Path, runs_root: Path = Path("runs"), *, dataset_snapshot: Path | None = None) -> Path:
    """校验 task、创建 run 目录、复制快照并写入初始 state。"""
    task_path = Path(task_path)
    task = load_task(task_path)  # 先校验，再产生任何目录
    runs_root = Path(runs_root)
    runs_root.mkdir(parents=True, exist_ok=True)

    run_id = next_run_id(runs_root)
    run_dir = runs_root / run_id
    run_dir.mkdir()
    (run_dir / "gates").mkdir()

    snapshot = run_dir / "task.yaml"
    shutil.copyfile(task_path, snapshot)
    if dataset_snapshot is not None:
        inputs = run_dir / "inputs"
        inputs.mkdir()
        shutil.copyfile(dataset_snapshot, inputs / "dataset")

    state = {
        "run_id": run_id,
        "task_sha1": sha256_file(snapshot),
        "stage": "LIT",
        "status": "RUNNING",
        "attempts": {},
        "budget_used": {"llm_calls": 0, "tool_calls": 0, "cost_usd": 0, "wall_minutes": 0},
        "supplement_round": 0,
        "deep_read_round": 0,
        "created_at": now_iso(),
        "updated_at": now_iso(),
        "history": [{"at": now_iso(), "stage": "CREATED", "event": "START"}],
    }
    write_json_atomic(run_dir / "state.json", state)
    return run_dir


def load_state(run_dir: Path) -> Dict[str, Any]:
    state = read_json(Path(run_dir) / "state.json")
    for key in ("run_id", "task_sha1", "stage", "status", "attempts", "budget_used", "history"):
        if key not in state:
            raise OrchestratorError(f"state.json missing field: {key}")
    if state["stage"] != "DONE" and state["stage"] not in STAGES:
        raise OrchestratorError(f"unknown stage: {state['stage']}")
    if state["status"] not in STATUSES:
        raise OrchestratorError(f"unknown status: {state['status']}")
    return state


def save_state(run_dir: Path, state: Dict[str, Any]) -> None:
    state["updated_at"] = now_iso()
    write_json_atomic(Path(run_dir) / "state.json", state)


def name_research_run(run_dir: Path, state: dict, title: str) -> Path:
    """在任何阶段启动前设置任务目录名，保留内部运行编号。"""
    from .research.layout import GROUPED_LAYOUT, title_slug

    title = title_slug(title)
    state.update(study_title=title, output_layout=GROUPED_LAYOUT)
    save_state(run_dir, state)
    named_dir = run_dir.with_name(f"{state['run_id']}_{title}")
    try:
        return run_dir.rename(named_dir)
    except OSError:
        # Windows 目录可能正在被查看，原目录仍可启动和恢复。
        return run_dir


def append_history(
    state: Dict[str, Any],
    stage: str,
    event: str,
    detail: Optional[str] = None,
    issue_ids: Optional[List[str]] = None,
) -> None:
    """history 只追加；FAIL 只记 issue_ids，不复制分类字段。"""
    entry: Dict[str, Any] = {"at": now_iso(), "stage": stage, "event": event}
    if detail:
        entry["detail"] = detail
    if issue_ids:
        entry["issue_ids"] = list(issue_ids)
    state["history"].append(entry)


def build_gate(stage: str, result: GateResult, frozen: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """把 GateResult 转成落盘的 gate。verdict 只在这里计算。"""
    verdict = "WAITING_HUMAN" if result.wait_for_human else derive_verdict(result.checks)
    gate: Dict[str, Any] = {
        "stage": stage,
        "verdict": verdict,
        "checks": [
            {"id": c.id, "ok": c.ok, "severity": c.severity, "detail": c.detail}
            for c in result.checks
        ],
        "artifacts": list(result.artifacts),
        "at": now_iso(),
    }
    if result.skipped_reason and gate["verdict"] == "PASS":
        gate.update(verdict="SKIPPED_NOT_REQUIRED", reason=result.skipped_reason)
    if frozen is not None:
        gate["frozen"] = dict(frozen)
    return gate


def run(
    run_dir: Path,
    registry: Optional[Mapping[str, Stage]] = None,
    max_steps: int = 100,
    on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
    research: bool = False,
) -> Dict[str, Any]:
    """推进状态机，直到 DONE、WAITING_HUMAN 或预算/步数耗尽。

    ``on_event`` 用于观察过程（例如 CLI 的 ``--verbose``）：
    每完成一个阶段会收到 ``{"type": "stage", "stage", "verdict", "attempt", "status"}``；
    预算中止时收到 ``{"type": "abort", "reason"}``。
    """
    run_dir = Path(run_dir)
    state = load_state(run_dir)
    task = effective_task(run_dir, load_task(run_dir / "task.yaml"))
    registry = registry or build_registry(live=research, research=research)

    if state["status"] == "DONE":
        return state
    if state["status"] != "RUNNING":
        raise OrchestratorError(f"cannot run in status {state['status']}; use resume first")
    if research or state.get("workflow") == "research":
        if not research or ("workflow" not in state and state["stage"] != "LIT"):
            raise OrchestratorError("研究模式须从新 run 开始，并在恢复时继续使用 --research")
        if "workflow" not in state:
            state["scientific_protocol_version"] = 1
        state["workflow"] = "research"
        save_state(run_dir, state)

    steps = 0
    while state["status"] == "RUNNING" and state["stage"] in STAGES:
        if steps >= max_steps:
            raise OrchestratorError(f"max_steps exceeded ({max_steps}); check for a loop")
        steps += 1

        if _wall_minutes(state) > float(task["budget"]["max_wall_minutes"]):
            if research:
                state["status"] = "WAITING_HUMAN"
                append_history(state, state["stage"], "WAITING_BUDGET", detail="budget:wall_minutes")
                result = GateResult(checks=[Check("RESEARCH-BUDGET", False, detail=
                                                  "全局墙钟预算耗尽。追加预算后使用 --resume 与 --add-minutes 恢复。")],
                                    wait_for_human=True)
                write_json_atomic(run_dir / "gates" / GATE_FILES[state["stage"]], build_gate(state["stage"], result))
            else:
                state["status"] = "ABORTED"
                append_history(state, state["stage"], "ABORT", detail="budget:wall_minutes")
            save_state(run_dir, state)
            if research:
                _emit(on_event, type="stage", stage=state["stage"], verdict="WAITING_HUMAN", attempt=1,
                      max_attempts=1, status=state["status"])
            else:
                _emit(on_event, type="abort", reason="budget:wall_minutes")
            break

        stage = state["stage"]
        if stage not in registry:
            raise OrchestratorError(f"no stage implementation for {stage}")

        ctx = StageContext(run_dir=run_dir, task=task, state=dict(state), on_event=on_event)
        decision = load_research_mode(run_dir) if research and stage in {"EXP", "DIAG", "WRITE"} else None
        knowledge = decision is not None and decision["mode"] == KNOWLEDGE
        if knowledge and stage in {"EXP", "DIAG"}:
            result = GateResult(skipped_reason="本次任务使用知识综合，无需实验或实验诊断")
        else:
            if research:
                _emit(on_event, type="stage_started", stage=stage)
            result = registry[stage].run(ctx)

        gate = build_gate(stage, result, _exp_frozen(run_dir) if stage == "EXP" and not research else None)
        write_json_atomic(run_dir / "gates" / GATE_FILES[stage], gate)

        if gate["verdict"] == "WAITING_HUMAN":
            state["status"] = "WAITING_HUMAN"
            detail = next((check.detail for check in result.checks
                           if not check.ok and check.detail), None)
            append_history(state, stage, "WAITING_HUMAN", detail=detail, issue_ids=result.issue_ids)
            save_state(run_dir, state)
            _emit(on_event, type="stage", stage=stage, verdict=gate["verdict"], status=state["status"])
            break

        if stage == "PLAN" and _try_supplement(run_dir, state, task, on_event):
            save_state(run_dir, state)
            continue

        if gate["verdict"] == "FAIL":
            attempts = state["attempts"].get(stage, 0) + 1
            state["attempts"][stage] = attempts
            append_history(state, stage, "FAIL", issue_ids=result.issue_ids)
            max_attempts = task["budget"].get("max_retries_per_stage", MAX_ATTEMPTS - 1) + 1 if research else MAX_ATTEMPTS
            if result.wait_for_human or attempts >= max_attempts:
                state["status"] = "WAITING_HUMAN"
            save_state(run_dir, state)
            _emit(
                on_event,
                type="stage",
                stage=stage,
                verdict=gate["verdict"],
                attempt=attempts,
                max_attempts=max_attempts,
                status=state["status"],
            )
        else:
            append_history(state, stage, gate["verdict"])
            research_finished = research and stage == "WRITE"
            nxt = None if research_finished else NEXT_STAGE[stage]
            if nxt is None:
                state["stage"] = "DONE"
                state["status"] = "DONE"
                append_history(state, "DONE", "DONE")
            else:
                state["stage"] = nxt
            save_state(run_dir, state)
            _emit(
                on_event,
                type="stage",
                stage=stage,
                verdict=gate["verdict"],
                status=state["status"],
            )

    if research:
        from .research.report import write_report

        write_report(run_dir, state)
    return state


def _emit(on_event: Optional[Callable[[Dict[str, Any]], None]], **event: Any) -> None:
    if on_event is not None:
        on_event(event)


def _try_supplement(
    run_dir: Path,
    state: Dict[str, Any],
    task: Mapping[str, Any],
    on_event: Optional[Callable[[Dict[str, Any]], None]],
) -> bool:
    """PLAN 提交了定向阅读请求时，回到 LIT 跑一轮补充检索。"""
    request = run_dir / "plan" / "reading_request.json"
    if not request.exists():
        return False

    budget = task.get("budget", {}) or {}
    data = read_json(request)
    mode = str(data.get("mode") or "search")
    if mode == "deep_read":
        max_rounds = int(budget.get("max_deep_read_rounds", 1))
        used = int(state.get("deep_read_round", 0))
        counter, event, emit_type = "deep_read_round", "DEEP_READ", "deep_read"
    else:
        max_rounds = int(budget.get("max_reading_rounds", 1))
        used = int(state.get("supplement_round", 0))
        counter, event, emit_type = "supplement_round", "SUPPLEMENT", "supplement"

    if used >= max_rounds:
        return False
    if _wall_minutes(state) >= float(budget.get("max_wall_minutes", 240)) * 0.9:
        return False

    state[counter] = used + 1
    state["stage"] = "LIT"
    state["status"] = "RUNNING"
    append_history(state, "PLAN", event, detail=f"round {used + 1}")
    _emit(on_event, type=emit_type, stage="LIT", round=used + 1, mode=mode)
    return True


def resume(run_dir: Path, *, additional_wall_minutes: float = 0,
           additional_cost_usd: float = 0, additional_experiment_cells: int = 0) -> Dict[str, Any]:
    """人工确认后继续：状态回到 RUNNING，当前阶段重新计数。"""
    run_dir = Path(run_dir)
    state = load_state(run_dir)
    if state["status"] != "WAITING_HUMAN":
        raise OrchestratorError(f"not waiting for human (status={state['status']})")
    if (type(additional_wall_minutes) not in (int, float) or not math.isfinite(additional_wall_minutes)
            or additional_wall_minutes < 0 or type(additional_cost_usd) not in (int, float)
            or not math.isfinite(additional_cost_usd) or additional_cost_usd < 0
            or type(additional_experiment_cells) is not int or additional_experiment_cells < 0):
        raise OrchestratorError("墙钟、费用和实验单元预算增量必须是有限的非负数")
    if additional_wall_minutes or additional_cost_usd or additional_experiment_cells:
        amendment_path = Path(run_dir) / BUDGET_AMENDMENTS
        old = read_json(amendment_path) if amendment_path.is_file() else {
            "schema_version": 1, "task_sha256": sha256_file(Path(run_dir) / "task.yaml"),
            "additional_wall_minutes": 0.0, "additional_cost_usd": 0.0,
            "additional_experiment_cells": 0,
            "approved_by": "CLI_USER",
        }
        if old.get("task_sha256") != sha256_file(Path(run_dir) / "task.yaml"):
            raise OrchestratorError("预算补充记录绑定的任务快照已改变")
        # 已写入增量而尚未保存 RUNNING 时重启，同一暂停点的确认只记一次。
        checkpoint = sha256_file(run_dir / "state.json")
        if old.get("checkpoint_sha256") != checkpoint:
            old["additional_wall_minutes"] += float(additional_wall_minutes)
            old["additional_cost_usd"] += float(additional_cost_usd)
            old["additional_experiment_cells"] += additional_experiment_cells
            old["recorded_at"] = now_iso()
            old["checkpoint_sha256"] = checkpoint
            validate_artifact("budget_amendment", old, source=BUDGET_AMENDMENTS)
            write_json_atomic(amendment_path, old)
    stage = state["stage"]
    state["status"] = "RUNNING"
    state["attempts"][stage] = 0
    append_history(state, stage, "HUMAN", detail="approved")
    save_state(run_dir, state)
    return state


def inspect(run_dir: Path) -> Dict[str, Any]:
    """返回一份只读摘要，供 CLI 打印。"""
    run_dir = Path(run_dir)
    state = load_state(run_dir)
    gates: List[Dict[str, Any]] = []
    gate_dir = run_dir / "gates"
    if gate_dir.is_dir():
        for path in sorted(gate_dir.glob("*.json")):
            gate = read_json(path)
            gates.append({"file": path.name, "stage": gate.get("stage"), "verdict": gate.get("verdict")})
    return {"state": state, "gates": gates, "history_tail": state["history"][-5:]}


# 产物路径 -> schema 名称；缺失的文件跳过（阶段还没跑到）。
ARTIFACT_SPECS = (
    ("task", "task.yaml", "yaml"),
    ("evidence", "literature/evidence.jsonl", "jsonl"),
    ("paper_evidence", "literature/paper_evidence.jsonl", "jsonl"),
    ("research_plan", "plan/research_plan.v1.json", "json"),
    ("research_mode", MODE_PATH, "json"),
    ("user_experiment_spec", "plan/user_experiment_spec.json", "json"),
    ("innovation_frame", "plan/innovation_frame.json", "json"),
    ("innovation_discovery", WORKFLOW_PATH, "json"),
    ("knowledge_report", REPORT_PATH, "json"),
    ("hypothesis", "plan/hypothesis_pool.jsonl", "jsonl"),
    ("research_tree", "research/tree.json", "json"),
    ("plan", "plan/protocol.json", "json"),
    ("run", "experiment/manifest.json", "json"),
    ("issue", "analysis/issues.jsonl", "jsonl"),
    ("proposal", "evolution/proposals.jsonl", "jsonl"),
)


def validate_artifacts(run_dir: Path) -> Dict[str, int]:
    """校验 run 目录下已存在的产物，返回 {artifact: 条数}。"""
    run_dir = Path(run_dir)
    if not run_dir.is_dir():
        raise OrchestratorError(f"run directory not found: {run_dir}")

    counts: Dict[str, int] = {}
    for name, relpath, kind in ARTIFACT_SPECS:
        path = run_dir / relpath
        if not path.exists():
            continue
        if kind == "yaml":
            validate_artifact(name, read_yaml(path), source=relpath)
            counts[name] = 1
        elif kind == "json":
            if name == "knowledge_report":
                validate_knowledge_report(read_json(path))
            else:
                validate_artifact(name, read_json(path), source=relpath)
            counts[name] = 1
        else:
            counts[name] = validate_jsonl(path, name)
    for path in run_dir.glob("H*/protocols/scientific-v*.json"):
        from .research.scientific_protocol import verify_scientific_record

        verify_scientific_record(read_json(path), load_state(run_dir)["run_id"], path.parent.parent.name)
        counts["scientific_protocol"] = counts.get("scientific_protocol", 0) + 1
    for analysis_path in _run_artifacts(run_dir, "analysis/analysis.json"):
        validate_artifact("analysis_report", read_json(analysis_path), source=analysis_path.relative_to(run_dir).as_posix())
        counts["analysis_report"] = counts.get("analysis_report", 0) + 1
    for dossier_path in _run_artifacts(run_dir, "analysis/dossier.json"):
        validate_artifact("experiment_dossier", read_json(dossier_path),
                          source=dossier_path.relative_to(run_dir).as_posix())
        counts["experiment_dossier"] = counts.get("experiment_dossier", 0) + 1
    writer_input = run_dir / "paper" / "writer_input.json"
    if writer_input.is_file():
        validate_artifact("writer_input", read_json(writer_input), source="paper/writer_input.json")
        counts["writer_input"] = 1
    claims = run_dir / "paper" / "claims.jsonl"
    if claims.is_file():
        counts["writer_claim"] = validate_jsonl(claims, "writer_claim")
    amendment = run_dir / BUDGET_AMENDMENTS
    if amendment.is_file():
        validate_artifact("budget_amendment", read_json(amendment), source=BUDGET_AMENDMENTS)
        counts["budget_amendment"] = 1
    return counts


def _run_artifacts(run_dir: Path, suffix: str) -> list[Path]:
    """只查找假设运行布局及旧 experiment/runs 下固定的 Dossier 文件。"""
    patterns = (f"H*/runs/*/{suffix}", f"experiment/runs/*/{suffix}")
    return sorted({path for pattern in patterns for path in run_dir.glob(pattern)
                   if path.is_file() and not path.is_symlink()})


def _wall_minutes(state: Mapping[str, Any]) -> float:
    try:
        return active_wall_seconds(dict(state)) / 60.0
    except (KeyError, ValueError, TypeError):
        return 0.0


def _exp_frozen(run_dir: Path) -> Dict[str, Any]:
    """EXP 执行前后核对协议哈希；协议还没生成时允许为空。"""
    sha_path = run_dir / "plan" / "plan.sha1"
    protocol_path = run_dir / "plan" / "protocol.json"
    if not sha_path.exists():
        return {"protocol_sha1": None, "protocol_match": None}
    declared = sha_path.read_text(encoding="utf-8").strip()
    match = sha256_file(protocol_path) == declared if protocol_path.exists() else None
    return {"protocol_sha1": declared, "protocol_match": match}
