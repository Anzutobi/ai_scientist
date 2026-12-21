"""ResearchPlan 阶段，缺少全文证据时先请求深读。"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import inspect
import json
from pathlib import Path
import os
import re
import time
from typing import List

from ..capabilities.paper_enrichment import enrichment_summary
from ..capabilities.sufficiency import evaluate
from ..contracts.loader import (ContractError, now_iso, read_json, validate_artifact,
                                write_json_atomic, write_jsonl_atomic)
from ..analysis.service import DataAnalysisError
from ..research.budget import BudgetError, BudgetExhausted, CallRetryExhausted, ResearchChat, remaining_seconds
from ..research.catalog import CATALOG
from ..research.claims import CLAIM_MODE_REQUIRED, validate_hypothesis_claim_contract
from ..research.dataset_catalog import DATASETS
from ..research.dataset_clarification import clarification_for_fallback
from ..research.dataset_constraints import parse_dataset_constraints, task_dataset_digest
from ..research.dataset_sources import discover_sources
from ..research.dataset_resolver import dataset_digest, dataset_request, freeze_dataset_source
from ..research.dataset_audit import load_innovation_dataset_audit, prepare_innovation_dataset
from ..research.execution import ExecutionError, SupervisorAdapter
from ..research.innovation import InnovationDiscoveryWorkflow, WORKFLOW_PATH
from ..research.resources import GENERATED
from ..research.intent import (DATA_EXPLORATION, DIRECT_EXPERIMENT, EXPERIMENTAL, EXPLORATORY,
                               INNOVATION, KNOWLEDGE, MODE_PATH, REPRODUCTION, SOLUTION_OPTIMIZATION,
                               select_research_mode)
from ..research.knowledge import REPORT_PATH, save_knowledge_report
from ..research.layout import hypothesis_directory
from ..research.models import ResearchBrief
from ..research.planner import PlannerError, ResearchPlanner
from ..research.protocol_management import ProtocolManagement, digest
from ..research.scientific_protocol import DesignPending, science_reference
from .base import Check, GateResult, StageContext
from .plan import (_build_deep_read_request, _build_request, _read_deep_reads,
                   _read_json_if_exists, _read_jsonl, _remaining_slots)

CARD_SELECTION_MODES = {SOLUTION_OPTIMIZATION, EXPERIMENTAL, REPRODUCTION}


class ResearchPlanStage:
    """保留现有 LIT 深读闭环，新增证据约束下的假设规划。"""
    name = "PLAN"
    reads = ("task.yaml", "literature/")
    writes = ("plan/",)

    def __init__(self, supervisor_root: Path | None = None) -> None:
        """记录用于审核创新数据集的本机 Supervisor 评价器目录。"""
        from ..supervisor.registry import BUNDLED_SUPERVISOR

        self.supervisor_root = Path(supervisor_root or BUNDLED_SUPERVISOR)

    def run(self, ctx: StageContext) -> GateResult:
        """校验深读字段覆盖，随后综合文献并生成结构化候选假设。"""
        plan_dir, literature = ctx.path("plan"), ctx.path("literature")
        plan_dir.mkdir(parents=True, exist_ok=True)
        evidence = _read_jsonl(literature / "evidence.jsonl")
        enrichments = _read_jsonl(literature / "paper_evidence.jsonl")
        brief = ResearchBrief.from_task(ctx.task)
        try:
            for row in enrichments:
                validate_artifact("paper_evidence", row)
            decision = select_research_mode(
                ctx.run_dir, brief,
                lambda item: ResearchPlanner(ResearchChat(ctx.run_dir)).classify_intent(item),
            )
        except (BudgetError, PlannerError, ContractError) as exc:
            return GateResult(checks=[Check("RESEARCH-MODE", False, detail=str(exc))])
        if decision["mode"] == INNOVATION and (plan_dir / "research_plan.v1.json").is_file():
            return _completed_innovation_plan(ctx, plan_dir)
        scientific = bool(ctx.state.get("scientific_protocol_version"))
        if decision["mode"] in {EXPLORATORY, DATA_EXPLORATION}:
            _clear_request(plan_dir)
            return GateResult(
                checks=[Check("NEEDS_USER_INPUT", False,
                              detail="此任务需要数据探索。当前入口支持知识综合和受控实验，请单独提交这两类问题。")],
                artifacts=[MODE_PATH], wait_for_human=True,
            )
        mode = decision["mode"]
        optimization = mode == SOLUTION_OPTIMIZATION
        idea_path = plan_dir / "idea_pool.jsonl"
        hypothesis_path = plan_dir / "hypothesis_pool.jsonl"
        plan_path = plan_dir / "research_plan.v1.json"
        resume_ideas = mode in CARD_SELECTION_MODES | {INNOVATION} and idea_path.is_file()
        # 科学协议版本下，仅存在假设池且尚未冻结研究计划时是等待科学审查的检查点，不是旧版计划。
        legacy_plan = not resume_ideas and (
            plan_path.is_file() or (ctx.run_dir / WORKFLOW_PATH).is_file()
            or (hypothesis_path.is_file() and not scientific))
        select_from_cards = mode in CARD_SELECTION_MODES and not legacy_plan
        idea_artifacts = []
        budget = ctx.task["budget"]
        deep_reads = _read_deep_reads(literature / "deep_read_index.json")
        query = _read_json_if_exists(literature / "query_plan.json")
        evaluation = evaluate(evidence, query)
        supplement_round = ctx.state.get("supplement_round", 0)
        slots = _remaining_slots(ctx, budget, evidence)
        if (not resume_ideas and not evaluation.search_sufficient and slots
                and supplement_round < budget.get("max_reading_rounds", 1)
                and remaining_seconds(dict(ctx.state), ctx.task) > budget["max_wall_minutes"] * 6):
            request = _build_request(ctx, evaluation, query, supplement_round + 1, slots)
            write_json_atomic(plan_dir / "reading_request.json", request)
            return GateResult(checks=[Check("RESEARCH-LIT-SUPPLEMENT", False, "warn")],
                              artifacts=[MODE_PATH, "plan/reading_request.json"])
        if decision["mode"] == KNOWLEDGE:
            _clear_request(plan_dir)
            try:
                report = _knowledge_report(ctx, brief, evidence, enrichments)
            except (BudgetError, PlannerError, ContractError) as exc:
                return GateResult(checks=[Check("RESEARCH-KNOWLEDGE", False, detail=str(exc))],
                                  artifacts=[MODE_PATH])
            return GateResult(
                checks=[Check("KNOWLEDGE_READY", report["summary"] is not None, "warn",
                              "仅基于已有文献，未执行实验")],
                artifacts=[MODE_PATH, REPORT_PATH],
            )
        summary = enrichment_summary(enrichments)
        write_json_atomic(plan_dir / "literature_enrichment.json", summary)
        missing = {"methods", "baselines", "datasets", "metrics"} & set(summary["missing_fields"])
        if decision["mode"] == INNOVATION and not (evidence or enrichments):
            return _innovation_knowledge_fallback(
                ctx, plan_dir, brief, evidence, enrichments,
                "没有可核验的 LIT 文献证据，无法审查创新空间",
            )
        if missing:
            request = _build_deep_read_request(
                ctx, int(ctx.task["budget"].get("max_deep_reads", 2)),
                int(ctx.state.get("deep_read_round", 0)) + 1, deep_reads,
            )
            rounds = int(ctx.task["budget"].get("max_deep_read_rounds", 1))
            current = int(ctx.state.get("deep_read_round", 0))
            if (not resume_ideas and request and current < rounds
                    and remaining_seconds(dict(ctx.state), ctx.task) > budget["max_wall_minutes"] * 6):
                write_json_atomic(plan_dir / "reading_request.json", request)
                return GateResult(checks=[
                    Check("RESEARCH-ENRICHMENT", True, detail="deep-read requested"),
                    Check("RESEARCH-ENRICHMENT-COVERAGE", False, "warn", ", ".join(sorted(missing))),
                ], artifacts=["plan/reading_request.json"])
            if optimization:
                write_json_atomic(plan_dir / "literature_enrichment.json", {
                    **summary, "missing_experiment_fields": sorted(missing),
                })
            elif decision["mode"] == INNOVATION and evidence:
                write_json_atomic(plan_dir / "literature_enrichment.json", {
                    **summary, "status": "INNOVATION_WITH_EVIDENCE_GAPS",
                    "missing_experiment_fields": sorted(missing),
                })
            else:
                raw_task = "\n".join(str(ctx.task.get(key, "")) for key in ("question", "background"))
                explicit_source = ctx.task.get("dataset_input") or re.search(r"(?:https://|local:)[^\s]+", raw_task)
                can_discover = missing == {"datasets"}
                has_basis = explicit_source or can_discover or (scientific and enrichments)
                if not evidence or not has_basis:
                    _clear_request(plan_dir)
                    result = _blocked(plan_dir, summary, missing)
                    result.artifacts.append(MODE_PATH)
                    if evidence or enrichments:
                        try:
                            _knowledge_report(ctx, brief, evidence, enrichments)
                            result.artifacts.append(REPORT_PATH)
                        except (BudgetError, PlannerError, ContractError) as exc:
                            result.checks.append(Check("RESEARCH-KNOWLEDGE", False, "warn", str(exc)))
                    return result
                write_json_atomic(plan_dir / "literature_enrichment.json", {
                    **summary, "status": ("EXPLORATORY_WITH_EXPLICIT_SOURCE" if explicit_source
                                          else "EXPLORATORY_WITH_DATASET_DISCOVERY"),
                    "missing_experiment_fields": sorted(missing),
                })
        _clear_request(plan_dir)
        try:
            chat = ResearchChat(ctx.run_dir)
            protocol = None
            if ctx.state.get("workflow") == "research":
                protocol = ProtocolManagement(ctx.run_dir, dict(ctx.state), dict(ctx.task), chat, chat.config.model)
                protocol.charter()
            planner = ResearchPlanner(chat)
            planner.validation_feedback = _previous_plan_validation_feedback(ctx)
            synthesis = _load_synthesis(planner, brief, evidence, enrichments, plan_dir)
            if missing:
                caveat = "全文暂缺以下字段，实验资源需要在规划中独立确认 · " + ", ".join(sorted(missing))
                if caveat not in synthesis["unknowns"]:
                    synthesis["unknowns"].append(caveat)
                    write_json_atomic(plan_dir / "literature_synthesis.json", synthesis)
            experiment_catalog = CATALOG
            data_rules = []
            if ctx.state.get("workflow") == "research" and not plan_path.is_file():
                snapshot = _dataset_constraints_snapshot(ctx, chat)
                experiment_catalog = _allowed_native_experiments(snapshot)
                data_rules = snapshot["rules"]
            if decision["mode"] == INNOVATION:
                if not (evidence or enrichments):
                    return _innovation_knowledge_fallback(
                        ctx, plan_dir, brief, evidence, enrichments,
                        "没有可核验的 LIT 文献证据，无法审查创新空间",
                    )
                innovation_frame = _load_innovation_frame(
                    planner, brief, synthesis, [*evidence, *enrichments], plan_dir,
                )
                if protocol is None:
                    raise PlannerError("创新研究缺少研究 Charter 和数据审核协议管理器")
                if legacy_plan:
                    hypotheses = _load_innovative_ideas(brief, [*evidence, *enrichments], plan_dir,
                                                         innovation_frame=innovation_frame)
                    cards = None
                else:
                    cards = _load_idea_cards(
                        planner, brief, synthesis, [*evidence, *enrichments], (), data_rules, idea_path,
                        research_mode=INNOVATION, innovation_frame=innovation_frame,
                    )
                    idea_artifacts.append("plan/idea_pool.jsonl")
                    hypotheses = []
                return _innovation_plan(ctx, plan_dir, brief, planner, protocol, self.supervisor_root,
                                        evidence, enrichments, synthesis, hypotheses, innovation_frame,
                                        cards=cards, data_rules=data_rules)
            fresh_scientific = scientific and not legacy_plan
            direct_experiment = (mode == DIRECT_EXPERIMENT or (mode == EXPERIMENTAL and legacy_plan)
                                 or (fresh_scientific and not select_from_cards))
            direct_spec = (_load_direct_experiment_spec(plan_dir, task=ctx.task)
                           if direct_experiment and (plan_dir / "user_experiment_spec.json").is_file()
                           else planner.resolve_direct_experiment(brief, experiment_catalog) if direct_experiment else None)
            literature_rows = [*evidence, *enrichments]
            recommendation_path = plan_dir / "recommendation.json"
            selected_idea = None
            if select_from_cards:
                ideas = _load_idea_cards(planner, brief, synthesis, literature_rows, experiment_catalog,
                                         data_rules, idea_path, research_mode=mode)
                idea_artifacts.append("plan/idea_pool.jsonl")
                recommendation = _load_idea_review(planner, brief, synthesis, literature_rows, experiment_catalog,
                                                   ideas, data_rules, recommendation_path, research_mode=mode)
                idea_artifacts.append("plan/recommendation.json")
                _write_idea_cards_markdown(plan_dir / "hypotheses.md", ideas, recommendation, research_mode=mode)
                idea_artifacts.append("plan/hypotheses.md")
                if (plan_dir / "card_fallback.json").is_file():
                    idea_artifacts.append("plan/card_fallback.json")
                if recommendation["status"] == "NO_FEASIBLE_IDEA":
                    return _no_feasible_idea_gate(recommendation, idea_artifacts)
                selected_id = recommendation["recommended_hypothesis_id"]
                selected_idea = next((idea for idea in ideas if idea["hypothesis_id"] == selected_id), None)
                if selected_idea is None:
                    raise ContractError(f"Idea 初审推荐 {selected_id} 不在候选池中")
            while True:
                attempt_hypothesis = None
                hypotheses = _load_hypotheses(
                    planner, brief, synthesis, literature_rows, plan_dir,
                    direct_experiment=direct_experiment, direct_spec=direct_spec,
                    require_claims=select_from_cards or not plan_path.is_file(),
                    experiment_catalog=experiment_catalog, solution_optimization=optimization,
                    selected_idea=selected_idea, research_mode=mode, data_rules=data_rules,
                )
                if select_from_cards and hypotheses:
                    attempt_hypothesis = hypotheses[0]
                if not (fresh_scientific and not plan_path.exists()):
                    break
                failure = None
                # 科学审查必须在完整 Hypothesis 展开之后进行，Reviewer 才能看到全部主张、指标与资源需求。
                try:
                    try:
                        for hypothesis in hypotheses:
                            if hypothesis.get("scientific_protocol_ref"):
                                continue
                            planner.scientific_review = protocol.scientific(
                                planner, brief, hypothesis, literature_rows, experiment_catalog)
                            hypothesis["scientific_protocol_ref"] = science_reference(planner.scientific_review)
                    finally:
                        planner.scientific_review = None
                except BudgetError:
                    raise
                except Exception as error:
                    if not select_from_cards:
                        raise
                    if isinstance(error, DesignPending) and error.code != "SCIENTIFIC_REVIEW":
                        # 科学设计已获批但执行能力或资源待处理时保留原设计，不淘汰该卡。
                        raise
                    failure = error
                if failure is None:
                    if hypothesis_path.is_file():
                        write_jsonl_atomic(hypothesis_path, hypotheses)
                    break
                before = recommendation
                reason = _idea_failure_summary(failure)
                updated, next_id = _fallback_idea_review(
                    recommendation, ideas, literature_rows, mode, selected_id, reason,
                )
                recommendation = updated
                write_json_atomic(recommendation_path, recommendation)
                _write_idea_cards_markdown(plan_dir / "hypotheses.md", ideas, recommendation,
                                           research_mode=mode)
                fallback_path = _write_card_fallback(
                    plan_dir, ctx.state["run_id"], recommendation_before=before,
                    failed_id=selected_id, failure=failure, hypothesis=attempt_hypothesis,
                    next_id=next_id,
                )
                relative = fallback_path.relative_to(ctx.run_dir).as_posix()
                if relative not in idea_artifacts:
                    idea_artifacts.append(relative)
                if next_id is None:
                    break
                selected_id = next_id
                selected_idea = next((idea for idea in ideas
                                      if idea["hypothesis_id"] == selected_id), None)
                if selected_idea is None:
                    raise ContractError(f"回退候选 {selected_id} 不在 Idea 候选池中")
                if hypothesis_path.exists():
                    hypothesis_path.unlink()
            if select_from_cards and recommendation["status"] == "NO_FEASIBLE_IDEA":
                return _no_feasible_idea_gate(recommendation, idea_artifacts)
            if select_from_cards and recommendation["recommended_hypothesis_id"] != hypotheses[0]["hypothesis_id"]:
                raise ContractError("回退后的推荐与该假设不一致")
            if direct_experiment and not (plan_dir / "user_experiment_spec.json").exists():
                _write_user_experiment_spec(plan_dir, ctx.task, hypotheses[0], direct_spec)
            sources = {}
            if ctx.state.get("workflow") == "research":
                hypotheses, sources = _verify_public_sources(ctx, hypotheses, literature_rows, synthesis)
            plan = {
                "schema_version": 1, "research_id": ctx.state["run_id"],
                "research_question": brief.research_question, "literature_synthesis": synthesis,
                "hypotheses": hypotheses, "claim_contract": CLAIM_MODE_REQUIRED,
                "created_at": now_iso(),
            }
            validate_artifact("research_plan", plan)
            if not select_from_cards:
                recommendation = (read_json(recommendation_path) if recommendation_path.exists()
                                  else ({"recommended_hypothesis_id": hypotheses[0]["hypothesis_id"],
                                         "reason": "直接实验按用户锁定的单一比较执行，不在 PLAN 阶段改换研究目标。",
                                         "risks": [], "evidence_refs": []}
                                        if direct_experiment else planner.recommend_hypothesis(
                                      hypotheses, synthesis, brief.budget,
                                      **({"dataset_sources": sources} if sources else {}),
                                      **({"solution_optimization": True} if optimization else {}))))
                _validate_recommendation(recommendation, hypotheses, synthesis)
                if not recommendation_path.exists():
                    write_json_atomic(recommendation_path, recommendation)
            if not plan_path.exists():
                write_json_atomic(plan_path, plan)
            if not select_from_cards:
                _write_hypotheses_markdown(plan_dir / "hypotheses.md", hypotheses, recommendation,
                                           optimization=optimization)
            fallback_note = ""
            if select_from_cards and (plan_dir / "card_fallback.json").is_file():
                fallback = read_json(plan_dir / "card_fallback.json")
                failed = [row["hypothesis_id"] for row in fallback["attempts"]]
                fallback_note = (
                    f"原推荐 {', '.join(failed)} 科学协议阶段失败，"
                    f"已回退到 {recommendation['recommended_hypothesis_id']}"
                )
            return GateResult(checks=[
                Check("RESEARCH-PLAN", True, detail=f"{len(hypotheses)} hypotheses"),
                Check("RESEARCH-PLAN-REFERENCES", True),
                *([Check("RESEARCH-CARD-FALLBACK", True, "warn", fallback_note)]
                  if fallback_note else []),
                Check("RESEARCH-ENRICHMENT-COVERAGE", not missing, "warn",
                      "仍缺全文字段 · " + ", ".join(sorted(missing)) if missing else ""),
            ], artifacts=[
                MODE_PATH, "plan/literature_enrichment.json", "plan/literature_synthesis.json", "plan/research_plan.v1.json",
                "plan/recommendation.json", "plan/hypothesis_pool.jsonl", "plan/hypotheses.md",
                *(["plan/idea_pool.jsonl"] if select_from_cards else []),
                *(["plan/card_fallback.json"] if (plan_dir / "card_fallback.json").is_file() else []),
                *(["plan/dataset_sources.json"] if sources else []),
            ])
        except DesignPending as exc:
            return GateResult(checks=[Check(exc.code, False, detail=str(exc))],
                              artifacts=[MODE_PATH, *idea_artifacts, exc.path], wait_for_human=True)
        except (BudgetError, PlannerError, ContractError, DataAnalysisError, ExecutionError,
                OSError, ValueError) as exc:
            diagnostics = getattr(exc, "diagnostics", None)
            if diagnostics:
                write_json_atomic(plan_dir / "hypothesis_validation.json", {
                    "schema_version": 1,
                    "research_id": ctx.state["run_id"],
                    "error": str(exc),
                    **diagnostics,
                    "created_at": now_iso(),
                })
            if select_from_cards and hypothesis_path.is_file():
                idea_artifacts.append("plan/hypothesis_pool.jsonl")
            return GateResult(checks=[Check("RESEARCH-PLAN", False, detail=str(exc))],
                              artifacts=[MODE_PATH, *idea_artifacts] if idea_artifacts else [])


def _dataset_constraints_snapshot(ctx, chat=None):
    """在 Planner 提出数据候选前冻结用户约束，供恢复和派生分支复核。"""
    path = ctx.path("plan") / "dataset_constraints.json"
    if path.is_file():
        snapshot = read_json(path)
        if snapshot["task_sha256"] != task_dataset_digest(ctx.task):
            raise ValueError("CONSTRAINT_CONFLICT · 用户数据约束快照与任务不一致")
        return snapshot
    snapshot = parse_dataset_constraints(ctx.task, chat)
    write_json_atomic(path, snapshot)
    return snapshot


def _allowed_native_experiments(snapshot):
    """让带用户数据约束的新实验走有完整资源冻结的执行入口。"""
    rules = snapshot["rules"]
    if any(rule["kind"] not in {"require_identity", "exclude_identity"} for rule in rules):
        return ()
    required = {rule["value"] for rule in rules if rule["kind"] == "require_identity"}
    excluded = {rule["value"] for rule in rules if rule["kind"] == "exclude_identity"}
    if len(required) > 1:
        return ()
    # 只有直接登记的表示可走原生执行器，其他身份需由 Resolver 检查等价来源。
    licensed = {row["dataset_id"] for row in DATASETS if row["license_status"] == "VERIFIED"
                and row["canonical_id"] == row["dataset_id"] and row["dataset_id"] not in excluded
                and (not required or row["dataset_id"] in required)}
    return tuple(item for item in CATALOG if item["dataset_ref"] in licensed)


def _verify_public_sources(ctx, hypotheses, evidence, synthesis):
    """推荐前冻结已探测的公开文件，未获得可用来源的分支保留为不可执行候选。"""
    plan_dir = ctx.path("plan")
    path = plan_dir / "dataset_sources.json"
    if (plan_dir / "research_plan.v1.json").exists():
        # 已规划的旧任务继续使用原有实验快照。
        return read_json(plan_dir / "research_plan.v1.json")["hypotheses"], read_json(path) if path.exists() else {}
    saved = read_json(path) if path.exists() else {}
    snapshot = _dataset_constraints_snapshot(ctx)
    constraints = ctx.task.get("constraints", {})
    byte_limit = int(constraints.get("max_dataset_gb", 1) * 10**9)
    deadline = time.monotonic() + min(25, remaining_seconds(dict(ctx.state), ctx.task))
    resolved = []
    native = {item["executor_id"] for item in _allowed_native_experiments(snapshot)}
    for hypothesis in hypotheses:
        config = hypothesis.get("generated_plan", {})
        if hypothesis["candidate_experiment_id"] != GENERATED:
            if hypothesis["candidate_experiment_id"] not in native | {"unsupported"}:
                hypothesis = {**hypothesis, "candidate_experiment_id": "unsupported", "feasibility": {
                    "score": 0, "reason": "登记执行器未满足许可证或用户数据约束，请使用可冻结数据的实验入口",
                }}
            resolved.append(hypothesis)
            continue
        key = hypothesis["hypothesis_id"]
        request = dataset_request(hypothesis, ctx.task, snapshot)
        record = saved.get(key)
        # 旧版来源记录无请求摘要，保留其已探测来源供旧研究恢复。
        if record is None or record.get("request_sha256", dataset_digest(request)) != dataset_digest(request):
            record = discover_sources(hypothesis, evidence, synthesis, deadline=deadline, byte_limit=byte_limit,
                                      task=ctx.task, include_resolution=True, constraints_snapshot=snapshot)
            if isinstance(record, list):
                record = {"candidates": record}
            saved[key] = record
            write_json_atomic(path, saved)
        available = next((row for row in record["candidates"] if row["status"] == "AVAILABLE"
                          and not (constraints.get("offline") and row.get("url", "").startswith("https://"))), None)
        if available is None:
            resolved.append({**hypothesis, "candidate_experiment_id": "unsupported", "feasibility": {
                "score": 0, "reason": "未找到可选数据源 · " + record.get("reason", "OFFLINE" if constraints.get("offline") else "NOT_FOUND"),
            }})
            continue
        candidate = {**hypothesis, "generated_plan": dict(config)}
        freeze_dataset_source(candidate, available)
        validate_artifact("generated_plan", candidate["generated_plan"])
        resolved.append(candidate)
    return resolved, saved


def _knowledge_report(ctx, brief, evidence, enrichments):
    return save_knowledge_report(
        ctx.run_dir, brief, evidence, enrichments,
        lambda item, sources: ResearchPlanner(ResearchChat(ctx.run_dir)).synthesize_knowledge(item, sources),
    )


def _load_innovation_frame(planner, brief, synthesis, evidence, plan_dir):
    """恢复或在 Idea 生成前构造有证据出处的研究问题框架。"""
    path = plan_dir / "innovation_frame.json"
    if path.is_file():
        frame = read_json(path)
        validate_artifact("innovation_frame", frame, source=str(path))
        return frame
    frame_builder = getattr(planner, "frame_innovation_question", None)
    if callable(frame_builder):
        frame = frame_builder(brief, synthesis, evidence)
    else:
        refs = list(synthesis.get("evidence_refs", []))
        gaps = synthesis.get("research_gaps", [])
        frame = {
            "schema_version": 1, "research_question": brief.research_question,
            "target_setting": brief.background or brief.domain,
            "target_phenomenon": brief.research_question,
            "candidate_gaps": [{"gap": gap, "evidence_refs": refs} for gap in gaps[:5]
                               if isinstance(gap, str) and len(gap.strip()) >= 8]
                              or [{"gap": synthesis["summary"], "evidence_refs": refs}],
            "unknowns": list(synthesis.get("unknowns", [])), "evidence_refs": refs,
        }
    valid_ids = {row.get("evidence_id") or row.get("paper_id") for row in evidence}
    if (not frame.get("evidence_refs") or not set(frame["evidence_refs"]) <= valid_ids
            or any(not gap.get("evidence_refs") or not set(gap["evidence_refs"]) <= valid_ids
                   for gap in frame["candidate_gaps"])):
        raise PlannerError("创新研究框架缺少可核验文献出处")
    validate_artifact("innovation_frame", frame, source="PLAN innovation frame")
    write_json_atomic(path, frame)
    return frame


def _load_innovative_ideas(brief, evidence, plan_dir, *, innovation_frame=None):
    """恢复旧版完整创新假设池，兼容已保存状态中的复审和来源结果。"""
    path = plan_dir / "hypothesis_pool.jsonl"
    checkpoint = plan_dir / "innovation_discovery.json"
    if checkpoint.is_file():
        saved = read_json(checkpoint)
        validate_artifact("innovation_discovery", saved)
        if "idea_pool_sha256" in saved:
            raise ContractError("恢复创新工作流需要原始 idea_pool.jsonl")
        # 已完成的来源探测可能已将某些假设标记为不可执行，直接恢复其状态。
        return [row["hypothesis"] for row in saved["ideas"]]
    hypotheses = _read_jsonl(path)
    if not 3 <= len(hypotheses) <= 5:
        raise PlannerError("创新探索需要 3–5 条候选 Idea")
    valid_ids = {row.get("evidence_id") or row.get("paper_id") for row in evidence}
    for idea in hypotheses:
        idea.setdefault("research_question", (innovation_frame or {}).get(
            "research_question", brief.research_question,
        ))
        idea.setdefault("target_phenomenon", idea["claim"])
        validate_artifact("hypothesis", idea)
        invalid_refs = sorted(set(idea["related_evidence_ids"]) - valid_ids)
        if idea["candidate_experiment_id"] != GENERATED or invalid_refs:
            detail = f"不可用的 evidence ID：{', '.join(invalid_refs[:8])}" if invalid_refs else "不是通用实验执行器"
            raise PlannerError(f"{idea.get('hypothesis_id')} 缺少创新执行能力或有效文献引文 · {detail}")
    if len({idea["hypothesis_id"] for idea in hypotheses}) != len(hypotheses):
        raise PlannerError("创新候选的 hypothesis_id 不得重复")
    return hypotheses


def _previous_plan_validation_feedback(ctx: StageContext) -> str | None:
    """PLAN 自动重试或恢复时，把上次失败门禁的诊断交回 Planner。"""
    path = ctx.path("gates", "02_plan.json")
    if not path.is_file():
        return None
    gate = read_json(path)
    if gate.get("stage") != "PLAN" or gate.get("verdict") != "FAIL":
        return None
    failures = [f"{check.get('id', 'PLAN')}: {check['detail']}"
                for check in gate.get("checks", [])
                if isinstance(check, dict) and check.get("ok") is False and check.get("detail")]
    feedback = "\n".join(failures).strip()
    diagnostic_path = ctx.path("plan", "hypothesis_validation.json")
    if diagnostic_path.is_file():
        diagnostic = read_json(diagnostic_path)
        history = diagnostic.get("validation_history", [])
        details = [f"{row.get('candidate_ids', [])} · {row.get('error', '')}"
                   for row in history if isinstance(row, dict)]
        if details:
            feedback = "\n".join([feedback, *details[-3:]]).strip()
    return feedback[:2000] or None


def _innovation_plan(ctx, plan_dir, brief, planner, protocol, supervisor_root, evidence, enrichments,
                     synthesis, hypotheses, innovation_frame=None, *, cards=None, data_rules=()):
    """按创新状态机完成新颖性、数据来源、质量审计后才交给 EXP 设计 Pilot。"""
    constraints = ctx.task.get("constraints", {})
    byte_limit = int(float(constraints.get("max_dataset_gb", 1)) * 10**9)
    artifacts = [MODE_PATH, "plan/innovation_frame.json"]
    if cards is not None:
        artifacts.append("plan/idea_pool.jsonl")
    try:
        supervisor = SupervisorAdapter(
            supervisor_root, input_run=ctx.run_dir, offline=bool(constraints.get("offline")),
            max_resource_bytes=byte_limit,
        )
        workflow = InnovationDiscoveryWorkflow(
            ctx.run_dir, dict(ctx.state), dict(ctx.task), brief, planner, protocol,
            evidence, enrichments, synthesis, innovation_frame=innovation_frame,
        )
        def audit_candidate(idea):
            """首选保留原有产物位置，后备候选使用自己的冻结目录。"""
            expanded = workflow.workflow["ideas"]
            rejected = ((cards is not None and idea["hypothesis_id"] != expanded[0]["idea_id"])
                        or any(card["status"] == "DATA_BLOCKED" for card in expanded))
            root = (hypothesis_directory(ctx.run_dir, idea["hypothesis_id"]) / "preflight"
                    if rejected else ctx.run_dir)
            return prepare_innovation_dataset(
                root, idea, dict(ctx.task), dict(ctx.state), brief, planner, protocol,
                supervisor.create_analysis_gateway, byte_limit=byte_limit,
                offline=bool(constraints.get("offline")), research_root=ctx.run_dir,
            )

        def source_probe(idea):
            """沿用冻结数据约束与来源探测结果。"""
            return _discover_innovation_sources(ctx, idea, evidence, synthesis)

        if cards is None:
            result = workflow.run(hypotheses, source_probe, audit_candidate)
        else:
            literature_rows = [*evidence, *enrichments]
            def expand(card):
                """只展开完整假设；审查在假设写入恢复检查点之后进行。"""
                return planner.expand_selected_idea(
                    brief, synthesis, literature_rows, (), selected_idea=card, research_mode=INNOVATION,
                    innovation_frame=innovation_frame, data_rules=data_rules)

            def review_idea(hypothesis):
                """完整假设已持久化后再审查，避免审查失败丢失展开结果。"""
                if not ctx.state.get("scientific_protocol_version"):
                    return hypothesis
                try:
                    planner.scientific_review = protocol.scientific(
                        planner, brief, hypothesis, literature_rows, [])
                    return {**hypothesis,
                            "scientific_protocol_ref": science_reference(planner.scientific_review)}
                finally:
                    planner.scientific_review = None

            result = workflow.run_cards(
                cards,
                lambda: planner.screen_innovation_cards(brief, synthesis, literature_rows, cards,
                                                        innovation_frame=innovation_frame, data_rules=data_rules),
                expand,
                source_probe, audit_candidate,
                review_idea=review_idea,
            )
    except BudgetExhausted as error:
        result = {"status": "BUDGET_PAUSED", "reason": str(error)}
    except CallRetryExhausted as error:
        result = {"status": "COMPONENT_PAUSED", "reason": str(error)}
    except (DataAnalysisError, ExecutionError, OSError) as error:
        return GateResult(
            checks=[Check("INNOVATION-DATA-AUDIT", False, detail=str(error))],
            artifacts=artifacts + [relative for relative in (WORKFLOW_PATH, "resources/manifest.json")
                                   if (ctx.run_dir / relative).is_file()], wait_for_human=True,
        )
    for relative in (WORKFLOW_PATH, "plan/hypothesis_pool.jsonl"):
        if (ctx.run_dir / relative).is_file():
            artifacts.append(relative)
    if WORKFLOW_PATH in artifacts:
        _write_innovation_markdown(plan_dir / "innovation.md", read_json(ctx.run_dir / WORKFLOW_PATH))
        artifacts.append("plan/innovation.md")
    if ctx.state.get("scientific_protocol_version"):
        artifacts.extend(path.relative_to(ctx.run_dir).as_posix()
                         for path in sorted(ctx.run_dir.glob("H*/protocols/scientific-v*.json")))
    if result["status"] in {"CAPABILITY_UNSUPPORTED", "SCIENTIFIC_REVIEW"}:
        return GateResult(checks=[Check(result["status"], False, detail=result["reason"])],
                          artifacts=artifacts, wait_for_human=True)
    if result["status"] == "BUDGET_PAUSED":
        return GateResult(checks=[Check("INNOVATION-BUDGET", False, detail=result["reason"])],
                          artifacts=artifacts, wait_for_human=True)
    if result["status"] == "COMPONENT_PAUSED":
        # 组件失败保留检查点：恢复时复用已完成的检索、审查和候选，不重跑实验前流程。
        return GateResult(checks=[Check("INNOVATION-COMPONENT-PAUSED", False, detail=result["reason"])],
                          artifacts=artifacts, wait_for_human=True)
    if result["status"] == "NEEDS_HUMAN":
        return GateResult(
            checks=[Check("INNOVATION-NOVELTY-SEARCH", False, detail=result["reason"])],
            artifacts=artifacts, wait_for_human=True,
        )
    if result["status"] == "KNOWLEDGE_FALLBACK":
        clarification = clarification_for_fallback(ctx.run_dir, result["reason"])
        if clarification is not None:
            return GateResult(
                checks=[Check("DATASET-AMBIGUITY", False, detail=clarification["question"])],
                artifacts=[*artifacts, "plan/dataset_constraints.json",
                           "plan/dataset_sources.json", "plan/dataset_clarification.json"],
                wait_for_human=True,
            )
        fallback = _innovation_knowledge_fallback(ctx, plan_dir, brief, evidence, enrichments, result["reason"])
        fallback.artifacts = list(dict.fromkeys([*fallback.artifacts, *artifacts]))
        return fallback

    for hypothesis in result["hypotheses"]:
        validate_hypothesis_claim_contract(hypothesis, source="innovation research plan")
    plan = {
        "schema_version": 1, "research_id": ctx.state["run_id"],
        "research_question": brief.research_question, "literature_synthesis": synthesis,
        "hypotheses": result["hypotheses"], "claim_contract": CLAIM_MODE_REQUIRED,
        "created_at": now_iso(),
    }
    validate_artifact("research_plan", plan)
    recommendation = result["recommendation"]
    _validate_recommendation(recommendation, result["hypotheses"], synthesis)
    write_json_atomic(plan_dir / "recommendation.json", recommendation)
    write_json_atomic(plan_dir / "research_plan.v1.json", plan)
    _write_hypotheses_markdown(plan_dir / "hypotheses.md", result["hypotheses"], recommendation)
    workflow = read_json(plan_dir / "innovation_discovery.json")
    interrupted = [f"{identifier} · {row['reason']}" for identifier, row in workflow.get("card_failures", {}).items()
                   if row["status"] in {"BUDGET_PAUSED", "COMPONENT_PAUSED", "NEEDS_HUMAN"}]
    selected_id = recommendation["recommended_hypothesis_id"]
    manifest, audit_dir = _selected_audit_paths(ctx.run_dir, selected_id)
    source_path = plan_dir / "dataset_sources.json"
    if source_path.is_file():
        sources = read_json(source_path)
        source = sources.setdefault(selected_id, {})
        selection = workflow["selection"]
        dataset = read_json(ctx.run_dir / manifest).get("dataset", {})
        source.update(selected_source_id=selection["dataset_source_id"], selection_reason=selection["reason"],
                      frozen_source={key: dataset.get(key) for key in (
                          "canonical_dataset_id", "provider_dataset_id", "provider_version", "source_url",
                          "source_sha256", "normalized_sha256", "license_status")})
        write_json_atomic(source_path, sources)
    return GateResult(
        checks=[Check("INNOVATION-DISCOVERY", True, detail="创新筛查与所选数据审核完成"),
                Check("RESEARCH-PLAN", True, detail="首选和可用候补已登记"),
                Check("RESEARCH-PLAN-REFERENCES", True),
                Check("RESEARCH-ENRICHMENT-COVERAGE", not bool(
                    {"methods", "baselines", "datasets", "metrics"} &
                    set(enrichment_summary(enrichments)["missing_fields"])), "warn"),
                *([Check("INNOVATION-CANDIDATE-PAUSED", False, "warn", "；".join(interrupted))]
                  if interrupted else [])],
        artifacts=[*artifacts, "plan/literature_enrichment.json", "plan/literature_synthesis.json",
                   "plan/dataset_sources.json",
                   "plan/research_plan.v1.json", "plan/recommendation.json",
                   "plan/hypotheses.md", manifest, audit_dir],
    )


def _discover_innovation_sources(ctx, hypothesis, evidence, synthesis):
    """探测前排 Idea 的公开文件或可用本地快照，暂不下载任何数据。"""
    dataset = hypothesis["generated_plan"]["dataset"]
    source = dataset["source"]
    if not source.startswith(("local:", "input:")):
        resolved, saved = _verify_public_sources(ctx, [hypothesis], evidence, synthesis)
        candidates = saved.get(hypothesis["hypothesis_id"], {}).get("candidates", [])
        return resolved[0], candidates

    available = True
    reason = ""
    if source == "input:dataset":
        declared = ctx.task.get("dataset_input")
        snapshot = ctx.path("inputs", "dataset")
        available = bool(declared and snapshot.is_file() and declared.get("format") == dataset["format"])
        reason = "用户数据快照缺失或格式不一致"
    elif source.startswith("local:"):
        raw = os.environ.get("SCIENTIST_RESOURCE_ROOT")
        base = Path(raw).expanduser().resolve() if raw else None
        resource = (base / source.removeprefix("local:")).resolve() if base else None
        available = bool(resource and base and resource.is_relative_to(base) and resource.is_file())
        reason = "用户授权目录中找不到本地数据集"
    else:
        available = False
        reason = "该 Idea 使用的实验数据来源尚未实现"
    if available:
        resolved, saved = _verify_public_sources(ctx, [hypothesis], evidence, synthesis)
        return resolved[0], saved.get(hypothesis["hypothesis_id"], {}).get("candidates", [])
    candidate = {"url": source, "file_type": dataset["format"],
                 "status": "AVAILABLE" if available else "UNAVAILABLE", **({} if available else {"reason": reason})}
    saved_path = ctx.path("plan", "dataset_sources.json")
    saved = read_json(saved_path) if saved_path.is_file() else {}
    saved[hypothesis["hypothesis_id"]] = {"candidates": [candidate]}
    write_json_atomic(saved_path, saved)
    return hypothesis, [candidate]


def _innovation_knowledge_fallback(ctx, plan_dir, brief, evidence, enrichments, reason):
    """实验候选或可靠数据不足时冻结知识综合模式并交付文献结论。"""
    mode = {"mode": KNOWLEDGE, "reason": "创新路径未通过证据或数据门禁，返回文献知识综合 · " + reason,
            "source": "PLANNER"}
    validate_artifact("research_mode", mode)
    write_json_atomic(ctx.path(*MODE_PATH.split("/")), mode)
    workflow_path = plan_dir / "innovation_discovery.json"
    if workflow_path.is_file():
        _write_innovation_markdown(plan_dir / "innovation.md", read_json(workflow_path))
    try:
        report = _knowledge_report(ctx, brief, evidence, enrichments)
    except (BudgetError, PlannerError, ContractError, ValueError) as error:
        return GateResult(checks=[Check("INNOVATION-KNOWLEDGE-FALLBACK", False, detail=str(error))],
                          artifacts=[MODE_PATH, WORKFLOW_PATH])
    return GateResult(
        checks=[Check("INNOVATION-FALLBACK", False, "warn", reason),
                Check("KNOWLEDGE-READY", report["summary"] is not None, "warn",
                      "仅基于可核验文献作答，未下载数据或执行实验")],
        artifacts=[MODE_PATH, REPORT_PATH, "plan/literature_enrichment.json",
                   *([WORKFLOW_PATH, "plan/innovation.md"] if workflow_path.is_file() else [])],
    )


def _selected_audit_paths(root: Path, hypothesis_id: str) -> tuple[str, str]:
    """报告已选方向的资源与审计路径，兼容旧研究的根目录快照。"""
    local = hypothesis_directory(root, hypothesis_id) / "preflight"
    base = local if local.exists() else root
    manifest = base / "resources" / "manifest.json"
    directory = base / read_json(manifest)["dataset_audit"]["directory"]
    return manifest.relative_to(root).as_posix(), directory.relative_to(root).as_posix()


def _completed_innovation_plan(ctx, plan_dir):
    """恢复已完成 PLAN 时复核冻结方向和数据回执，避免重做审查或下载。"""
    try:
        workflow = read_json(plan_dir / "innovation_discovery.json")
        plan = read_json(plan_dir / "research_plan.v1.json")
        recommendation = read_json(plan_dir / "recommendation.json")
        validate_artifact("innovation_discovery", workflow)
        validate_artifact("research_plan", plan)
        if "idea_pool_sha256" in workflow and digest(_read_jsonl(plan_dir / "idea_pool.jsonl")) != workflow["idea_pool_sha256"]:
            raise ContractError("创新工作流绑定的 Idea Card 池缺失或已改变")
        _validate_recommendation(recommendation, plan["hypotheses"], plan["literature_synthesis"])
        selected = next(item for item in plan["hypotheses"]
                        if item["hypothesis_id"] == recommendation["recommended_hypothesis_id"])
        manifest, audit_dir = _selected_audit_paths(ctx.run_dir, selected["hypothesis_id"])
        load_innovation_dataset_audit((ctx.run_dir / manifest).parent.parent, selected, require_suitable=True)
    except (ContractError, DataAnalysisError, KeyError, StopIteration, OSError, ValueError) as error:
        return GateResult(checks=[Check("INNOVATION-RESUME", False, detail=str(error))],
                          artifacts=[MODE_PATH, WORKFLOW_PATH], wait_for_human=True)
    return GateResult(
        checks=[Check("INNOVATION-DISCOVERY", True, detail="复用已审核的创新方向和数据快照")],
        artifacts=[MODE_PATH, WORKFLOW_PATH, "plan/research_plan.v1.json", "plan/recommendation.json",
                   "plan/hypothesis_pool.jsonl", manifest, audit_dir,
                   *(["plan/idea_pool.jsonl"] if "idea_pool_sha256" in workflow else [])],
    )


def _write_innovation_markdown(path: Path, workflow: dict) -> None:
    """生成 Idea 状态、修订次数、可行性和最终选题的简短审查摘要。"""
    lines = ["# 创新 Idea 筛查"]
    for row in sorted(workflow.get("card_screen", {}).get("assessments", []), key=lambda row: -row["score"]):
        identifier = row["hypothesis_id"]
        lines.append(f"- {identifier} · {row['score']:.2f} · {row['decision']} · {row['reason']}")
        failure = workflow["card_failures"].get(identifier)
        if failure:
            lines.append(f"  - {failure['status']} · {failure['reason']}")
    lines.extend(["", "| Idea | 当前研究问题 | 新颖性审查 | 修订 | 可行性 | 数据源 | 状态 |",
                  "|---|---|---:|---:|---:|---:|---|"])
    for idea in workflow["ideas"]:
        feasibility = idea.get("feasibility")
        score = f"{feasibility['score']:.2f}" if feasibility else "—"
        source_count = sum(item.get("status") == "AVAILABLE" for item in idea["dataset_sources"])
        question = str(idea["hypothesis"].get("research_question", "未记录"))
        question = question.replace("|", "\\|").replace("\n", " ")
        lines.append(f"| {idea['idea_id']} | {question} | {len(idea['novelty_reviews'])} 轮 | "
                     f"{idea['revision_count']} | {score} | {source_count} 可用 | {idea['status']} |")
    for idea in workflow["ideas"]:
        for review in idea["novelty_reviews"]:
            lines.extend(["", f"## {idea['idea_id']} · 第 {review['iteration']} 轮", "",
                          f"- 检索：{'；'.join(review.get('queries', [review['query']]))}",
                          f"- 证据充分性：{review.get('evidence_status', '未记录')}",
                          f"- 裁定：{review['decision']} · "
                          f"相似度 {review['similarity_score']:.2f}",
                          f"- 理由：{review['comments']}",
                          f"- 证据：{', '.join(review['evidence_refs']) or '未找到直接引用'}"])
            for field, values in review.get("revision_diff", {}).items():
                before, after = values.get("before"), values.get("after")
                before_text = "；".join(before) if isinstance(before, list) else str(before or "未记录")
                after_text = "；".join(after) if isinstance(after, list) else str(after or "未记录")
                lines.append(f"- 修订对比（{field}）：{before_text} → {after_text}")
            comparison = review.get("comparison") or {}
            if comparison:
                lines.extend([f"- 最近工作：{', '.join(comparison.get('closest_work', [])) or '未发现直接近邻'}",
                              f"- 机制重叠：{comparison.get('mechanism_overlap', '未说明')}",
                              f"- 已有工作解决的问题：{comparison.get('problem_solved', '未说明')}",
                              f"- 研究空白：{comparison.get('research_gap', '未说明')}",
                              f"- 差异仅为组件组合：{comparison.get('difference_is_only_combination', '未判定')}",
                              f"- 可区分实验：{comparison.get('distinguishing_experiment', '未说明')}"])
            for paper in review.get("paper_assessments", []):
                lines.append(f"- 逐篇评估：{paper.get('paper_id')} · {paper.get('title') or '无题名'} · "
                             f"{paper.get('relevance')} · 全文 {paper.get('deep_read_status', '无需或未执行')} · "
                             f"机制 {((paper.get('core_mechanism') or {}).get('value') or '未知')} · "
                             f"设定 {((paper.get('task_setting') or {}).get('value') or '未知')} · "
                             f"贡献 {((paper.get('contribution') or {}).get('value') or '未知')}")
    if workflow.get("selection"):
        lines.extend(["", "## 首选方向", "", workflow["selection"]["hypothesis_id"], "",
                      workflow["selection"]["reason"]])
        if workflow["selection"].get("selection_source") == "score_fallback":
            lines.extend(["", f"- 选择来源：{workflow['selection']['selection_source']}",
                          f"- 兜底原因：{workflow['selection']['fallback_reason']}",
                          f"- 任务约束检查：{workflow['selection']['task_constraint_check']}"])
    if workflow.get("fallback_reason"):
        lines.extend(["", "## 转入知识综合", "", workflow["fallback_reason"]])
    if workflow.get("needs_human_reason"):
        lines.extend(["", "## 需要人工确认", "", workflow["needs_human_reason"]])
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _load_synthesis(planner, brief, evidence, enrichments, plan_dir):
    """首次创建并核验文献综合，恢复时重用保存结果。"""
    path = plan_dir / "literature_synthesis.json"
    if path.exists():
        return read_json(path)
    result = planner.synthesize_literature(brief, evidence, enrichments)
    source_ids = {str(row[key]) for row in [*evidence, *enrichments]
                  for key in ("evidence_id", "paper_id") if row.get(key)}
    if not set(result["evidence_refs"]) <= source_ids:
        raise PlannerError("literature synthesis cited an unknown evidence ID")
    write_json_atomic(path, result)
    return result


def _load_idea_cards(planner, brief, synthesis, evidence, catalog, data_rules, path, *, research_mode,
                     innovation_frame=None):
    """恢复已保存的卡片，或在初审开始前原子保存本轮卡片。"""
    saved = path.is_file()
    ideas = (_read_jsonl(path) if saved else
             planner.generate_idea_cards(brief, synthesis, evidence, catalog, data_rules=data_rules,
                                         research_mode=research_mode, innovation_frame=innovation_frame))
    ResearchPlanner.validate_idea_cards(ideas, evidence, research_mode=research_mode)
    if not saved:
        write_jsonl_atomic(path, ideas)
    return ideas


def _load_idea_review(planner, brief, synthesis, evidence, catalog, ideas, data_rules, path, *, research_mode):
    """恢复已核对的推荐，展开失败时保留初审结果。"""
    saved = path.is_file()
    review = (read_json(path) if saved else
              planner.review_idea_cards(brief, synthesis, evidence, catalog, ideas, data_rules=data_rules,
                                        research_mode=research_mode))
    ResearchPlanner.validate_idea_review(review, ideas, evidence, research_mode=research_mode)
    if not saved:
        write_json_atomic(path, review)
    return review


def _idea_failure_summary(error: Exception) -> str:
    """把候选卡展开或科学审查阶段的异常转成可落盘的简要失败原因。"""
    if isinstance(error, DesignPending):
        return f"{error.code} · {error} · {error.path}"
    field = getattr(error, "field_path", None)
    prefix = type(error).__name__ + (f" · {field}" if field else "")
    return f"{prefix} · {error}"


def _fallback_idea_review(recommendation: dict, ideas: list[dict], evidence: list[dict],
                          research_mode: str, failed_id: str, reason: str) -> tuple[dict, str | None]:
    """科学协议阶段淘汰首卡后，把推荐回退到下一张仍可用的候选卡。

    回退优先保留可行性档位，其次沿用初审评估顺序；失败卡会写入阻断原因，
    使下一次恢复或回退不会再选中它。
    """
    optimization = research_mode == SOLUTION_OPTIMIZATION
    updated = deepcopy(recommendation)
    assessments = updated["idea_assessments"]
    assessment = next((row for row in assessments if row["hypothesis_id"] == failed_id), None)
    if assessment is None:
        raise ContractError(f"未找到失败候选 {failed_id} 的初审评估")
    short_reason = reason[:800]
    assessment["feasibility_status"] = "INFEASIBLE"
    assessment["feasibility_reason"] = (
        f"{str(assessment.get('feasibility_reason', '')).strip()} 科学协议阶段失败：{short_reason}"
    ).strip()
    blocking = list(assessment.get("blocking_issues", []))
    blocking.append(f"科学协议阶段失败：{short_reason}")
    assessment["blocking_issues"] = list(dict.fromkeys(blocking))
    if optimization:
        assessment["success_probability"] = None
        assessment["performance_value"] = None
        assessment["cost_level"] = None
    ranks = {"FEASIBLE": 0, "CONDITIONAL": 1}
    candidates = sorted(
        (ranks[row["feasibility_status"]], index, row["hypothesis_id"])
        for index, row in enumerate(assessments) if row["feasibility_status"] in ranks
    )
    if candidates:
        next_id = candidates[0][2]
        updated["status"] = "SELECTED"
        updated["recommended_hypothesis_id"] = next_id
        updated["reason"] = (
            f"原推荐 {failed_id} 在科学协议阶段未通过，按可行性档位和初审评估顺序"
            f"自动回退到 {next_id}。"
        )
        risks = list(updated.get("risks", []))
        note = f"自动回退：{failed_id} 未形成可批准的科学协议。"
        if note not in risks:
            risks.append(note)
        updated["risks"] = risks
    else:
        next_id = None
        updated["status"] = "NO_FEASIBLE_IDEA"
        updated["recommended_hypothesis_id"] = None
        updated["reason"] = "所有候选卡在科学协议阶段均未形成可执行协议。"
    ResearchPlanner.validate_idea_review(updated, ideas, evidence, research_mode=research_mode)
    return updated, next_id


def _write_card_fallback(plan_dir: Path, research_id: str, *, recommendation_before: dict,
                         failed_id: str, failure: Exception, hypothesis: dict | None,
                         next_id: str | None) -> Path:
    """记录首卡失败后的回退轨迹，并保留失败展开的完整 Hypothesis 供排查。"""
    path = plan_dir / "card_fallback.json"
    record = (read_json(path) if path.is_file() else {
        "schema_version": 1,
        "research_id": research_id,
        "attempts": [],
        "created_at": now_iso(),
    })
    record.setdefault("initial_recommendation", deepcopy(recommendation_before))
    attempt = {
        "hypothesis_id": failed_id,
        "phase": "scientific_review" if hypothesis is not None else "expansion",
        "error_type": type(failure).__name__,
        "reason": _idea_failure_summary(failure),
        "next_hypothesis_id": next_id,
        "at": now_iso(),
    }
    if isinstance(failure, DesignPending):
        attempt.update({"code": failure.code, "path": failure.path})
    field_path = getattr(failure, "field_path", None)
    if field_path:
        attempt["field_path"] = field_path
    diagnostics = getattr(failure, "diagnostics", None)
    if diagnostics:
        attempt["diagnostics"] = diagnostics
    if hypothesis is not None:
        attempt["hypothesis"] = hypothesis
        attempt["hypothesis_sha256"] = digest(hypothesis)
    record["attempts"].append(attempt)
    record["updated_at"] = now_iso()
    write_json_atomic(path, record)
    return path


def _no_feasible_idea_gate(recommendation: dict, artifacts: list[str]) -> GateResult:
    """候选卡全部不可行或科学协议淘汰后返回人工确认入口。"""
    blockers = " / ".join(
        f"{row['hypothesis_id']} · {', '.join(row['blocking_issues'])}"
        for row in recommendation["idea_assessments"]
    )
    return GateResult(checks=[Check("NO_FEASIBLE_IDEA", False, detail=blockers)],
                      artifacts=[MODE_PATH, *artifacts], wait_for_human=True)


def _load_hypotheses(planner, brief, synthesis, evidence, plan_dir, *, direct_experiment=False,
                     direct_spec=None, require_claims=True, experiment_catalog=CATALOG,
                     solution_optimization=False, selected_idea=None, research_mode=None, data_rules=()):
    """核对假设契约并保存初始候选，兼容已有完整计划和假设池。"""
    path = plan_dir / "hypothesis_pool.jsonl"
    plan_path = plan_dir / "research_plan.v1.json"
    replace_pool = False
    # Manager 可能已将衍生假设加入池，已完成 PLAN 使用冻结的初始假设。
    if plan_path.is_file() and (selected_idea is not None or (solution_optimization and not path.exists())):
        hypotheses = read_json(plan_path)["hypotheses"]
    elif path.exists():
        hypotheses = _read_jsonl(path)
        if selected_idea is not None:
            try:
                ResearchPlanner.validate_idea_expansion(hypotheses, selected_idea)
            except (ContractError, PlannerError):
                # 恢复的池可能属于上一张已被科学协议淘汰的卡；按当前推荐重新展开并覆盖。
                hypotheses = [planner.expand_selected_idea(
                    brief, synthesis, evidence, experiment_catalog, selected_idea=selected_idea,
                    research_mode=research_mode, data_rules=data_rules,
                )]
                replace_pool = True
    elif selected_idea is not None:
        hypotheses = [planner.expand_selected_idea(
            brief, synthesis, evidence, experiment_catalog, selected_idea=selected_idea,
            research_mode=research_mode, data_rules=data_rules,
        )]
    else:
        kwargs = {"direct_experiment": direct_experiment, "direct_spec": direct_spec}
        if solution_optimization:
            kwargs["solution_optimization"] = True
        if "require_claims" in inspect.signature(planner.generate_hypotheses).parameters:
            kwargs["require_claims"] = require_claims
        hypotheses = planner.generate_hypotheses(brief, synthesis, evidence, experiment_catalog, **kwargs)
    if direct_experiment and len(hypotheses) != 1:
        raise PlannerError("DIRECT_EXPERIMENT 计划必须保持单一用户假设")
    valid_ids = {row[key] for row in evidence for key in ("evidence_id", "paper_id") if row.get(key)}
    for item in hypotheses:
        validate_artifact("hypothesis", item)
        if require_claims:
            validate_hypothesis_claim_contract(item, source="research plan hypothesis")
        if not solution_optimization and not item["related_evidence_ids"]:
            raise PlannerError(f"{item['hypothesis_id']} 须引用现有文献证据")
        if not set(item["related_evidence_ids"]) <= valid_ids:
            raise PlannerError(f"{item['hypothesis_id']} cites an unknown evidence ID")
    if len({item["hypothesis_id"] for item in hypotheses}) != len(hypotheses):
        raise PlannerError("假设 ID 重复")
    if selected_idea is not None:
        ResearchPlanner.validate_idea_expansion(hypotheses, selected_idea)
    if not path.exists() or replace_pool:
        write_jsonl_atomic(path, hypotheses)
    return hypotheses


def _write_user_experiment_spec(plan_dir, task, hypothesis, resolved):
    """冻结直接实验的用户要求、登记执行配置、默认补全值和原文来源。"""
    if resolved["executor_id"] == GENERATED:
        metrics = hypothesis["metric_candidates"]
        config = hypothesis["generated_plan"]
        if not metrics or set(metrics) != set(config["metrics"]):
            raise PlannerError("直接对照的评价规格必须覆盖全部声明指标")
        resolved = {**resolved, "dataset_ref": config["dataset"]["ref"],
                    "baseline_method_ref": hypothesis["baseline_candidates"][0],
                    "candidate_method_ref": hypothesis["method_candidates"][0],
                    "baseline_config": {"method": hypothesis["baseline_candidates"][0]},
                    "candidate_config": {"method": hypothesis["method_candidates"][0]},
                    "primary_metric": metrics[0], "secondary_metrics": metrics[1:]}
    baseline_ref = resolved["baseline_method_ref"]
    candidate_ref = resolved["candidate_method_ref"]
    baseline = resolved["baseline_config"]
    candidate = resolved["candidate_config"]
    generated = resolved["executor_id"] == GENERATED
    split = "generated-holdout-v1" if generated else "paired-holdout-v1"
    spec = {
        "schema_version": 1,
        "mode": "DIRECT_EXPERIMENT",
        "research_question": task["question"],
        "source": resolved["source"],
        "hypothesis_id": hypothesis["hypothesis_id"],
        "dataset": resolved["dataset_ref"],
        "baseline": {"method_ref": baseline_ref, "execution": baseline},
        "candidate": {"method_ref": candidate_ref, "execution": candidate},
        "primary_metric": resolved["primary_metric"],
        "secondary_metrics": resolved["secondary_metrics"],
        "experiment_stages": ["PILOT", "CONFIRMATION"],
        "executor_id": resolved["executor_id"],
        "fixed_fields": ["dataset", "baseline", "candidate", "primary_metric", "secondary_metrics",
                         "experiment_stages"],
        "resolved_fields": {
            "split_ref": split,
            "pilot_seeds": [42],
            "confirmation_seeds": [42, 43, 44],
        },
        "defaults_used": {
            "split_ref": split,
            "seeds": {"pilot": [42], "confirmation": [42, 43, 44]},
            "baseline_execution": baseline,
            "candidate_execution": candidate,
        },
        "field_sources": {
            "dataset": resolved["source"],
            "baseline": resolved["source"],
            "candidate": resolved["source"],
            "primary_metric": resolved["source"],
            "secondary_metrics": resolved["source"],
            "experiment_stages": resolved["source"],
            "split_ref": {"source": "registered_default", "value": split},
            "pilot_seeds": {"source": "registered_default", "value": [42]},
            "confirmation_seeds": {"source": "registered_default", "value": [42, 43, 44]},
        },
    }
    if not generated:
        params = baseline["params"]
        spec["resolved_fields"].update(estimator=baseline["estimator"], estimator_params=params,
                                       distance_metric=params.get("metric", "minkowski"), distance_p=params.get("p", 2))
        spec["field_sources"].update({
            "estimator_params": {"source": "method_registry", "method_ref": baseline_ref},
            "baseline.execution": {"source": "method_registry", "method_ref": baseline_ref},
            "candidate.execution": {"source": "method_registry", "method_ref": candidate_ref},
        })
    spec["spec_sha256"] = hashlib.sha256(json.dumps(
        spec, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    ).encode("utf-8")).hexdigest()
    validate_artifact("user_experiment_spec", spec, source="PLAN user experiment specification")
    write_json_atomic(plan_dir / "user_experiment_spec.json", spec)


def _load_direct_experiment_spec(plan_dir, *, task):
    """恢复已冻结规格，并校验原任务文本与规范化哈希。"""
    path = plan_dir / "user_experiment_spec.json"
    spec = read_json(path)
    digest = spec.pop("spec_sha256", None)
    actual = hashlib.sha256(json.dumps(
        spec, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    ).encode("utf-8")).hexdigest()
    spec["spec_sha256"] = digest
    if digest != actual or spec.get("research_question") != task.get("question"):
        raise ContractError("直接实验规格哈希或来源问题文本不一致")
    validate_artifact("user_experiment_spec", spec, source=str(path))
    return spec


def _validate_recommendation(recommendation, hypotheses, synthesis):
    """确保 Planner 推荐来自候选池，引用的证据来自综合结果。"""
    valid = {item["hypothesis_id"] for item in hypotheses}
    refs = set(synthesis["evidence_refs"])
    if recommendation["recommended_hypothesis_id"] not in valid:
        raise PlannerError("recommended hypothesis is outside the candidate pool")
    if not set(recommendation["evidence_refs"]) <= refs:
        raise PlannerError("recommendation cited evidence outside the literature synthesis")


def _clear_request(plan_dir: Path) -> None:
    """删除已消费的活动深读请求。"""
    request = plan_dir / "reading_request.json"
    if request.exists():
        request.unlink()


def _blocked(plan_dir: Path, summary: dict, missing: set[str]) -> GateResult:
    """写明全文字段缺项并暂停 Planner，避免仅凭摘要猜实验配置。"""
    write_json_atomic(plan_dir / "literature_enrichment.json", {
        **summary, "status": "WAITING_FOR_EVIDENCE", "missing_experiment_fields": sorted(missing),
    })
    (plan_dir / "evidence_blocker.md").write_text(
        "# 实验信息缺失\n\n尚未在可核对的全文证据中找到：" + ", ".join(sorted(missing))
        + "。系统暂停在证据门禁，未生成实验假设。\n", encoding="utf-8",
    )
    return GateResult(
        checks=[Check("NEEDS_MORE_EVIDENCE", False,
                      detail="实验仍缺可核对的依据 · " + ", ".join(sorted(missing)))],
        artifacts=["plan/literature_enrichment.json", "plan/evidence_blocker.md"], wait_for_human=True,
    )


def _write_hypotheses_markdown(path: Path, hypotheses: List[dict], recommendation: dict, *, optimization=False) -> None:
    """生成人工可读的假设比较表并列出 Planner 推荐。"""
    lines = [
        "# 候选研究假设", "",
        f"| ID | 可行性 | 性能价值 | {'比较价值' if optimization else '科学发现价值'} | 成本（分钟） |",
        "|---|---:|---:|---:|---:|",
    ]
    for item in hypotheses:
        lines.append(
            f"| {item['hypothesis_id']} | {item['feasibility']['score']:.2f} | "
            f"{item['performance_value']['score']:.2f} | {item['discovery_value']['score']:.2f} | "
            f"{item['expected_cost']['wall_minutes']:.1f} |"
        )
    for item in hypotheses:
        lines.extend([
            "", f"## {item['hypothesis_id']}", "", item["claim"], "",
            f"- 机制：{item['mechanism']}",
            f"- {'待验证的性能缺口' if optimization else '创新依据'}：{item['novelty_gap']}",
            f"- 预测：{'；'.join(item['predictions'])}",
            f"- 证伪条件：{'；'.join(item['falsification_criteria'])}",
            f"- 文献证据：{', '.join(item['related_evidence_ids'])}", "",
        ])
    lines.extend([
        f"Manager 后续评估将考虑 Planner 推荐 {recommendation['recommended_hypothesis_id']}。",
        f"推荐理由：{recommendation['reason']}", "",
    ])
    path.write_text("\n".join(lines), encoding="utf-8")


def _write_idea_cards_markdown(path: Path, ideas: list[dict], review: dict, *, research_mode: str) -> None:
    """在现有假设说明中展示初审依据，包括所有方向被阻断的情况。"""
    assessments = {row["hypothesis_id"]: row for row in review["idea_assessments"]}
    selected = review["recommended_hypothesis_id"]
    outcome = f"选中 {selected}" if selected else review["status"]
    optimization = research_mode == SOLUTION_OPTIMIZATION
    title = {SOLUTION_OPTIMIZATION: "优化方向初审", EXPERIMENTAL: "实验验证路径初审",
             REPRODUCTION: "论文复现路径初审"}[research_mode]
    lines = [f"# {title}", "", f"**{outcome}**", "", review["reason"]]
    if optimization:
        lines.extend(["", "成功概率和性能价值是初审估计。"])
    if review["risks"]:
        lines.extend(["", "- 推荐风险 · " + "、".join(review["risks"])])
    for idea in ideas:
        identifier = idea["hypothesis_id"]
        assessment = assessments[identifier]
        lines.extend([
            "", f"## {identifier} · {assessment['feasibility_status']}", "",
            idea["research_problem"], "",
            f"- 核心机制 · {idea['proposed_mechanism']}",
            f"- 对照思路 · {idea['approach_outline']}",
            f"- 预测 · {idea['prediction']}",
            f"- 证伪条件 · {idea['falsification']}",
            f"- 可行性依据 · {assessment['feasibility_reason']}",
        ])
        if assessment["blocking_issues"]:
            lines.append("- 阻断问题 · " + "、".join(assessment["blocking_issues"]))
        elif optimization:
            lines.append(f"- 成功概率 {assessment['success_probability']:.2f} · "
                         f"性能价值 {assessment['performance_value']:.2f} · 成本 {assessment['cost_level']}")
        if assessment["risks"]:
            lines.append("- 风险 · " + "、".join(assessment["risks"]))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
