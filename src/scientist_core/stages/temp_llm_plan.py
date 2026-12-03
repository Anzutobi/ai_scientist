# -*- coding: utf-8 -*-
"""临时 PLAN 适配器：规则充分性 + LLM 生成可校验 protocol。

不替换正式 PlanStage：先让它做充分性/补充/深读判断；只有 decision_ready
且没有待处理请求时，才让 LLM 写 protocol.json。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from ..capabilities import llm
from ..capabilities.skills import skill_context
from ..contracts.loader import (
    load_schema,
    now_iso,
    read_json,
    sha1_file,
    validate_artifact,
    write_json_atomic,
)
from .base import Check, GateResult, StageContext
from .plan import PlanStage

SYSTEM_PROMPT = """You are the PLAN stage of an AI scientist pipeline.
Return JSON only:
{"protocol": <object matching the given JSON schema>, "plan_md": "short markdown plan"}

Rules:
- Use only the provided task, evidence, and deep-read notes.
- Every hypothesis needs a falsifiable condition.
- Baseline and key decisions must cite evidence_id values that exist in the input.
- Do not invent datasets, metrics, results, or citations.
- Keep the protocol within the stated budget.
- Output JSON only; no markdown fences, no explanations.
"""


class LLMPlanStage:
    name = "PLAN"
    reads: Tuple[str, ...] = ("task.yaml", "literature/")
    writes: Tuple[str, ...] = ("plan/",)

    def __init__(
        self,
        base: Optional[PlanStage] = None,
        chat: Optional[Callable[[List[Dict[str, str]]], Dict[str, Any]]] = None,
        skill_context_text: Optional[str] = None,
    ) -> None:
        self.base = base or PlanStage()
        self.chat = chat
        self.skill_context_text = skill_context_text

    def run(self, ctx: StageContext) -> GateResult:
        base = self.base.run(ctx)
        checks = {check.id: check for check in base.checks}

        # 有补充/深读请求、或还没到 decision_ready，就交给正式 PLAN 流程
        if ctx.path("plan", "reading_request.json").exists():
            return base
        if not checks.get("PLAN-SUFFICIENCY", Check("", False)).ok:
            return base
        if not checks.get("PLAN-DECISION-READY", Check("", False)).ok:
            return base

        if self.chat is None and not llm.is_configured():
            return _with_extra(
                base,
                Check("PLAN-LLM", False, "warn", "LLM not configured; placeholder kept"),
            )

        try:
            chat_fn = self.chat or (
                lambda messages: llm.chat_json(
                    messages,
                    enable_thinking=False,
                    max_tokens=_plan_max_tokens(),
                )
            )
            payload = chat_fn(self._messages(ctx))
            protocol = payload.get("protocol") if isinstance(payload, dict) else None
            if not isinstance(protocol, dict):
                raise ValueError("missing 'protocol' object")
            validate_artifact("plan", protocol, source="LLM protocol")
            _validate_evidence_refs(protocol, self._evidence_ids(ctx))

            plan_dir = ctx.path("plan")
            protocol_path = plan_dir / "protocol.json"
            write_json_atomic(protocol_path, protocol)
            digest = sha1_file(protocol_path)
            (plan_dir / "plan.sha1").write_text(digest + "\n", encoding="utf-8")

            plan_md = payload.get("plan_md")
            if not isinstance(plan_md, str) or not plan_md.strip():
                plan_md = _render_plan(protocol)
            (plan_dir / "plan.md").write_text(plan_md.strip() + "\n", encoding="utf-8")

            decision_path = plan_dir / "decision.json"
            decision = read_json(decision_path) if decision_path.exists() else {}
            decision.update(
                {
                    "mode": "llm_protocol",
                    "protocol_sha1": digest,
                    "updated_at": now_iso(),
                }
            )
            write_json_atomic(decision_path, decision)
            write_json_atomic(
                plan_dir / "action.json",
                {"action": "protocol_written", "protocol_sha1": digest},
            )

            new_checks = [c for c in base.checks if c.id != "PLAN-FORMATION"]
            new_checks.extend(
                [
                    Check("PLAN-FORMATION", True, detail="LLM protocol"),
                    Check("PLAN-PROTOCOL", True, detail=f"sha1={digest[:12]}"),
                ]
            )
            artifacts = list(base.artifacts) + ["plan/protocol.json", "plan/plan.sha1"]
            return GateResult(checks=new_checks, artifacts=artifacts)
        except Exception as exc:
            return _with_extra(
                base,
                Check("PLAN-LLM", False, "warn", f"LLM plan failed: {exc}"),
            )

    @staticmethod
    def _evidence_ids(ctx: StageContext) -> set:
        return {
            str(row.get("evidence_id"))
            for row in _read_jsonl(ctx.path("literature", "evidence.jsonl"))[:60]
            if row.get("evidence_id")
        }

    def _messages(self, ctx: StageContext) -> List[Dict[str, str]]:
        skill = self.skill_context_text
        if skill is None:
            skill = skill_context("PLAN", 2500)
        evidence = _read_jsonl(ctx.path("literature", "evidence.jsonl"))[:60]
        deep_reads = _read_deep_reads(ctx.path("literature", "deep_read_index.json"))[:5]
        payload = {
            "task": ctx.task,
            "evidence": [
                {
                    "evidence_id": row.get("evidence_id"),
                    "title": row.get("title"),
                    "claim": row.get("claim"),
                    "quality": row.get("quality"),
                    "stance": row.get("stance"),
                }
                for row in evidence
            ],
            "deep_reads": deep_reads,
            "plan_schema": load_schema("plan"),
        }
        return [
            {"role": "system", "content": SYSTEM_PROMPT + (skill or "")},
            {
                "role": "user",
                "content": json.dumps(payload, ensure_ascii=False),
            },
        ]


PLAN_MAX_TOKENS_ENV = "SCIENTIST_LLM_PLAN_MAX_TOKENS"
DEFAULT_PLAN_MAX_TOKENS = 4096


def _plan_max_tokens() -> int:
    raw = os.environ.get(PLAN_MAX_TOKENS_ENV)
    try:
        value = int(raw) if raw else DEFAULT_PLAN_MAX_TOKENS
    except ValueError:
        return DEFAULT_PLAN_MAX_TOKENS
    return max(512, value)


def _validate_evidence_refs(protocol: Dict[str, Any], evidence_ids: set) -> None:
    """协议里引用的 evidence_id 必须真实存在，基线不能凭空写。"""
    baseline_refs = [str(item) for item in (protocol.get("baseline") or {}).get("evidence_refs") or []]
    if not baseline_refs:
        raise ValueError("baseline.evidence_refs is empty")
    refs = list(baseline_refs)
    for hypothesis in protocol.get("hypotheses") or []:
        refs.extend(str(item) for item in hypothesis.get("evidence_refs") or [])
    unknown = sorted({ref for ref in refs if ref not in evidence_ids})
    if unknown:
        raise ValueError("unknown evidence_refs: " + ", ".join(unknown))


def _read_jsonl(path: Path) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows


def _read_deep_reads(path: Path) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    data = read_json(path)
    items = data.get("items") if isinstance(data, dict) else None
    return [item for item in items or [] if isinstance(item, dict)]


def _with_extra(base: GateResult, check: Check) -> GateResult:
    return GateResult(
        checks=list(base.checks) + [check],
        artifacts=list(base.artifacts),
        issue_ids=list(base.issue_ids),
    )


def _render_plan(protocol: Dict[str, Any]) -> str:
    lines = ["# Plan (LLM protocol)", "", f"Question: {protocol.get('question', '')}", ""]
    baseline = protocol.get("baseline") or {}
    lines.extend([f"Baseline: {baseline.get('name', '')} — {baseline.get('why', '')}", ""])
    lines.append("## Hypotheses")
    for hypothesis in protocol.get("hypotheses") or []:
        lines.append(
            f"- {hypothesis.get('id')}: {hypothesis.get('statement')} "
            f"(falsify: {hypothesis.get('falsification')})"
        )
    lines.extend(["", "## Execution"])
    execution = protocol.get("execution") or {}
    lines.append(f"- cells: {execution.get('cells')}")
    lines.append(f"- seeds: {execution.get('seeds')}")
    statistics = protocol.get("statistics") or {}
    lines.append(f"- test: {statistics.get('test')}, alpha={statistics.get('alpha')}")
    return "\n".join(lines)
