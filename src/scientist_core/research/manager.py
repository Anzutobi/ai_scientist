"""在 EXP 中维护单活跃假设、预算与可恢复的实验进度。"""
from __future__ import annotations

import copy
import hashlib
import json
import re
from pathlib import Path
import time
from typing import Callable, Mapping

from ..analysis.error_analysis import ErrorAnalysisService
from ..analysis.failure_triage import classify_failure
from ..analysis.research_result_adapter import ResearchResultError
from ..analysis.service import DataAnalysisComponentError, DataAnalysisError
from ..contracts.loader import (ContractError, load_schema, now_iso, read_json, sha256_file, validate_artifact,
                                write_json_atomic, write_jsonl_atomic)
from ..supervisor.analysis_artifact_gate import read_approved_analysis
from .budget import BudgetError, BudgetExhausted, CallRetryExhausted, remaining_seconds
from .catalog import experiment_entry
from .scientific_protocol import DesignPending, load_review, science_reference
from .claim_evidence import evaluate_tree, write_snapshot
from .claims import (CLAIM_MODE_LEGACY, CLAIM_MODE_NOT_APPLICABLE, CLAIM_MODE_REQUIRED,
                     compile_scientific_claims, ensure_frozen_registry,
                     extend_registry, registry_coverage, registry_entry,
                     load_research_plan_contract, resolve_research_plan_contract,
                     validate_hypothesis_claim_contract)
from .execution import ExecutionError, SupervisorAdapter
from .experiment_procedure import experiment_arms
from .exploration import build_outcome, recent_actions, validate_plan
from .generated_worker import preflight_interventions
from .human_review import review_form_session, review_record
from .human_constraints import matches_update
from .dossier import apply_dossier_decision, write_experiment_dossier
from .dataset_audit import load_innovation_dataset_audit, prepare_innovation_dataset
from .data_intervention import experiment_pairs
from .dataset_sources import discover_sources
from .dataset_resolver import freeze_dataset_source
from .innovation import _substantive_revision_fields, screen_innovation_novelty
from .intent import INNOVATION, SOLUTION_OPTIMIZATION, load_research_mode
from .layout import experiment_directory, hypothesis_directory
from .literature_refs import benchmark_rows
from .metric_definition import validate_metric_discovery
from .metric_registry import get_metric_definition
from .metric_workflow import (MetricDefinitionRevision, MetricUnavailable, approved_definitions, lifecycle_metrics,
                              require_confirmation_metrics, required_observations)
from .models import ResearchBrief
from .policy import (DecisionPolicy, PlannerRecommendationPolicy, TransitionError,
                     optimization_candidates, optimization_confirmation)
from .planner import PlannerError, ResearchPlanner
from .protocol_management import (ProtocolChangeRequested, ProtocolManagement, digest, field_value, issue,
                                 identify_issue, normalize_change_request)
from .protocol_compiler import compile_protocol, default_statistical_plan, protocol_issues, validate_ml_manifest
from .report import write_report
from .resources import GENERATED, generated_entry
from .structural_revision import escalation_reason, unsupported_operations

TERMINAL = {"FEASIBILITY_COMPLETE", "CONDITIONS_LIMITED", "INCONCLUSIVE", "PROTOCOL_BLOCKED",
            "SUPERVISION_BLOCKED"}
PAUSED = {"BUDGET_EXHAUSTED", "BUDGET_PAUSED", "COMPONENT_PAUSED"}
MAX_DERIVED_HYPOTHESES = 3
MAX_PROTOCOL_REVISIONS = 4
MAX_PROTOCOL_ROUNDS = 16
MAX_METRIC_DEFINITION_REVISIONS = 3


def _hypothesis_for_planner(hypothesis: dict, *, status: str | None = None) -> dict:
    """给 Planner 传入符合 Hypothesis Schema 的业务数据副本，不暴露 Manager 状态。"""
    fields = load_schema("hypothesis")["properties"].keys() - {"status"}
    payload = copy.deepcopy({field: value for field, value in hypothesis.items() if field in fields})
    if status is not None:
        payload["status"] = status
    validate_artifact("hypothesis", payload, source="Manager Planner input")
    return payload


def _compact_protocol_feedback(feedback: Mapping | None) -> dict | None:
    """交给 Planner 修订实验协议时去掉重复的审查上下文和证据副本。"""
    if not isinstance(feedback, Mapping):
        return None
    keys = ("draft", "draft_sha256", "issues", "verdict", "reason", "version", "unchanged_fields",
            "simplification", "change_request", "human_review", "rule_issues", "path", "suggestions")
    return {key: copy.deepcopy(feedback[key]) for key in keys if key in feedback}


def _sync_claim_registry(root: Path, tree: dict, plan: dict) -> dict | None:
    """让已批准的研究树与冻结 Registry 保持一致，支持崩溃后的幂等补齐。"""
    contract = resolve_research_plan_contract(Path(root), plan)
    if contract == CLAIM_MODE_NOT_APPLICABLE:
        return None
    registry = ensure_frozen_registry(
        root, plan["research_id"], plan["hypotheses"],
        allow_legacy=(contract == CLAIM_MODE_LEGACY), mode=contract,
    )
    if registry is None:
        return None
    registry = extend_registry(
        root, plan["research_id"], tree["hypotheses"],
        change_reason="研究树与冻结 Claim Registry 一致性同步",
    )
    write_json_atomic(
        Path(root) / "plan" / "claim_registry_summary.json",
        {**registry_coverage(registry), "mode": contract},
    )
    return registry


def apply_user_research_decision(root: Path, choice: str) -> dict:
    """应用用户对待确认 ResearchDecision 的明确批准或停止选择。"""
    tree_path = Path(root) / "research" / "tree.json"
    tree = read_json(tree_path)
    if tree.get("status") == "WAITING_HUMAN" and tree.get("pending_protocol_review"):
        if choice not in {"protocol-reviewed", "stop"}:
            raise PlannerError("协议待人工复核，请使用 protocol-reviewed 或 stop")
        if choice == "protocol-reviewed" and tree["pending_protocol_review"].get("form"):
            raise PlannerError("请在终端提交完整的人工复核表单")
        pending = tree.pop("pending_protocol_review")
        prior_attempts = {}
        if choice == "protocol-reviewed":
            for hypothesis in tree["hypotheses"]:
                if hypothesis["hypothesis_id"] in pending["hypothesis_ids"]:
                    hypothesis["status"] = hypothesis["protocol_review"]["return_status"]
                    hypothesis["protocol_review"]["resume_requested"] = True
                    hypothesis_id = hypothesis["hypothesis_id"]
                    prior_attempts[hypothesis_id] = tree.get("protocol_revision_state", {}).pop(hypothesis_id, {})
            tree.update(status="RESEARCHING", termination_reason=None)
        else:
            tree.update(status="INCONCLUSIVE", termination_reason="用户结束待复核的协议研究")
        tree["updated_at"] = now_iso()
        tree["events"].append({"at": tree["updated_at"], "event": "USER_PROTOCOL_REVIEW_RECORDED",
                               "id": tree["research_id"], "previous_attempts": prior_attempts})
        validate_artifact("research_tree", tree)
        write_json_atomic(tree_path, tree)
        return tree
    if tree.get("status") == "SUPERVISION_BLOCKED" and choice == "supervision-reviewed":
        active = next((item for item in tree["hypotheses"]
                       if item.get("hypothesis_id") == tree.get("current_hypothesis_id")), None)
        if active is None or active.get("status") not in {"ACTIVE", "PROMISING"}:
            raise PlannerError("Supervisor 复核后没有可恢复的当前假设")
        tree["status"] = "RESEARCHING"
        tree["termination_reason"] = None
        tree["updated_at"] = now_iso()
        tree["events"].append({"at": tree["updated_at"], "event": "SUPERVISION_REVIEW_ACCEPTED",
                               "id": tree["current_hypothesis_id"]})
        validate_artifact("research_tree", tree)
        write_json_atomic(tree_path, tree)
        return tree
    decision = tree.get("pending_decision")
    if (tree.get("status") != "WAITING_HUMAN" or not isinstance(decision, dict)
            or decision.get("status") != "WAITING_HUMAN" or decision.get("user_approval_required") is not True):
        raise PlannerError("当前研究树没有等待用户批准的 ResearchDecision")
    validate_artifact("research_decision", decision, source="research/tree.json pending_decision")
    if choice not in {"approve", "stop"}:
        raise ValueError("用户决策只能是 approve 或 stop")
    if choice == "approve":
        action = decision.get("proposed_action")
        if action == "SWITCH_HYPOTHESIS":
            target = next((item for item in tree["hypotheses"]
                           if item["hypothesis_id"] == decision.get("target_hypothesis_id")), None)
            if target is None or target.get("status") not in {"QUEUED", "PROMISING"}:
                raise PlannerError("待批准的目标假设已不再处于可执行状态")
            target["status"] = "ACTIVE"
            tree["current_hypothesis_id"] = target["hypothesis_id"]
            decision["user_choice"] = "APPROVE_SWITCH"
        elif action == "SPAWN_HYPOTHESIS":
            candidate = decision.get("derived_hypothesis")
            if not isinstance(candidate, dict) or any(
                item.get("hypothesis_id") == candidate.get("hypothesis_id") for item in tree["hypotheses"]
            ):
                raise PlannerError("待批准的衍生假设缺失或已存在")
            validate_artifact("hypothesis", candidate, source="Approved derived hypothesis")
            # 动态衍生假设不能继承历史 LEGACY 规则：缺少结构化主张时不写入研究树。
            validate_hypothesis_claim_contract(candidate, source="Approved derived hypothesis")
            parent = next((item for item in tree["hypotheses"]
                           if item["hypothesis_id"] == candidate.get("parent_hypothesis_id")), None)
            optimization = (load_research_mode(Path(root)) or {}).get("mode") == SOLUTION_OPTIMIZATION
            if (parent is None or (not optimization and candidate.get("novelty_status") not in {"ACCEPTED", "PROVISIONAL"})
                    or candidate.get("feasibility_status") != "FEASIBLE"
                    or candidate.get("origin") != "FAILURE_DERIVED"):
                raise PlannerError("衍生假设的谱系、新颖性或可行性门禁未通过")
            if (not isinstance(decision.get("derivation_review"), dict)
                    or decision["derivation_review"].get("selected_dataset_source", {}).get("status") != "AVAILABLE"
                    or not decision["derivation_review"].get("dataset_selection")):
                raise PlannerError("衍生假设的精确数据源选择和 DatasetAudit 门禁尚未完成")
            candidate.update(status="CANDIDATE", feasibility_status="FEASIBLE")
            tree["hypotheses"].append(candidate)
            tree["current_hypothesis_id"] = None
            decision["user_choice"] = "APPROVE_DERIVED_HYPOTHESIS"
            review_events = [] if optimization else ["HYPOTHESIS_NOVELTY_REVIEWED"]
            for event_name in [*review_events, "HYPOTHESIS_FEASIBILITY_REVIEWED", "HYPOTHESIS_DERIVED"]:
                tree["events"].append({"at": now_iso(), "event": event_name,
                                       "id": candidate["hypothesis_id"]})
        else:
            raise PlannerError("此待确认动作不能以 approve 执行")
        decision.update(status="APPLIED", applied_at=now_iso())
        event = "USER_DECISION_RECORDED"
        tree["status"] = "RESEARCHING"
    else:
        decision.update(status="APPLIED", user_choice="STOP_RESEARCH", applied_at=now_iso())
        tree["status"] = "INCONCLUSIVE"
        tree["current_hypothesis_id"] = None
        tree["termination_reason"] = "用户选择停止待确认的研究路线"
        event = "USER_DECISION_RECORDED"
    for node in tree["nodes"]:
        if node.get("run_id") == decision.get("trigger_run_id") and node.get("research_decision"):
            node["research_decision"] = decision
            node["decision_state"] = "APPLIED"
            state_path = Path(root) / "state.json"
            if state_path.is_file():
                state = read_json(state_path)
                run_directory = experiment_directory(Path(root), state, node)
                apply_dossier_decision(run_directory, node, decision)
            break
    tree.pop("pending_decision", None)
    tree["updated_at"] = now_iso()
    tree["events"].append({"at": tree["updated_at"], "event": event, "id": decision["decision_id"]})
    validate_artifact("research_tree", tree)
    write_json_atomic(tree_path, tree)
    if decision.get("user_choice") == "APPROVE_DERIVED_HYPOTHESIS":
        _sync_claim_registry(Path(root), tree, read_json(Path(root) / "plan" / "research_plan.v1.json"))
    return tree


class ExperimentManager:
    """维护研究进度；研究判断通过可替换策略接口应用 Planner 建议。"""

    def __init__(self, root: Path, state: dict, task: dict, planner: ResearchPlanner,
                 supervisor: SupervisorAdapter, decision_policy: DecisionPolicy | None = None,
                 on_event: Callable[[dict], None] | None = None,
                 protocol: ProtocolManagement | None = None,
                 error_analysis: ErrorAnalysisService | None = None) -> None:
        """绑定实验服务、进度回调以及默认采用 Planner 建议的决策策略。"""
        self.root = root.resolve()
        self.state, self.task = state, task
        self.brief = ResearchBrief.from_task(task)
        self.planner, self.supervisor = planner, supervisor
        self.decision_policy = decision_policy or PlannerRecommendationPolicy()
        self.on_event = on_event
        self.protocol = protocol
        if isinstance(supervisor, SupervisorAdapter):
            supervisor.metric_protocol = protocol
        self.error_analysis = error_analysis or ErrorAnalysisService()
        self.path = self.root / "research" / "tree.json"
        self.budget = task["budget"]
        self.protocol_revision_state = {}
        self.claim_registry: dict | None = None
        self.claim_contract: str | None = None
        if (self.root / "plan" / "research_plan.v1.json").is_file():
            try:
                self.claim_contract = load_research_plan_contract(self.root)
            except ContractError:
                # 留给 run() 报告明确的计划契约错误；任何预留/证据边界仍按未解析模式阻断。
                self.claim_contract = None
        constraints = task.get("constraints") or {}
        self.exploration_enabled = bool(constraints.get("exploration_enabled", False))
        self.exploration_config = dict(constraints.get("exploration") or {})

    def run(self) -> dict:
        """恢复或初始化研究树，按预算推进，直到形成可行性结论。"""
        with review_form_session(self.root):
            return self._run_locked()

    def _run_locked(self) -> dict:
        """在表单和 Manager 共用的锁内读取并更新运行检查点。"""
        plan = read_json(self.root / "plan" / "research_plan.v1.json")
        validate_artifact("research_plan", plan)
        tree = read_json(self.path) if self.path.exists() else self._initialize(plan)
        # 缺少 claim_contract 不再是 LEGACY 的隐式入口；历史计划必须显式迁移。
        self.claim_contract = resolve_research_plan_contract(self.root, plan)
        self.claim_registry = _sync_claim_registry(self.root, tree, plan)
        self._load_protocol_revision_state(tree)
        validate_artifact("research_tree", tree)
        if tree["status"] in PAUSED:
            tree["budget"]["limits"] = dict(self.budget)
            if tree["status"] in {"BUDGET_EXHAUSTED", "BUDGET_PAUSED"}:
                for hypothesis in tree["hypotheses"]:
                    if (hypothesis.get("status") == "INFEASIBLE_RESOURCE"
                            and _budget_limited_hypothesis(hypothesis)):
                        hypothesis["status"] = hypothesis.pop("resource_return_status", "QUEUED")
                        hypothesis.pop("failure_reason", None)
                        hypothesis.pop("required_seconds", None)
                        hypothesis.pop("required_cells", None)
            tree["status"] = "RESEARCHING"
            self._save(tree, "RESEARCH_RESUMED", tree["research_id"])
        try:
            if self.protocol and tree["status"] not in TERMINAL:
                self.protocol.charter()
            while True:
                try:
                    self._advance(tree)
                    break
                except CallRetryExhausted as error:
                    hypothesis_id = tree.get("current_hypothesis_id")
                    if not hypothesis_id:
                        for hypothesis in tree["hypotheses"]:
                            if hypothesis["status"] == "QUEUED":
                                hypothesis.update(status="FAILED_CONDITIONS", failure_reason=str(error))
                        self._finish(tree, "CONDITIONS_LIMITED", str(error))
                        break
                    hypothesis = next(item for item in tree["hypotheses"]
                                      if item["hypothesis_id"] == hypothesis_id)
                    hypothesis.update(status="FAILED_CONDITIONS", failure_reason=str(error))
                    tree["current_hypothesis_id"] = None
                    self._save(tree, "CALL_RETRY_EXHAUSTED", hypothesis_id)
        except CallRetryExhausted as error:
            for hypothesis in tree["hypotheses"]:
                if hypothesis["status"] == "QUEUED":
                    hypothesis.update(status="FAILED_CONDITIONS", failure_reason=str(error))
            self._finish(tree, "CONDITIONS_LIMITED", str(error))
        except BudgetExhausted as error:
            tree["status"] = "BUDGET_PAUSED"
            tree["termination_reason"] = f"资源预算耗尽，保留已完成结果与活动假设 · {error}"
            self._save(tree, "PAUSED_BUDGET", tree.get("current_hypothesis_id") or tree["research_id"])
        self._write_claim_evidence(tree)
        self._write_report(tree)
        return tree

    def _advance(self, tree: dict) -> None:
        """推进实验队列，等待中的实验优先从检查点恢复。"""
        optimization = (load_research_mode(self.root) or {}).get("mode") == SOLUTION_OPTIMIZATION
        while tree["status"] not in TERMINAL | PAUSED | {"WAITING_HUMAN"}:
            if self.protocol:
                self._interpret_pending_human_reviews(tree)
                if tree["status"] in PAUSED:
                    break
            if not tree["current_hypothesis_id"]:
                selection = optimization_confirmation(tree) if optimization else None
                derived = (next((item for item in tree["hypotheses"]
                                 if item.get("status") == "CANDIDATE"
                                 and item.get("origin") == "FAILURE_DERIVED"), None)
                           if selection is None else None)
                if derived is not None:
                    self._prepare_derived_candidate(tree, derived)
                    if derived.get("status") != "QUEUED":
                        if tree["status"] in PAUSED | {"WAITING_HUMAN"}:
                            break
                        self._save(tree, "DERIVED_HYPOTHESIS_BLOCKED", derived["hypothesis_id"])
                        continue
                    derived["status"] = "ACTIVE"
                    tree["current_hypothesis_id"] = derived["hypothesis_id"]
                    self._save(tree, "HYPOTHESIS_DERIVED_READY", derived["hypothesis_id"])
                    continue
                hypothesis = (self._select_optimization_candidate(tree) if optimization else
                              next((h for h in tree["hypotheses"] if h["status"] in {"QUEUED", "PROMISING"}), None))
                if hypothesis is None:
                    selection = optimization_confirmation(tree) if optimization else None
                    if selection:
                        selected = next(item for item in tree["hypotheses"]
                                        if item["hypothesis_id"] == selection["id"])
                        if _budget_limited_hypothesis(selected):
                            tree.update(status="BUDGET_PAUSED", current_hypothesis_id=None,
                                        termination_reason=selected["failure_reason"])
                            self._save(tree, "PAUSED_BUDGET", selected["hypothesis_id"])
                            break
                        if not (selected["status"] == "BLOCKED_PROTOCOL" and self._requires_protocol_review(selected)):
                            self._finish(tree, "INCONCLUSIVE", "已选优化方案未获得独立确认；保留开发集观察。")
                            break
                    if self._only_budget_limited(tree):
                        reasons = [item.get("failure_reason", "") for item in tree["hypotheses"]
                                   if item.get("failure_reason")]
                        tree.update(status="BUDGET_PAUSED", current_hypothesis_id=None,
                                    termination_reason="资源预算暂停 · " + "；".join(reasons))
                        self._save(tree, "PAUSED_BUDGET", tree["research_id"])
                        break
                    pending = [item["hypothesis_id"] for item in tree["hypotheses"]
                               if item["status"] == "BLOCKED_PROTOCOL"
                               and self._requires_protocol_review(item)
                               and (selection is None or item["hypothesis_id"] == selection["id"])]
                    if pending:
                        reason = f"候选 {'、'.join(pending)} 的协议仍需人工复核，详情见运行总览。"
                        tree.update(status="WAITING_HUMAN", termination_reason=reason,
                                    pending_protocol_review={"hypothesis_ids": pending, "reason": reason})
                        self._save(tree, "WAITING_PROTOCOL_REVIEW", tree["research_id"])
                        break
                    blocked = any(item["status"] == "BLOCKED_PROTOCOL" for item in tree["hypotheses"])
                    if blocked:
                        self._finish(tree, "PROTOCOL_BLOCKED", "协议受阻，尚未形成可用于最终结论的确认结果")
                    elif self._only_condition_limited(tree):
                        details = [item.get("failure_reason") for item in tree["hypotheses"]
                                   if item.get("failure_reason")]
                        reason = "；".join(details) or "所有候选均超出当前实验资源或调用条件"
                        self._finish(tree, "CONDITIONS_LIMITED", reason)
                    else:
                        self._finish(tree, "INCONCLUSIVE", "候选已用尽，未达到确认标准")
                    break
                resource_limit = self._hypothesis_resource_limit(hypothesis)
                if resource_limit:
                    self._mark_resource_infeasible(tree, hypothesis, resource_limit)
                    continue
                tree["current_hypothesis_id"] = hypothesis["hypothesis_id"]
                self._save(tree, "HYPOTHESIS_SELECTED", hypothesis["hypothesis_id"])
                if hypothesis["status"] == "QUEUED":
                    hypothesis["status"] = "ACTIVE"
                self._save(tree, "HYPOTHESIS_ACTIVATED", hypothesis["hypothesis_id"])
            hypothesis = next(h for h in tree["hypotheses"] if h["hypothesis_id"] == tree["current_hypothesis_id"])
            if hypothesis.get("status") == "CANDIDATE" and hypothesis.get("origin") == "FAILURE_DERIVED":
                self._prepare_derived_candidate(tree, hypothesis)
                if hypothesis.get("status") != "QUEUED":
                    tree["current_hypothesis_id"] = None
                    self._save(tree, "DERIVED_HYPOTHESIS_BLOCKED", hypothesis["hypothesis_id"])
                    continue
            nodes = [n for n in tree["nodes"] if n.get("hypothesis_id") == hypothesis["hypothesis_id"]]
            previous = nodes[-1] if nodes else None
            pending_research_decision = previous and previous.get("decision_state") == "PENDING"
            if (previous and previous["status"] in {"PLANNED", "RUNNING", "VERIFIED", "METRIC_PREPARATION_PENDING"}
                    and (not previous.get("assessment") or pending_research_decision)):
                node = previous
            else:
                kind = "CONFIRMATION" if hypothesis["status"] == "PROMISING" else "PILOT"
                try:
                    node = self._reserve(tree, hypothesis, kind, previous)
                except (ContractError, PlannerError, CallRetryExhausted) as exc:
                    if not (hypothesis.get("protocol_review") or {}).get("human_submission"):
                        raise
                    tree.update(status="COMPONENT_PAUSED", termination_reason=f"人工协议复审暂时失败 · {exc}")
                    self._save(tree, "USER_PROTOCOL_REVIEW_PAUSED", hypothesis["hypothesis_id"])
                    break
                if node is None:
                    if tree["status"] in TERMINAL | PAUSED | {"WAITING_HUMAN"}:
                        break
                    continue
            self._execute(tree, hypothesis, node)

    def _select_optimization_candidate(self, tree: dict) -> dict | None:
        """先尝试预算内的候选，最终从共享开发集协议的 Pilot 中冻结一项。"""
        if selection := optimization_confirmation(tree):
            return next((item for item in tree["hypotheses"] if item["hypothesis_id"] == selection["id"]
                         and item["status"] == "PROMISING"), None)
        queued = next((item for item in tree["hypotheses"] if item["status"] == "QUEUED"), None)
        ranked = optimization_candidates(tree)
        if not ranked:
            return queued
        pilot = ranked[0]
        cells, seconds = self._confirmation_allowance(pilot["spec"])
        remaining = self.budget["max_experiment_cells"] - tree["budget"]["cells_used"]
        if queued and remaining >= cells + 2 and remaining_seconds(self.state, self.task) >= seconds + 5:
            return queued
        if any(item["status"] == "BLOCKED_PROTOCOL" and self._requires_protocol_review(item)
               for item in tree["hypotheses"]) and remaining >= cells + 2:
            return None
        identifier = pilot["hypothesis_id"]
        self._save(tree, "OPTIMIZATION_CONFIRMATION_SELECTED", identifier, details={
            "pilot_run_id": pilot["run_id"], "comparable_pilot_run_ids": [node["run_id"] for node in ranked],
        })
        return next(item for item in tree["hypotheses"] if item["hypothesis_id"] == identifier)

    @staticmethod
    def _confirmation_allowance(pilot: dict) -> tuple[int, int]:
        """按同一实验臂和干预条件，为常规确认的三个种子留出额度。"""
        confirmation = {**pilot, "seeds": [0, 1, 2]}
        return (len(list(experiment_pairs(confirmation))) * len(experiment_arms(confirmation)),
                pilot["resource_budget"]["max_wall_seconds"])

    def _interpret_pending_human_reviews(self, tree: dict) -> None:
        """将已提交的人工补丁和修订草案作为同一个恢复检查点保存。"""
        candidates = []
        for hypothesis in tree["hypotheses"]:
            review = hypothesis.get("protocol_review") or {}
            submission = review.get("human_submission")
            if not submission or hypothesis["status"] not in {"QUEUED", "ACTIVE", "PROMISING"}:
                continue
            if not review.get("human_revision"):
                self._stage_human_revision(tree, hypothesis, review, submission)
                if tree["status"] in PAUSED:
                    return
            if review.get("human_revision") and not review.get("human_priority_recorded"):
                candidates.append(hypothesis)
        if candidates:
            try:
                choice = self.protocol.prioritize_human_reviews([
                    {"hypothesis_id": h["hypothesis_id"], "claim": h["claim"], "feasibility": h["feasibility"],
                     "expected_cost": h["expected_cost"], "performance_value": h["performance_value"],
                     "discovery_value": h["discovery_value"],
                     "human_review": h["protocol_review"]["human_revision"]["patch"]["explanation"]}
                    for h in candidates
                ], self.budget["max_experiment_cells"] - tree["budget"]["cells_used"])
            except (ContractError, CallRetryExhausted) as exc:
                choice = {"order": [h["hypothesis_id"] for h in candidates],
                          "reason": f"Reviewer 排序失败，保留已登记的候选顺序 · {exc}"}
            positions = {h: i for i, h in enumerate(choice["order"])}
            for h in candidates:
                h["protocol_review"]["human_priority_recorded"] = True
            positions_in_tree = [i for i, h in enumerate(tree["hypotheses"]) if h["hypothesis_id"] in positions]
            for index, h in zip(positions_in_tree, sorted(candidates, key=lambda h: positions[h["hypothesis_id"]])):
                tree["hypotheses"][index] = h
            self._save(tree, "USER_PROTOCOL_REVIEW_PRIORITIZED", tree["research_id"], details=choice)

    def _stage_human_revision(self, tree: dict, hypothesis: dict, review: dict, submission: dict) -> None:
        """校验表单与权威对象，再提交可恢复的人工修订草案。"""
        identifier = hypothesis["hypothesis_id"]
        if sum(event["id"] == identifier and (
            event["event"] == "USER_PROTOCOL_REVISION_STAGED" or
            (event["event"] == "USER_PROTOCOL_REVIEW_FAILED" and event.get("category") == "clarification")
        ) for event in tree["events"]) >= MAX_PROTOCOL_ROUNDS:
            self._reject_human_revision(tree, hypothesis, review, "revision_limit", "已达到人工协议修订轮次上限")
            return
        try:
            record = review_record(self.root, hypothesis)
            candidate = submission["candidate"]
            if (not record or candidate.get("review_path") != review.get("path")
                    or record["draft_sha256"] != candidate.get("draft_sha256")
                    or record["kind"] != candidate.get("kind")
                    or candidate.get("hypothesis_id") != identifier):
                raise ContractError("人工表单缺少可核验的原始草案，或所绑定的版本已变化")
        except ContractError as exc:
            self._reject_human_revision(tree, hypothesis, review, "draft_binding", str(exc))
            return
        original = _hypothesis_for_planner(hypothesis)
        try:
            patch, revised, draft = self.protocol.interpret_human_review(submission, original, record)
            if patch["unsupported"]:
                details = "；".join(f"{item.get('path', item['issue_id'])} · {item['reason']}"
                                   for item in patch["unsupported"])
                self._reject_human_revision(tree, hypothesis, review, "schema", details)
                return
            if patch["unresolved"]:
                unclear = {item["issue_id"]: item["reason"] for item in patch["unresolved"]}
                self._reject_human_revision(tree, hypothesis, review, "clarification", "；".join(unclear.values()),
                                            clarifications=unclear)
                return
            changes = {key: value for key, value in revised.items() if original.get(key) != value}
            if self.claim_registry and (
                revised.get("claim_aggregation") != original.get("claim_aggregation")
                or compile_scientific_claims(revised) != compile_scientific_claims(original)
            ):
                raise ContractError("修改会改变冻结 Claim Registry 中的科学主张或测量契约")
            observed = any(node.get("result_visibility") or node.get("assessment")
                           for node in tree["nodes"] if node.get("hypothesis_id") == identifier)
            if changes and observed:
                raise ContractError("结果可见后无法改写本研究的权威假设或评价定义，请在独立研究中审核")
            validate_metric_discovery(revised)
        except ContractError as exc:
            self._reject_human_revision(tree, hypothesis, review, "schema", str(exc))
            return
        except CallRetryExhausted as exc:
            tree.update(status="COMPONENT_PAUSED", termination_reason=f"人工补丁生成暂时失败 · {exc}")
            self._save(tree, "USER_PROTOCOL_REVIEW_PAUSED", identifier)
            return

        if self._entry(revised) is None:
            self._reject_human_revision(tree, hypothesis, review, "platform_capability", "平台没有可执行的候选实验资源")
            return
        if "generated_plan" in changes and revised["candidate_experiment_id"] != GENERATED:
            self._reject_human_revision(tree, hypothesis, review, "platform_capability",
                                        "/generated_plan · 当前登记执行器使用固定的数据及评价配置")
            return
        experiment_draft = draft if record["kind"] == "experiment" else review.get("experiment_checkpoint")
        if experiment_draft is not None:
            try:
                if submission.get("confirmation_plan") and experiment_draft.get("confirmation_plan") != submission["confirmation_plan"]:
                    raise ContractError("确认实验草案未精确落实研究者登记的确认计划")
                experiment_draft = self._sync_human_experiment(experiment_draft, revised, changes)
            except (ContractError, KeyError) as exc:
                self._reject_human_revision(tree, hypothesis, review, "platform_capability", str(exc))
                return
        changed_paths = [
            {"target": group["target"], "path": update["path"]}
            for group in patch["patches"] for update in group["updates"]
            if not matches_update(original if group["target"] == "hypothesis" else record["draft"], update)
        ]
        review.pop("human_review", None)  # 旧检查点在当前草案上重新翻译，不执行旧约束。
        review.pop("clarifications", None)
        review["human_revision"] = {
            "kind": record["kind"], "before_draft_sha256": record["draft_sha256"],
            "patch": patch, "changed_paths": changed_paths,
            "experiment_draft": experiment_draft,
            "experiment_draft_sha256": digest(experiment_draft) if experiment_draft is not None else None,
            "previous_hypothesis_fields": {key: original[key] for key in changes if key in original},
            "added_hypothesis_fields": sorted(changes.keys() - original.keys()),
            "previous_evaluation_review": hypothesis.get("evaluation_review"),
        }
        hypothesis.update(changes)
        if changes or record["kind"] == "evaluation":
            hypothesis.pop("evaluation_review", None)
        self._save(tree, "USER_PROTOCOL_REVISION_STAGED", identifier,
                   details={"before_draft_sha256": record["draft_sha256"], "changed_paths": changed_paths})

    def _sync_human_experiment(self, draft: dict, hypothesis: dict, changes: dict) -> dict:
        """只同步受权威对象变化影响的引用和评价字段，保留已审实验步骤。"""
        spec = {key: value for key, value in draft.items() if key != "protocol_binding"}
        if "generated_plan" in changes:
            spec["generated_plan"] = hypothesis["generated_plan"]
            entry = self._entry(hypothesis)
            for key in ("dataset_ref", "dataset_name", "split_ref", "evaluator_ref", "task_type"):
                spec[key] = entry[key]
        if changes.keys() & {"generated_plan", "primary_endpoint", "secondary_endpoints", "metric_candidates"}:
            endpoint = hypothesis.get("primary_endpoint")
            if endpoint:
                spec.update(primary_endpoint=endpoint, primary_metric=endpoint["metric"])
            if "secondary_endpoints" in hypothesis:
                spec["secondary_metrics"] = list(hypothesis["secondary_endpoints"])
            metrics = [spec["primary_metric"], *spec["secondary_metrics"]]
            entry = self._entry(hypothesis)
            if unavailable := set(metrics) - set(entry["metric_directions"]):
                raise ContractError(f"评价器不支持现有实验使用的指标 · {', '.join(sorted(unavailable))}")
            spec["metric_directions"] = {name: entry["metric_directions"][name] for name in metrics}
            if 1 + len(draft["secondary_metrics"]) != len(metrics):
                spec["resource_budget"] = {**spec["resource_budget"], "max_evaluator_calls": len(metrics)}
        validate_artifact("experiment", spec, source="人工修订后的实验草案")
        return spec

    @staticmethod
    def _human_revision_context(hypothesis: dict) -> dict | None:
        """只把复审所需的人工记录发送给 Reviewer，草案通过原参数传入。"""
        review = hypothesis.get("protocol_review") or {}
        revision = review.get("human_revision")
        if revision:
            return {"submission": review["human_submission"], **{
                key: revision[key] for key in ("kind", "patch", "before_draft_sha256", "changed_paths")
            }, "experiment_review_path": review.get("experiment_review_path")}
        return None

    def _reject_human_revision(self, tree: dict, hypothesis: dict, review: dict,
                               category: str, reason: str, *, clarifications: dict | None = None) -> None:
        """失败时恢复原权威对象，保留提交以便明确澄清或排查。"""
        revision = review.pop("human_revision", None)
        if revision:
            hypothesis.update(revision["previous_hypothesis_fields"])
            for key in revision["added_hypothesis_fields"]:
                hypothesis.pop(key, None)
            if revision["previous_evaluation_review"]:
                hypothesis["evaluation_review"] = revision["previous_evaluation_review"]
            else:
                hypothesis.pop("evaluation_review", None)
        review.update(reason=reason, needs_manual_resolution=bool(clarifications), failure_category=category)
        if clarifications:
            review["clarifications"] = clarifications
        else:
            review.pop("clarifications", None)
        hypothesis.update(status="BLOCKED_PROTOCOL", failure_reason=reason)
        if tree["current_hypothesis_id"] == hypothesis["hypothesis_id"]:
            tree["current_hypothesis_id"] = None
        self._save(tree, "USER_PROTOCOL_REVIEW_FAILED", hypothesis["hypothesis_id"],
                   details={"category": category, "reason": reason})

    def _ensure_innovation_audit(self, tree: dict, hypothesis: dict) -> dict | None:
        """为每个创新候选建立独立的来源审计检查点，失败时把队列交给下一候选。"""
        if hypothesis.get("candidate_experiment_id") != GENERATED:
            return {}
        audit_root = self._innovation_audit_root(hypothesis)
        try:
            constraints = self.task.get("constraints", {})
            bundle = prepare_innovation_dataset(
                audit_root, hypothesis, self.task, self.state, self.brief, self.planner, self.protocol,
                self.supervisor.create_analysis_gateway,
                byte_limit=int(float(constraints.get("max_dataset_gb", 1)) * 10**9),
                offline=bool(constraints.get("offline")), research_root=self.root,
            )
        except DataAnalysisComponentError as error:
            # 组件未完成审核时不改写候选结论，保留同一棵研究树等待恢复。
            tree["status"] = "COMPONENT_PAUSED"
            tree["termination_reason"] = f"数据审核组件未完成 · {error}"
            self._save(tree, "PAUSED_COMPONENT", hypothesis["hypothesis_id"])
            return None
        except (CallRetryExhausted, DataAnalysisError, OSError, ValueError) as error:
            review = hypothesis.get("protocol_review") or {}
            if review.get("human_revision"):
                self._reject_human_revision(tree, hypothesis, review, "protocol_rule", str(error))
            else:
                self._mark_protocol_blocked(tree, hypothesis, {"verdict": "NEEDS_REVISION", "reason": str(error)})
            return None
        assessment = bundle["audit"]["feasibility"]
        if bundle["audit"].get("research_data_fit"):
            hypothesis["data_fit"] = bundle["audit"]["research_data_fit"]
        if assessment["verdict"] != "SUITABLE":
            review = hypothesis.get("protocol_review") or {}
            if review.get("human_revision"):
                self._reject_human_revision(tree, hypothesis, review, "protocol_rule",
                                            "数据不适用 · " + assessment["reason"])
                return None
            hypothesis.update(status="UNVIABLE", failure_reason="数据不适用 · " + assessment["reason"])
            tree["current_hypothesis_id"] = None
            self._save(tree, "DATA_NOT_SUITABLE", hypothesis["hypothesis_id"])
            return None
        self.supervisor.preflight_resources = audit_root
        return bundle["statistics"]

    def _innovation_audit_root(self, hypothesis: dict) -> Path:
        """首次执行和恢复时都定位同一候选的数据快照。"""
        local = hypothesis_directory(self.root, hypothesis["hypothesis_id"]) / "preflight"
        if local.exists() or hypothesis.get("origin") == "FAILURE_DERIVED":
            return local
        manifest = self.root / "resources" / "manifest.json"
        if (manifest.is_file() and read_json(manifest).get("dataset_audit", {}).get("hypothesis_id")
                == hypothesis["hypothesis_id"]):
            return self.root
        return local

    def _prepare_derived_candidate(self, tree: dict, hypothesis: dict) -> None:
        """在创建任何 ExperimentSpec 前正式获取、审核衍生假设的数据集。"""
        if self.claim_contract == CLAIM_MODE_REQUIRED and self.claim_registry is None:
            raise ContractError("REQUIRED 研究缺少冻结 Claim Registry，不能排队衍生假设")
        if self.claim_registry is not None:
            entry = registry_entry(self.claim_registry, hypothesis["hypothesis_id"])
            if entry is None or any(claim.get("legacy_unstructured") for claim in entry.get("claims", [])):
                hypothesis.update(
                    status="BLOCKED_PROTOCOL",
                    failure_reason="衍生假设未在 Claim Registry 中登记结构化科学主张",
                )
                return
        optimization = (load_research_mode(self.root) or {}).get("mode") == SOLUTION_OPTIMIZATION
        trigger_run = hypothesis.get("derived_from", {}).get("run_id")
        trigger = next((item for item in tree["nodes"] if item.get("run_id") == trigger_run), None)
        decision = (trigger or {}).get("research_decision") or {}
        review = decision.get("derivation_review") or hypothesis.get("derivation_review", {})
        selected_source = review.get("selected_dataset_source")
        if ((not optimization and hypothesis.get("novelty_status") not in {"ACCEPTED", "PROVISIONAL"})
                or hypothesis.get("feasibility_status") != "FEASIBLE"
                or not isinstance(selected_source, dict) or selected_source.get("status") != "AVAILABLE"
                or selected_source.get("source_id") is None):
            hypothesis.update(status="INFEASIBLE_RESOURCE", failure_reason="衍生假设来源或前置门禁未通过")
            return
        dataset = hypothesis.get("generated_plan", {}).get("dataset", {})
        if (dataset.get("source") != selected_source.get("url")
                or any(dataset.get(field) != selected_source.get(source_field)
                       for field, source_field in (("revision", "version"), ("license", "license"),
                                                   ("sha256", "sha256"))
                       if selected_source.get(source_field) is not None)):
            hypothesis.update(status="INFEASIBLE_RESOURCE",
                              failure_reason="衍生假设未绑定用户批准的数据源版本")
            return
        parent_id = hypothesis.get("parent_hypothesis_id")
        parent = next((item for item in tree["hypotheses"] if item.get("hypothesis_id") == parent_id), None)
        if parent is None or trigger is None or trigger.get("status") != "VERIFIED":
            hypothesis.update(status="BLOCKED_PROTOCOL", failure_reason="衍生假设父分支或触发 run 无法核验")
            return
        analysis_path = experiment_directory(self.root, self.state, trigger) / "analysis/error_analysis/analysis.json"
        try:
            report = read_json(analysis_path)
            valid_findings = {item["finding_id"] for item in report.get("findings", [])}
            requested = hypothesis.get("derived_from", {}).get("finding_refs", [])
            if (report.get("run_id") != trigger_run or not set(requested) <= valid_findings
                    or report.get("source", {}).get("manifest_sha256") != sha256_file(
                        experiment_directory(self.root, self.state, trigger) / "manifest.json")):
                raise ContractError("触发衍生假设的诊断 finding 不再与已核验 run 匹配")
            if (self.protocol is None or not callable(self.supervisor.analysis_protocol_review)
                    or not callable(self.supervisor.create_analysis_gateway)):
                raise ContractError("衍生假设的数据审计所需协议或 Supervisor 服务不可用")
            from .dataset_audit import prepare_innovation_dataset

            brief = ResearchBrief(self.brief.research_question, self.brief.domain, self.budget,
                                  self.brief.hard_constraints, self.brief.background,
                                  self.brief.dataset_format)
            audit_root = hypothesis_directory(self.root, hypothesis["hypothesis_id"]) / "preflight"
            audit = prepare_innovation_dataset(
                audit_root, hypothesis, self.task, self.state, brief, self.planner, self.protocol,
                self.supervisor.create_analysis_gateway,
                byte_limit=int(float(self.brief.hard_constraints.get("max_dataset_gb", 1)) * 10**9),
                offline=bool(self.brief.hard_constraints.get("offline", False)),
            )
            if audit["audit"]["feasibility"]["verdict"] != "SUITABLE":
                hypothesis.update(status="INFEASIBLE_RESOURCE",
                                  failure_reason="衍生假设数据质量不适用 · " +
                                  audit["audit"]["feasibility"]["reason"])
                return
            manifest_path = audit_root / "resources" / "manifest.json"
            manifest = read_json(manifest_path)
            manifest["dataset_audit"]["preflight_root"] = audit_root.relative_to(self.root).as_posix()
            write_json_atomic(manifest_path, manifest)
            self.supervisor.preflight_resources = audit_root
            hypothesis["dataset_audit_ref"] = {
                "directory": f"{audit_root.relative_to(self.root).as_posix()}/"
                             f"{audit['audit']['directory']}",
                "record_sha256": audit["audit"]["record_sha256"],
                "receipt_sha256": audit["audit"]["artifact_receipt_sha256"],
                "dataset_sha256": audit["resource"]["sha256"],
            }
            hypothesis["status"] = "QUEUED"
            child_directory = hypothesis_directory(self.root, hypothesis["hypothesis_id"])
            child_directory.mkdir(parents=True, exist_ok=True)
            (child_directory / "假设.md").write_text(_render_derived_hypothesis(hypothesis, audit),
                                                         encoding="utf-8")
            if not optimization:
                write_json_atomic(audit_root / "derived_idea.json", {
                    "hypothesis_id": hypothesis["hypothesis_id"],
                    "parent_hypothesis_id": hypothesis["parent_hypothesis_id"],
                    "trigger_run_id": hypothesis["derived_from"]["run_id"],
                    "finding_refs": hypothesis["derived_from"]["finding_refs"],
                    "dataset_source_id": selected_source["source_id"],
                    "dataset_audit": audit["audit"],
                })
            pool_path = self.root / "plan" / "hypothesis_pool.jsonl"
            pool = ([json.loads(line) for line in pool_path.read_text(encoding="utf-8").splitlines()
                     if line.strip()] if pool_path.is_file() else [])
            if not any(item.get("hypothesis_id") == hypothesis["hypothesis_id"] for item in pool):
                pool.append({key: value for key, value in hypothesis.items()
                             if key not in {"node_type", "parent_id", "status", "failure_reason"}})
                write_jsonl_atomic(pool_path, pool)
            self._save(tree, "HYPOTHESIS_DATA_AUDIT_APPROVED", hypothesis["hypothesis_id"])
        except BudgetError as error:
            tree["status"] = "BUDGET_PAUSED"
            tree["current_hypothesis_id"] = None
            tree["termination_reason"] = f"衍生假设筛查预算暂停 · {error}"
            self._save(tree, "PAUSED_BUDGET", hypothesis["hypothesis_id"])
        except DataAnalysisError as error:
            hypothesis.update(status="CANDIDATE", failure_reason=str(error))
            tree["current_hypothesis_id"] = None
            tree["status"] = "COMPONENT_PAUSED"
            tree["termination_reason"] = f"衍生假设数据审核组件暂停 · {error}"
            self._save(tree, "PAUSED_COMPONENT", hypothesis["hypothesis_id"])
        except (ContractError, OSError, PlannerError, ValueError) as error:
            hypothesis.update(status="BLOCKED_PROTOCOL", failure_reason=str(error))

    def _initialize(self, plan: dict) -> dict:
        """按证据、成本及可准备的内置或通用资源筛选候选。"""
        budget = self.budget
        recommendation = read_json(self.root / "plan" / "recommendation.json")
        optimization = (load_research_mode(self.root) or {}).get("mode") == SOLUTION_OPTIMIZATION
        hypotheses = []
        remaining_wall_minutes = remaining_seconds(self.state, self.task) / 60
        remaining_api_usd = self._remaining_api_usd()
        for spec in plan["hypotheses"]:
            validate_artifact("hypothesis", spec)
            entry = self._entry(spec)
            cost = spec["expected_cost"]
            max_dataset_bytes = float(self.brief.hard_constraints.get("max_dataset_gb", 1)) * 1e9
            resource_limits = []
            if cost["wall_minutes"] > remaining_wall_minutes:
                resource_limits.append(
                    f"预计耗时 {cost['wall_minutes']:g} 分钟，剩余时间 {remaining_wall_minutes:g} 分钟"
                )
            if cost["api_cost_usd"] > remaining_api_usd:
                resource_limits.append(
                    f"预计 API 费用 {cost['api_cost_usd']:g} 美元，剩余 API 预算 {remaining_api_usd:g} 美元"
                )
            if entry and max_dataset_bytes < entry.get("dataset_bytes", 1):
                resource_limits.append(
                    f"数据集至少需要 {entry.get('dataset_bytes', 0)} 字节，容量上限 {max_dataset_bytes:g} 字节"
                )
            viable = bool(
                entry and (optimization or spec["related_evidence_ids"])
                and entry["dataset_ref"] in spec["dataset_candidates"]
                and entry["baseline_ref"] in spec["baseline_candidates"]
                and set(entry["method_refs"]) & set(spec["method_candidates"])
                and set(entry["metrics"]) & set(spec["metric_candidates"])
            )
            hypothesis = {**spec, "node_type": "HYPOTHESIS", "parent_id": plan["research_id"],
                          "status": "UNVIABLE" if not viable else "INFEASIBLE_RESOURCE" if resource_limits else "QUEUED"}
            if viable and resource_limits:
                hypothesis["failure_reason"] = "资源预估超过任务边界 · " + "；".join(resource_limits)
            elif not viable:
                hypothesis["failure_reason"] = ("缺少可调度的实验能力、数据、指标或对照"
                                                if optimization else
                                                "缺少可调度的已登记实验能力、数据、指标或关联证据")
            hypotheses.append(hypothesis)
        hypotheses.sort(key=lambda h: (
            h["hypothesis_id"] != recommendation["recommended_hypothesis_id"],
            -h["feasibility"]["score"], -h["performance_value" if optimization else "discovery_value"]["score"],
            -h["discovery_value" if optimization else "performance_value"]["score"],
            h["expected_cost"]["wall_minutes"], h["hypothesis_id"],
        ))
        tree = {
            "schema_version": 1, "research_id": plan["research_id"], "research_question": plan["research_question"],
            "status": "RESEARCHING", "current_hypothesis_id": None, "hypotheses": hypotheses,
            "protocol_revision_state": self.protocol_revision_state,
            "nodes": [{"node_type": "RESEARCH_ROOT", "node_id": plan["research_id"]}],
            "budget": {"cells_used": 0, "limits": budget}, "events": [],
        }
        self._save(tree, "RESEARCH_INITIALIZED", plan["research_id"])
        return tree

    def _required_claim_entry(self, hypothesis: dict, boundary: str) -> dict | None:
        """按当前 Claim Contract 取得边界所需的 Registry 条目；REQUIRED 缺失即阻断。"""
        if self.claim_contract == CLAIM_MODE_NOT_APPLICABLE:
            return None
        if self.claim_contract == CLAIM_MODE_REQUIRED:
            if self.claim_registry is None:
                raise ContractError(f"{boundary}: REQUIRED 研究缺少冻结 Claim Registry")
            entry = registry_entry(self.claim_registry, hypothesis["hypothesis_id"])
            if entry is None:
                raise ContractError(
                    f"{boundary}: REQUIRED 研究缺少 {hypothesis['hypothesis_id']} 的 Claim 条目")
            if any(claim.get("legacy_unstructured") for claim in entry.get("claims", [])):
                raise ContractError(
                    f"{boundary}: REQUIRED 研究不能使用 {hypothesis['hypothesis_id']} 的 LEGACY Claim")
            return entry
        if self.claim_contract == CLAIM_MODE_LEGACY:
            return (registry_entry(self.claim_registry, hypothesis["hypothesis_id"])
                    if self.claim_registry is not None else None)
        raise ContractError(f"{boundary}: 未解析的 Claim Contract · {self.claim_contract!r}")

    def _reserve(self, tree: dict, hypothesis: dict, kind: str, previous: dict | None) -> dict | None:
        """验证 Pilot 或确认实验，原子预留配对训练单元。"""
        claim_entry = self._required_claim_entry(hypothesis, "协议预留")
        scientific = None
        if ref := hypothesis.get("scientific_protocol_ref"):
            if not self.protocol:
                raise ContractError("新研究需要独立科学审核")
            scientific = load_review(self.root, hypothesis["hypothesis_id"], ref, tree["research_id"])
        audit_statistics = None
        review = hypothesis.get("protocol_review") or {}
        human_review = self._human_revision_context(hypothesis)
        revision = review.get("human_revision") or {}
        revised_draft = revision.get("experiment_draft")
        metric_revision = previous.get("metric_revision_approved") if previous and kind == "PILOT" else None
        if (kind == "PILOT" and self.protocol and not hypothesis.get("evaluation_review")
                and (load_research_mode(self.root) or {}).get("mode") == INNOVATION):
            audit_statistics = self._ensure_innovation_audit(tree, hypothesis)
            if audit_statistics is None:
                return None
        if (self.protocol and not hypothesis.get("evaluation_review")
                and not self._review_evaluation(tree, hypothesis, audit_statistics=audit_statistics)):
            return None
        limits = tree["budget"]
        remaining_cells = self.budget.get("max_experiment_cells", 24) - limits["cells_used"]
        minimum_cells = 6 if kind == "CONFIRMATION" else 2
        if remaining_seconds(self.state, self.task) < 5:
            self._mark_resource_infeasible(tree, hypothesis, "剩余时间不足以运行下一个配对实验")
            tree.update(status="BUDGET_PAUSED", termination_reason="剩余时间不足以运行下一个配对实验")
            self._save(tree, "PAUSED_BUDGET", hypothesis["hypothesis_id"])
            return None
        if remaining_cells < minimum_cells:
            hypothesis["required_cells"] = minimum_cells
            self._mark_resource_infeasible(
                tree, hypothesis, f"该阶段至少需要 {minimum_cells} 个实验单元，剩余 {remaining_cells} 个"
            )
            tree.update(status="BUDGET_PAUSED", termination_reason="实验单元预算不足以预留下一阶段")
            self._save(tree, "PAUSED_BUDGET", hypothesis["hypothesis_id"])
            return None
        experiment_id = (revised_draft["experiment_id"] if revised_draft is not None
                         else f"EXP{len(tree['nodes']):03d}-{hypothesis['hypothesis_id']}")
        available = {**self.budget, "remaining_experiment_cells": remaining_cells,
                     "remaining_wall_seconds": int(remaining_seconds(self.state, self.task))}
        brief = ResearchBrief(self.brief.research_question, self.brief.domain,
                              available, self.brief.hard_constraints, self.brief.background)
        observed = [node for node in tree["nodes"] if node.get("hypothesis_id") == hypothesis["hypothesis_id"]
                    and (node.get("result_visibility") or node.get("assessment"))]
        raw_request = (previous and (previous.get("amendment_request")
                                     or (previous.get("assessment") or {}).get("protocol_change_request")))
        exploration_plan = (previous or {}).get("research_decision", {}).get("exploration") \
            if previous else None
        if isinstance(exploration_plan, dict) and not raw_request:
            raw_request = (exploration_plan.get("action") or {}).get("protocol_change_request")
        request = None
        if self.protocol and raw_request and revised_draft is None:
            try:
                if raw_request.get("request_count"):
                    request = normalize_change_request(
                        raw_request, raw_request.get("requested_by", "worker"),
                        previous["spec"].get("protocol_binding", {}).get("version", 0),
                    ) | {key: raw_request[key] for key in ("before_value", "fingerprint", "request_count")
                         if key in raw_request}
                else:
                    request = self._record_amendment(
                        tree, hypothesis, raw_request, previous["spec"],
                        previous["spec"].get("protocol_binding", {}).get("version", 0),
                    )
            except (ContractError, TypeError, ValueError) as exc:
                self._mark_protocol_blocked(tree, hypothesis, {
                    "reason": f"协议变更请求已拒绝 · {exc}", "verdict": "NEEDS_REVISION",
                })
                return None
            if request["field_path"].split(".", 1)[0] in {"generated_plan", "dataset_candidates",
                                                          "metric_candidates"}:
                if observed:
                    self._mark_protocol_blocked(tree, hypothesis, {
                        "reason": "结果可见后申请更改数据或评价规范，待人工审核",
                        "verdict": "HUMAN_REVIEW_REQUIRED",
                    })
                    return None
                evaluation_feedback = {
                    "verdict": "NEEDS_REVISION", "reason": request["reason"],
                    "issues": [issue(request["field_path"], request["reason"],
                                     f"按申请值修订为 {request['proposed_value']!r}")],
                    "request": request,
                }
                if not self._review_evaluation(tree, hypothesis, evaluation_feedback):
                    return None
        entry = self._entry(hypothesis)
        if entry is None:
            raise PlannerError("当前假设的实验任务已不在登记表中")
        evidence = self._benchmark_evidence(hypothesis)
        feedback = (self._resume_experiment_feedback(hypothesis, kind)
                    if self.protocol and not request and revised_draft is None else None)
        review_previous = previous
        mode = load_research_mode(self.root)
        dataset_audit = None
        intervention_preflights = {}
        if kind == "PILOT" and mode and mode["mode"] == INNOVATION:
            preflight_root = self._innovation_audit_root(hypothesis)
            try:
                verified_audit = load_innovation_dataset_audit(
                    self.root, hypothesis, require_suitable=True, preflight_root=preflight_root,
                )
            except (DataAnalysisError, OSError, ValueError) as error:
                reason = f"Pilot 数据审核仍未通过 · {error}"
                if human_review:
                    self._reject_human_revision(tree, hypothesis, review, "protocol_rule", reason)
                else:
                    self._mark_protocol_blocked(tree, hypothesis, {"verdict": "NEEDS_REVISION", "reason": reason})
                return None
            if hasattr(self.supervisor, "preflight_resources"):
                self.supervisor.preflight_resources = preflight_root
            dataset_audit = {
                "statistics": verified_audit["statistics"],
                "feasibility": verified_audit["audit"]["feasibility"],
                "source": {key: verified_audit["resource"].get(key) for key in
                           ("source", "revision", "license", "bytes", "sha256")},
            }
        if self.state.get("scientific_protocol_version") or hypothesis.get("scientific_protocol_ref"):
            ref = hypothesis.get("scientific_protocol_ref")
            if not self.protocol:
                raise ContractError("新研究需要独立科学审核")
            if scientific is None or (hypothesis.get("origin") == "FAILURE_DERIVED" and (
                    not ref or not ref["path"].startswith(hypothesis["hypothesis_id"] + "/"))):
                try:
                    scientific_evidence, missing_evidence = self._scientific_evidence(hypothesis)
                    record = self.protocol.scientific(
                        self.planner, self.brief, _hypothesis_for_planner(hypothesis),
                        scientific_evidence, [self._entry(hypothesis)],
                        dataset_audit=dataset_audit,
                        missing_evidence_ids=missing_evidence,
                    )
                except DesignPending as exc:
                    record = dict(exc.review or {})
                    if not record and exc.path and (self.root / exc.path).is_file():
                        record = read_json(self.root / exc.path)
                    self._mark_protocol_blocked(tree, hypothesis, {
                        "verdict": "HUMAN_REVIEW_REQUIRED",
                        "reason": f"{exc.code} · {exc} · {exc.path}",
                        "kind": "scientific",
                        "path": exc.path,
                        "version": record.get("version"),
                        "issues": list(record.get("issues") or []),
                        "execution_assessment": record.get("execution_assessment"),
                        "needs_manual_resolution": True,
                    })
                    return None
                ref = hypothesis["scientific_protocol_ref"] = science_reference(record)
            if scientific is None or (ref and scientific.get("path") != ref["path"]):
                scientific = load_review(self.root, hypothesis["hypothesis_id"], ref, tree["research_id"])
        comparison_pilot = None
        if mode and mode["mode"] == SOLUTION_OPTIMIZATION and kind == "PILOT":
            keys = ("dataset_ref", "split_ref", "baseline_ref", "evaluator_ref")
            comparison_pilot = next((node["spec"] for node in tree["nodes"]
                                     if node.get("status") == "VERIFIED"
                                     and node["spec"]["experiment_kind"] == "PILOT"
                                     and all(node["spec"].get(key) == entry[key] for key in keys)), None)
        while True:
            options = {"previous_assessment": previous and previous.get("assessment"),
                       "benchmark_evidence": evidence, "dataset_audit": dataset_audit}
            if scientific:
                options["scientific_review"] = scientific
            if comparison_pilot is not None:
                options["comparison_pilot"] = comparison_pilot
            revision_responses = []
            user_spec_path = self.root / "plan" / "user_experiment_spec.json"
            if user_spec_path.is_file():
                options["user_experiment_spec"] = read_json(user_spec_path)
            if self.protocol and (feedback or request):
                options["revision_responses"] = revision_responses
                compact_feedback = _compact_protocol_feedback(feedback)
                options["protocol_feedback"] = compact_feedback or ({
                    "change_request": request,
                    **({"worker_request": request} if request["requested_by"] == "worker" else {}),
                } if request else {})
            try:
                if revised_draft is not None:
                    if (revised_draft["experiment_kind"] != kind
                            or digest(revised_draft) != revision["experiment_draft_sha256"]):
                        raise ContractError("待复审的实验草案摘要或阶段与检查点不一致")
                    spec = copy.deepcopy(revised_draft)
                elif metric_revision:
                    spec = {key: value for key, value in copy.deepcopy(previous["spec"]).items()
                            if key not in {"protocol_binding", "metric_definition_hashes", "metric_bindings"}}
                    spec.update(experiment_id=experiment_id, generated_plan=hypothesis["generated_plan"])
                else:
                    spec = self.planner.design_pilot(brief, _hypothesis_for_planner(hypothesis),
                                                     tree["research_id"], [entry], experiment_id,
                                                     kind, previous and previous.get("spec"), **options)
                    # 草案不能继承上一轮的批准凭证。当前凭证只由本轮审核生成。
                    spec = {key: value for key, value in spec.items() if key != "protocol_binding"}
                    if "statistical_plan" not in spec:
                        prior_plan = previous["spec"].get("statistical_plan") if previous else None
                        spec["statistical_plan"] = prior_plan or default_statistical_plan(spec)
                    if feedback and feedback.get("simplification"):
                        base = {key: value for key, value in feedback["draft"].items() if key != "protocol_binding"}
                        spec = {**base, "experimental_procedure": spec.get("experimental_procedure")}
                        validate_artifact("experiment", spec, source="简化后的 Pilot 协议")
            except (PlannerError, ContractError) as exc:
                if revised_draft is not None:
                    self._reject_human_revision(tree, hypothesis, review, "protocol_rule", str(exc))
                    return None
                if not self.protocol:
                    raise
                if feedback and feedback.get("simplification"):
                    self._mark_protocol_blocked(tree, hypothesis, {
                        **feedback, "reason": f"简化修复未生成合规草案 · {exc}", "needs_manual_resolution": True,
                    })
                    return None
                if request:
                    self._mark_protocol_blocked(tree, hypothesis, {
                        "verdict": "NEEDS_REVISION", "reason": f"Planner 无法落实协议变更请求 · {exc}",
                    })
                    return None
                field_path = getattr(exc, "field_path", None) or "experiment"
                prior = feedback or {}
                review = {**{key: prior[key] for key in ("draft", "path", "version") if key in prior},
                          "kind": "experiment", "verdict": "NEEDS_REVISION", "reason": str(exc),
                          "issues": [{"field": field_path, "reason": str(exc),
                                      "action": "按反馈修订实验协议"}]}
                feedback = self._revision_feedback(tree, hypothesis, review)
                if feedback is None and kind == "PILOT":
                    feedback = self._simplification_feedback(tree, hypothesis, review)
                if feedback is None:
                    self._mark_protocol_blocked(tree, hypothesis, {
                        **review, "needs_manual_resolution": True,
                        "reason": f"Planner 无法生成合规草案，实验协议修订次数已用尽 · {exc}",
                    })
                    return None
                continue
            if scientific:
                spec["scientific_protocol_ref"] = science_reference(scientific)
            if lifecycle_metrics(spec):
                try:
                    required_observations(spec)
                    spec["metric_definition_hashes"] = {
                        name: digest(row) for name, row in approved_definitions(spec).items()
                    }
                    if kind == "CONFIRMATION":
                        pilot_bindings = (previous or {}).get("result", {}).get("metric_bindings", {})
                        spec["metric_bindings"] = pilot_bindings
                        require_confirmation_metrics(spec, pilot_bindings)
                except (ContractError, OSError, ValueError) as exc:
                    if revised_draft is not None:
                        self._reject_human_revision(tree, hypothesis, review, "platform_capability", str(exc))
                        return None
                    self._mark_protocol_blocked(tree, hypothesis, {
                        "verdict": "NEEDS_REVISION", "reason": str(exc), "needs_manual_resolution": True,
                    })
                    return None
            if not self.protocol:
                cells = self._validate_spec(spec, hypothesis, previous)
                compilation = compile_protocol(
                    spec, hypothesis, spec.get("metric_directions", {}),
                    claim_entry=claim_entry,
                )
                structural_problems = [(item["field"], item["reason"])
                                       for item in protocol_issues(compilation)]
                if structural_problems:
                    field, reason = structural_problems[0]
                    raise PlannerError(reason, field)
                break
            problems = []
            cells = 0
            try:
                cells = self._validate_spec(spec, hypothesis, previous)
            except (ValueError, KeyError, PlannerError) as exc:
                field = getattr(exc, "field_path", None) or "experiment"
                finding = issue(field, str(exc), "按已登记能力和已审科学设计修订执行清单")
                if field not in {"hypothesis_id", "dataset_ref", "generated_plan"}:
                    finding["category"] = "execution_finding"
                problems.append(finding)
            if (not problems and (cells > remaining_cells
                                  or spec["resource_budget"]["max_wall_seconds"]
                                  > remaining_seconds(self.state, self.task))):
                limits = []
                if cells > remaining_cells:
                    hypothesis["required_cells"] = cells
                    limits.append(f"需要 {cells} 个实验单元，剩余 {remaining_cells} 个")
                if spec["resource_budget"]["max_wall_seconds"] > remaining_seconds(self.state, self.task):
                    hypothesis["required_seconds"] = spec["resource_budget"]["max_wall_seconds"]
                    limits.append(
                        f"预计需要 {spec['resource_budget']['max_wall_seconds']} 秒，"
                        f"剩余 {int(remaining_seconds(self.state, self.task))} 秒"
                    )
                self._mark_resource_infeasible(tree, hypothesis, "；".join(limits))
                return None
            binding = hypothesis["evaluation_review"]
            evaluation = read_json(self.root / binding["path"])
            if digest(evaluation) != binding["sha256"]:
                raise ContractError("已审核的评价规范已更改")
            if request and previous:
                review_previous = {**previous, "amendment_request": request}
            intervention_check = None
            if not problems and dataset_audit and spec.get("generated_plan", {}).get("data_interventions"):
                check_key = (tuple(spec["seeds"]), spec.get("pilot_sample_fraction"))
                try:
                    if check_key not in intervention_preflights:
                        intervention_preflights[check_key] = preflight_interventions(preflight_root, spec)
                    intervention_check = intervention_preflights[check_key]
                except (OSError, ValueError) as exc:
                    problems.append(issue("generated_plan.data_interventions", str(exc),
                                          "检查冻结数据是否能执行已登记的干预条件"))
            feedback = self.protocol.experiment(spec, hypothesis, evaluation, evidence, problems,
                                                review_previous, observed, intervention_check=intervention_check,
                                                planner_reply=revision_responses, human_review=human_review)
            if feedback["verdict"] == "APPROVED":
                spec["protocol_binding"] = self.protocol.bind(self.protocol.charter(), evaluation, feedback)
                break
            if revised_draft is not None:
                capability = next((item for item in feedback["issues"] if item["category"] == "platform_capability"), None)
                if feedback["rule_issues"] or capability:
                    problem = capability or feedback["rule_issues"][0]
                    self._reject_human_revision(tree, hypothesis, review,
                                                "platform_capability" if capability else "protocol_rule",
                                                f"{problem['field']} · {problem['reason']}")
                else:
                    self._mark_protocol_blocked(tree, hypothesis, {**feedback, "needs_manual_resolution": True})
                return None
            if feedback["verdict"] == "HUMAN_REVIEW_REQUIRED":
                self._mark_protocol_blocked(tree, hypothesis, {
                    **feedback, "needs_manual_resolution": bool(options.get("protocol_feedback", {}).get("simplification")),
                })
                return None
            if request:
                revisions = int(request.get("review_revisions", 0))
                if revisions >= MAX_PROTOCOL_REVISIONS:
                    self._mark_protocol_blocked(tree, hypothesis, {
                        "verdict": "NEEDS_REVISION",
                        "reason": f"协议变更 {request['field_path']} 经 {MAX_PROTOCOL_REVISIONS} 次修订仍未通过审核",
                    })
                    return None
                revised_value = field_value(spec, request["field_path"])
                if revised_value != request["proposed_value"]:
                    try:
                        request = self._record_amendment(
                            tree, hypothesis,
                            {**request, "proposed_value": revised_value, "value_is_exact": True,
                             "reason": feedback.get("reason", request["reason"])}, previous["spec"],
                            previous["spec"].get("protocol_binding", {}).get("version", 0),
                        )
                    except (ContractError, TypeError, ValueError) as exc:
                        self._mark_protocol_blocked(tree, hypothesis, {
                            "verdict": "NEEDS_REVISION", "reason": f"协议变更请求已拒绝 · {exc}",
                        })
                        return None
                request = {**request, "review_revisions": revisions + 1}
                continue
            latest_review = feedback
            structural = unsupported_operations(latest_review.get("draft") or {},
                                                latest_review.get("issues") or [], hypothesis)
            if structural:
                # 修订通道无法表达的结构修改不再消耗审稿轮次，直接保留草案交人工裁定。
                self._save(tree, "PROTOCOL_STRUCTURAL_ESCALATED", hypothesis["hypothesis_id"],
                           details={"unsupported": structural})
                self._mark_protocol_blocked(tree, hypothesis, {
                    **latest_review, "verdict": "HUMAN_REVIEW_REQUIRED", "needs_manual_resolution": True,
                    "reason": escalation_reason(structural),
                })
                return None
            if options.get("protocol_feedback", {}).get("simplification"):
                self._mark_protocol_blocked(tree, hypothesis, {**feedback, "needs_manual_resolution": True})
                return None
            dispute = self._revision_claim_dispute(tree, hypothesis, latest_review, spec, revision_responses)
            if dispute is not None:
                if dispute["escalate"]:
                    self._mark_protocol_blocked(tree, hypothesis, {
                        **latest_review, "needs_manual_resolution": True,
                        "reason": "协议分歧需人工裁定 · " + dispute["reason"],
                    })
                    return None
                # 声明与草案不一致时先做一次字段级修复，不消耗审稿轮次。
                feedback = {**latest_review, "unchanged_fields": dispute["fields"],
                            "claim_dispute": dispute["reason"]}
                continue
            feedback = self._revision_feedback(tree, hypothesis, latest_review)
            if feedback is None and kind == "PILOT":
                feedback = self._simplification_feedback(tree, hypothesis, latest_review)
            if feedback is None:
                self._mark_protocol_blocked(tree, hypothesis, {
                    **latest_review, "reason": f"未解决的问题已达自动修订上限 · {latest_review['reason']}",
                    "needs_manual_resolution": True,
                })
                return None
        if (cells > remaining_cells
                or spec["resource_budget"]["max_wall_seconds"] > remaining_seconds(self.state, self.task)):
            limits = []
            if cells > remaining_cells:
                hypothesis["required_cells"] = cells
                limits.append(f"需要 {cells} 个实验单元，剩余 {remaining_cells} 个")
            if spec["resource_budget"]["max_wall_seconds"] > remaining_seconds(self.state, self.task):
                hypothesis["required_seconds"] = spec["resource_budget"]["max_wall_seconds"]
                limits.append(f"预计需要 {spec['resource_budget']['max_wall_seconds']} 秒，"
                              f"剩余 {int(remaining_seconds(self.state, self.task))} 秒")
            self._mark_resource_infeasible(tree, hypothesis, "；".join(limits))
            return None
        if mode and mode["mode"] == SOLUTION_OPTIMIZATION and kind == "PILOT":
            ranked = optimization_candidates(tree)
            if ranked:
                confirm_cells, confirm_seconds = self._confirmation_allowance(ranked[0]["spec"])
                required_cells = confirm_cells + cells
                required_seconds = confirm_seconds + spec["resource_budget"]["max_wall_seconds"]
                if required_cells > remaining_cells or required_seconds > remaining_seconds(self.state, self.task):
                    hypothesis.update(required_cells=required_cells, required_seconds=required_seconds)
                    self._mark_resource_infeasible(tree, hypothesis, "保留独立确认的实验单元与时间")
                    return None
        limits["cells_used"] += cells
        node = {
            "node_type": "EXPERIMENT", "node_id": experiment_id,
            "parent_id": previous["node_id"] if previous else hypothesis["hypothesis_id"],
            "hypothesis_id": hypothesis["hypothesis_id"], "status": "PLANNED",
            "run_id": f"{tree['research_id']}-{experiment_id}-R01", "spec": spec,
        }
        if exploration_plan:
            node["exploration_plan"] = exploration_plan
        if kind == "CONFIRMATION":
            node["pilot_run_id"] = previous.get("pilot_run_id", previous["run_id"])
        if metric_revision:
            node["metric_revision_source_run_id"] = previous["run_id"]
        tree["nodes"].append(node)
        hypothesis.pop("protocol_review", None)
        self._save(tree, "EXPERIMENT_RESERVED", experiment_id)
        return node

    def _resume_experiment_feedback(self, hypothesis: dict, kind: str) -> dict | None:
        """人工复核后沿用对应阶段的最后草案与阻断项，仍走全量审核。"""
        review = hypothesis.get("protocol_review", {})
        relative = review.get("path")
        if not review.get("resume_requested"):
            return None
        if not relative:
            return None
        folder = hypothesis_directory(self.root, hypothesis["hypothesis_id"]) / "protocols"
        path = (self.root / relative).resolve()
        if path.parent != folder.resolve() or not path.name.startswith("experiment-v") or path.suffix != ".json":
            return None
        record = read_json(path)
        if (record.get("kind") != "experiment" or record.get("draft", {}).get("experiment_kind") != kind
                or record["draft"].get("hypothesis_id") != hypothesis["hypothesis_id"]):
            return None
        if digest(record["draft"]) != record.get("draft_sha256"):
            raise ContractError("待复核协议草案的摘要不匹配")
        return {**record, "reason": review["reason"], "issues": review.get("issues") or record["issues"]}

    def _review_evaluation(self, tree: dict, hypothesis: dict, request: dict | None = None, *,
                           audit_statistics: dict | None = None) -> bool:
        """先审评价能力与适用性，再按字段位置限制协议生成阶段的修订。"""
        entry = self._entry(hypothesis)
        if entry is None:
            self._mark_protocol_blocked(tree, hypothesis, {
                "verdict": "NEEDS_REVISION", "reason": "当前假设没有可审核的已登记或通用实验能力",
            })
            return False
        evidence = self._benchmark_evidence(hypothesis)
        reply = None
        checkpoint = hypothesis.get("protocol_review") or {}
        human_review = self._human_revision_context(hypothesis)
        if request and hypothesis["candidate_experiment_id"] == GENERATED:
            original = _hypothesis_for_planner(hypothesis)
            try:
                revised = self.planner.revise_evaluation(original, request, self.brief)
            except (PlannerError, ContractError, ValueError) as exc:
                self._mark_protocol_blocked(tree, hypothesis, {
                    **request, "kind": "evaluation", "verdict": "NEEDS_REVISION", "reason": str(exc),
                    "needs_manual_resolution": bool(human_review),
                })
                return False
            reply = revised.pop("review_reply", None)
            hypothesis.update(revised)
            self._save(tree, "EVALUATION_REVISED", hypothesis["hypothesis_id"])
            entry = self._entry(hypothesis)
            if entry is None:
                self._mark_protocol_blocked(tree, hypothesis, {"verdict": "NEEDS_REVISION", "reason": "修订后的实验资源不可用"})
                return False
        review = self.protocol.evaluation(hypothesis, entry, evidence, self.supervisor.evaluators,
                                          previous_reply=reply, audit_statistics=audit_statistics, human_review=human_review)
        while (not human_review and review["verdict"] == "NEEDS_REVISION"
               and hypothesis["candidate_experiment_id"] == GENERATED):
            feedback = self._revision_feedback(tree, hypothesis, review)
            if feedback is None:
                review = {**review, "needs_manual_resolution": True}
                break
            original = _hypothesis_for_planner(hypothesis)
            try:
                revised = self.planner.revise_evaluation(original, feedback, self.brief)
            except (PlannerError, ContractError, ValueError) as exc:
                review = {**review, "reason": str(exc), "issues": feedback.get("issues", review["issues"])}
                if request:
                    break
                continue
            reply = revised.pop("review_reply", None)
            hypothesis.update(revised)
            self._save(tree, "EVALUATION_REVISED", hypothesis["hypothesis_id"])
            entry = self._entry(hypothesis)
            if entry is None:
                review = {"verdict": "NEEDS_REVISION",
                          "reason": "修订后的假设没有可审核的已登记或通用实验能力",
                          "issues": []}
                break
            review = self.protocol.evaluation(hypothesis, entry, evidence, self.supervisor.evaluators,
                                          previous_reply=reply, audit_statistics=audit_statistics, human_review=human_review)
        if review["verdict"] == "APPROVED":
            hypothesis["evaluation_review"] = {"path": review["path"], "sha256": digest(review)}
            self._save(tree, "EVALUATION_APPROVED", hypothesis["hypothesis_id"])
            return True
        if human_review:
            capability = next((item for item in review["issues"] if item["category"] == "platform_capability"), None)
            if review["rule_issues"] or capability:
                problem = capability or review["rule_issues"][0]
                self._reject_human_revision(tree, hypothesis, checkpoint,
                                            "platform_capability" if capability else "protocol_rule",
                                            f"{problem['field']} · {problem['reason']}")
                return False
            if draft := checkpoint["human_revision"]["experiment_draft"]:
                review = {**review, "experiment_checkpoint": draft,
                          "experiment_review_path": checkpoint.get("experiment_review_path") or review["path"]}
            review = {**review, "needs_manual_resolution": True}
        self._mark_protocol_blocked(tree, hypothesis, review)
        return False

    @staticmethod
    def _requires_protocol_review(hypothesis: dict) -> bool:
        """生成下一份人工复核名单时，也识别旧检查点中退修已耗尽的评价协议。"""
        review = hypothesis.get("protocol_review") or {}
        if review.get("failure_category") and not review.get("clarifications"):
            return False
        if review.get("needs_manual_resolution"):
            return True
        path = review.get("path")
        return bool(review.get("exhausted_issue_ids") and path
                    and Path(path).name.startswith("evaluation-v"))

    def _mark_protocol_blocked(self, tree: dict, hypothesis: dict, review: dict) -> None:
        """暂缓当前假设并保留退修理由，让其他可执行候选继续。"""
        return_status = "PROMISING" if hypothesis["status"] == "PROMISING" else "QUEUED"
        attempts = self.protocol_revision_state.get(hypothesis["hypothesis_id"], {})
        attempts_by_issue = {item["issue_id"]: attempts.get(key, 0)
                             for key, item in self._revision_issues(review).items()}
        hypothesis.update(status="BLOCKED_PROTOCOL", protocol_review={
            "reason": review["reason"], "verdict": review["verdict"], "path": review.get("path"),
            "return_status": return_status,
            "kind": review.get("kind", "experiment"),
            "needs_manual_resolution": bool(review.get("needs_manual_resolution") or review.get("verdict") == "HUMAN_REVIEW_REQUIRED"),
            "issues": review.get("issues", []),
            "blocking_issue_ids": list(attempts_by_issue),
            "attempts_by_issue": attempts_by_issue,
            "exhausted_issue_ids": [key for key, count in attempts_by_issue.items() if count >= MAX_PROTOCOL_REVISIONS],
            "last_review_version": review.get("version"),
            **({key: review[key] for key in ("experiment_checkpoint", "experiment_review_path",
                                              "execution_assessment")
               if review.get(key) is not None}),
        })
        tree["current_hypothesis_id"] = None
        self._save(tree, "PROTOCOL_BLOCKED", hypothesis["hypothesis_id"])

    def _mark_resource_infeasible(self, tree: dict, hypothesis: dict, reason: str) -> None:
        """将预算不可行记录为假设方向的终止条件，而不反驳科学主张。"""
        resume_status = "PROMISING" if hypothesis["status"] == "PROMISING" else "QUEUED"
        hypothesis.update(status="INFEASIBLE_RESOURCE", failure_reason="资源约束 · " + reason,
                          resource_return_status=resume_status)
        tree["current_hypothesis_id"] = None
        self._save(tree, "RESOURCE_INFEASIBLE", hypothesis["hypothesis_id"])

    def _remaining_api_usd(self) -> float:
        """读取 LIT、PLAN 和 EXP 共用账本中的费用余额。"""
        limit = float(self.budget.get("max_cost_usd", 0))
        path = self.root / "research" / "llm_budget.json"
        if not path.is_file():
            return limit
        spent = float(read_json(path).get("cost_usd", 0))
        return max(0.0, limit - spent)

    def _hypothesis_resource_limit(self, hypothesis: dict) -> str | None:
        """调度前按当前剩余时间、API 费用和数据容量复核分支。"""
        reasons = []
        expected = hypothesis["expected_cost"]
        wall_minutes = remaining_seconds(self.state, self.task) / 60
        api_usd = self._remaining_api_usd()
        if expected["wall_minutes"] > wall_minutes:
            reasons.append(f"预计耗时 {expected['wall_minutes']:g} 分钟，剩余 {wall_minutes:g} 分钟")
        if expected["api_cost_usd"] > api_usd:
            reasons.append(f"预计 API 费用 {expected['api_cost_usd']:g} 美元，剩余 {api_usd:g} 美元")
        entry = self._entry(hypothesis)
        maximum = float(self.brief.hard_constraints.get("max_dataset_gb", 1)) * 1e9
        if entry and entry.get("dataset_bytes", 1) > maximum:
            reasons.append(f"数据集容量要求 {entry['dataset_bytes']} 字节，当前上限 {maximum:g} 字节")
        return "；".join(reasons) if reasons else None

    @staticmethod
    def _only_condition_limited(tree: dict) -> bool:
        """确认候选终止原因都属于资源或调用边界。"""
        statuses = {item["status"] for item in tree["hypotheses"]}
        limited = {"INFEASIBLE_RESOURCE", "FAILED_CONDITIONS", "UNVIABLE", "CONTRADICTED"}
        return bool(statuses) and statuses <= limited and bool(
            statuses & {"INFEASIBLE_RESOURCE", "FAILED_CONDITIONS", "UNVIABLE"}
        )

    @staticmethod
    def _only_budget_limited(tree: dict) -> bool:
        """区分可随用户追加预算恢复的时间、费用和实验单元不足。"""
        hypotheses = tree.get("hypotheses", [])
        return any(item.get("status") == "INFEASIBLE_RESOURCE"
                   and _budget_limited_hypothesis(item)
                   for item in hypotheses)

    @staticmethod
    def _revision_issues(review: dict) -> dict[str, dict]:
        """区分审核阶段；同一阶段按问题标识定位退修。"""
        kind = review.get("kind", "experiment")
        stage = review.get("draft", {}).get("experiment_kind", "")
        scope = f"{kind}:{stage}" if kind == "experiment" and stage else kind
        issues = (identify_issue(item) for item in review.get("issues", []))
        return {f"{scope}:{item['issue_id']}": item for item in issues}

    def _revision_claim_dispute(self, tree: dict, hypothesis: dict, review: dict,
                                spec: dict, replies: list[dict]) -> dict | None:
        """核对本轮退修声明是否落实到草案，避免原样草案反复送审。

        None 表示声明与草案一致或无需判断；escalate=False 表示先给一次字段级修复；
        escalate=True 表示不再消耗审稿轮次，把分歧与草案交给研究者裁定。
        """
        draft = review.get("draft")
        if not isinstance(draft, dict) or not replies:
            return None
        by_issue = {row.get("issue_id"): row for row in replies
                    if isinstance(row, dict) and isinstance(row.get("issue_id"), str)}
        if not by_issue:
            return None
        stage = draft.get("experiment_kind") or review.get("kind", "experiment")
        state = self.protocol_revision_state.setdefault(hypothesis["hypothesis_id"], {})
        rejected, unchanged = [], []
        for item in self._revision_issues(review).values():
            reply = by_issue.get(item["issue_id"])
            if reply is None:
                continue
            if reply.get("decision") not in {"adopt", "reject"}:
                continue
            field = item["field"].removeprefix("draft.")
            if field_value(draft, field) != field_value(spec, field):
                continue
            if reply.get("decision") == "reject":
                rejected.append((item, reply))
            else:
                unchanged.append(field)
        if rejected:
            detail = "；".join(f"{item['issue_id']}（{item['field']}）：{str(reply.get('reason', ''))[:300]}"
                               for item, reply in rejected)
            self._save(tree, "PROTOCOL_CLAIM_DISPUTED", hypothesis["hypothesis_id"], details={
                "rejected_issue_ids": [item["issue_id"] for item, _ in rejected], "reason": detail})
            return {"escalate": True, "reason": "Planner 拒绝阻断性审稿意见 · " + detail}
        if not unchanged:
            return None
        fields = sorted(set(unchanged))
        key = f"claims:{stage}"
        if state.get(key, 0) >= 1:
            return {"escalate": True,
                    "reason": "Planner 再次声明已采纳，但以下字段仍未变化 · " + "、".join(fields)}
        state[key] = 1
        self._save(tree, "PROTOCOL_CLAIM_UNVERIFIED", hypothesis["hypothesis_id"],
                   details={"stage": stage, "unchanged_fields": fields})
        return {"escalate": False, "fields": fields,
                "reason": "Planner 声明已采纳但字段未变化 · " + "、".join(fields)}

    def _revision_feedback(self, tree: dict, hypothesis: dict, review: dict) -> dict | None:
        """仅为当前待修且有余额的问题扣减一次修订。"""
        hypothesis_id = hypothesis["hypothesis_id"]
        attempts = self.protocol_revision_state.setdefault(hypothesis_id, {})
        stage = review.get("draft", {}).get("experiment_kind") or review.get("kind", "experiment")
        round_key = f"rounds:{stage}"
        if attempts.get(round_key, 0) >= MAX_PROTOCOL_ROUNDS:
            return None
        pending = self._revision_issues(review)
        eligible = {key: item for key, item in pending.items() if attempts.get(key, 0) < MAX_PROTOCOL_REVISIONS}
        if not eligible:
            return None
        # 协议缓存复用同一审核记录，说明上轮返回了完全相同的草案。给一次定向修复，
        # 再次原样返回时让调用方走既有的简化或人工复核，避免把缓存命中当作新版本。
        unchanged = False
        path = review.get("path")
        if path and review.get("input_sha256") and stage == "PILOT":
            for event in reversed(tree.get("events", [])):
                if event.get("event") in {"USER_PROTOCOL_REVIEW_RECORDED", "USER_PROTOCOL_REVIEW_SUBMITTED"}:
                    break
                if event.get("id") == hypothesis_id and event.get("event") == "PROTOCOL_REVISION_REQUESTED":
                    unchanged = event.get("review_path") == path and event.get("review_input_sha256") == review["input_sha256"]
                    if unchanged and event.get("unchanged_draft"):
                        return None
                    break
        for key in eligible:
            attempts[key] = attempts.get(key, 0) + 1
        attempts[round_key] = attempts.get(round_key, 0) + 1
        tree["protocol_revision_state"] = self.protocol_revision_state
        feedback = {**review, "issues": [
            {**item, "attempts": attempts[key]} for key, item in eligible.items()
        ]}
        if unchanged:
            feedback["unchanged_fields"] = [item["field"] for item in eligible.values()]
        self._save(tree, "PROTOCOL_REVISION_REQUESTED", hypothesis_id, details={
            "review_stage": stage,
            "review_version": review.get("version"),
            "review_path": review.get("path"),
            **({"review_input_sha256": review["input_sha256"]} if review.get("input_sha256") else {}),
            **({"unchanged_draft": True} if unchanged else {}),
            "attempts_by_issue": {item["issue_id"]: attempts[key] for key, item in eligible.items()},
        })
        return feedback

    def _simplification_feedback(self, tree: dict, hypothesis: dict, review: dict) -> dict | None:
        """为草案分配一次局部简化，仍由完整门禁重新审核。"""
        attempts = self.protocol_revision_state[hypothesis["hypothesis_id"]]
        if attempts.get("simplification:PILOT") or not review.get("draft"):
            return None
        attempts["simplification:PILOT"] = 1
        self._save(tree, "PROTOCOL_SIMPLIFICATION_REQUESTED", hypothesis["hypothesis_id"])
        return {**review, "simplification": True}

    def _load_protocol_revision_state(self, tree: dict) -> None:
        """恢复 Manager 独立修订计数，并迁移旧版写在假设对象里的计数。"""
        self.protocol_revision_state = {
            key: dict(value) for key, value in tree.get("protocol_revision_state", {}).items()
            if isinstance(value, dict)
        }
        for hypothesis in tree["hypotheses"]:
            hypothesis.pop("human_field_constraints", None)
            legacy = hypothesis.pop("protocol_revision_attempts", {})
            if legacy:
                current = self.protocol_revision_state.setdefault(hypothesis["hypothesis_id"], {})
                for field_path, count in legacy.items():
                    current[field_path] = max(current.get(field_path, 0), count)
        tree["protocol_revision_state"] = self.protocol_revision_state

    def _record_amendment(self, tree: dict, hypothesis: dict, request: dict,
                          base_spec: dict, base_version: int) -> dict:
        """记录独立于协议生成的 Amendment，并拒绝第三次完全相同的字段修改。"""
        normalized = normalize_change_request(request, request.get("requested_by", "planner"), base_version)
        if normalized["base_version"] != base_version:
            raise ContractError("协议变更请求基于过期版本，请按当前版本重新提交")
        editable = {"dataset_ref", "split_ref", "baseline_ref", "method_ref", "evaluator_ref",
                    "primary_metric", "secondary_metrics", "metric_directions", "seeds", "resource_budget",
                    "controls", "min_effect", "promotion_conditions", "stop_conditions", "benchmark_context",
                    "generated_plan", "experimental_procedure", "statistical_plan"}
        if normalized["field_path"].split(".", 1)[0] not in editable:
            raise ContractError("协议变更请求定位到不可修改的协议字段")
        before = field_value(base_spec, normalized["field_path"])
        proposed = normalized["proposed_value"]
        if before == proposed:
            raise ContractError("协议变更请求没有改变字段值")
        fingerprint = digest({"field_path": normalized["field_path"],
                              "before": before, "proposed_value": proposed})
        history = hypothesis.setdefault("protocol_change_history", [])
        previous = next((item for item in history if item["fingerprint"] == fingerprint), None)
        count = previous["count"] + 1 if previous else 1
        if previous:
            previous["count"] = count
            previous["requested_by"] = normalized["requested_by"]
        else:
            history.append({"fingerprint": fingerprint, "field_path": normalized["field_path"],
                            "before_sha256": digest({"value": before}),
                            "proposed_sha256": digest({"value": proposed}), "count": count,
                            "requested_by": normalized["requested_by"]})
        normalized.update(before_value=before, fingerprint=fingerprint, request_count=count)
        self._save(tree, "AMENDMENT_RECORDED", hypothesis["hypothesis_id"])
        if count > 2:
            raise ContractError(
                f"同一修改 {normalized['field_path']} 已提出 {count} 次，超过两次上限，已拒绝"
            )
        return normalized

    @staticmethod
    def _entry(hypothesis: dict) -> dict | None:
        """解析已登记实验或由本次假设声明的资源组合。"""
        if hypothesis["candidate_experiment_id"] != GENERATED:
            return experiment_entry(hypothesis["candidate_experiment_id"])
        try:
            validate_artifact("generated_plan", hypothesis.get("generated_plan"))
            return generated_entry(hypothesis)
        except (ContractError, KeyError, TypeError, ValueError):
            return None

    def _benchmark_evidence(self, hypothesis: dict) -> list[dict]:
        """向实验设计提供候选引用的原文基准、指标与比较设置。"""
        path = self.root / "literature" / "paper_evidence.jsonl"
        if not path.is_file():
            return []
        refs = {source["paper_id"] for proposal in hypothesis.get("metric_definition_proposals", [])
                for source in proposal.get("source_evidence", [])}
        return benchmark_rows(path, self.root / "literature" / "evidence.jsonl",
                              hypothesis["related_evidence_ids"], metric_refs=refs)

    def _scientific_evidence(self, hypothesis: dict) -> tuple[list[dict], list[str]]:
        """按引用 ID 合并摘要与全文证据，避免科学协议审查只拿到空 benchmark。"""
        related = [str(ref) for ref in hypothesis.get("related_evidence_ids") or [] if ref]
        metric_refs = {
            str(source["paper_id"])
            for proposal in hypothesis.get("metric_definition_proposals", []) or []
            if isinstance(proposal, Mapping)
            for source in proposal.get("source_evidence", []) or []
            if isinstance(source, Mapping) and source.get("paper_id")
        }
        wanted = set(related) | metric_refs
        abstract_rows = []
        evidence_path = self.root / "literature" / "evidence.jsonl"
        if evidence_path.is_file():
            for line in evidence_path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except (TypeError, ValueError):
                    continue
                if not isinstance(row, Mapping):
                    continue
                ids = {str(row[key]) for key in ("evidence_id", "paper_id") if row.get(key)}
                if ids & wanted:
                    abstract_rows.append(dict(row))
        rows = [dict(row) for row in self._benchmark_evidence(hypothesis)]

        def title_key(row: Mapping) -> str:
            return re.sub(r"[^a-z0-9]+", "", str(row.get("title") or "").casefold())

        def url_key(row: Mapping) -> str:
            return str(row.get("source_url") or row.get("url") or "").strip().casefold()

        def row_ids(row: Mapping) -> set[str]:
            return {str(row[key]) for key in ("evidence_id", "paper_id") if row.get(key)}

        for row in abstract_rows:
            title, url, ids = title_key(row), url_key(row), row_ids(row)
            match = next((
                target for target in rows
                if (title and title_key(target) == title)
                or (url and url_key(target) == url)
                or ids & row_ids(target)
            ), None)
            if match is None:
                rows.append({**row})
                continue
            for key in ("evidence_id", "claim", "quote", "locator", "source"):
                if key in row and key not in match:
                    match[key] = row[key]
            if not match.get("paper_id") and row.get("paper_id"):
                match["paper_id"] = row["paper_id"]
        covered = set().union(*(row_ids(row) for row in rows)) if rows else set()
        missing = [ref for ref in related if ref not in covered]
        return rows, missing

    def _validate_spec(self, spec: dict, hypothesis: dict, previous: dict | None) -> int:
        """核对归属后将严格的运行结构校验交给已登记的 ML 执行器。"""
        if spec["hypothesis_id"] != hypothesis["hypothesis_id"]:
            raise PlannerError("执行协议的假设身份不一致", "hypothesis_id")
        return validate_ml_manifest(spec, hypothesis, previous, self._entry(hypothesis))

    def _revise_failed_metric(self, tree: dict, hypothesis: dict, node: dict) -> None:
        """在未公开评分时有界修订定义，旧 Pilot 保留为原始产物来源。"""
        request = node["metric_revision_request"]
        name = request["metric_id"]
        hypothesis_id = hypothesis["hypothesis_id"]
        branch_observed = any(row.get("hypothesis_id") == hypothesis_id and
                              (row.get("result_visibility") or row.get("result") or row.get("assessment"))
                              for row in tree["nodes"])
        directory = experiment_directory(self.root, self.state, node)
        has_cell_scores = any((cell / "verified.json").is_file() for cell in directory.glob("cell-*"))
        if self.protocol is None or node["spec"]["experiment_kind"] != "PILOT" or branch_observed or has_cell_scores:
            tree.update(status="COMPONENT_PAUSED", termination_reason="指标定义修订需要人工复核 · " + request["reason"])
            self._save(tree, "METRIC_DEFINITION_REVISION_PAUSED", node["run_id"])
            return

        definition = approved_definitions(node["spec"])[name]
        if (definition["version"], digest(definition)) != (request["version"], request["definition_sha256"]):
            raise ContractError("Builder 修订请求与已冻结的科学定义不一致")
        counters = tree.setdefault("protocol_revision_state", {}).setdefault(hypothesis_id, {})
        key = f"metric_definition:{name}"
        attempts = node.setdefault("metric_revision_attempts", [])
        while counters.get(key, 0) < MAX_METRIC_DEFINITION_REVISIONS or any(
            row.get("status") == "SUBMITTED" for row in attempts
        ):
            attempt = next((row for row in attempts if row.get("status") == "SUBMITTED"), None)
            if attempt is None:
                counters[key] = counters.get(key, 0) + 1
                attempt = {"attempt": counters[key], "status": "STARTED"}
                attempts.append(attempt)
                self._save(tree, "METRIC_DEFINITION_REVISION_STARTED", node["run_id"])
            try:
                if attempt["status"] == "STARTED":
                    response = self.planner.revise_metric_definition(
                        _hypothesis_for_planner(hypothesis), definition,
                        {**request, "prior_attempts": [row.get("reason") for row in attempts[:-1]]},
                    )
                    candidate = self._metric_revision_candidate(hypothesis, definition, response)
                    attempt.update(status="SUBMITTED", response=response)
                    self._save(tree, "METRIC_DEFINITION_REVISION_SUBMITTED", node["run_id"])
                else:
                    candidate = self._metric_revision_candidate(hypothesis, definition, attempt["response"],
                                                                allow_registered=True)
                review = self.protocol.evaluation(candidate, self._entry(candidate), self._benchmark_evidence(candidate),
                                                  self.supervisor.evaluators)
                attempt["review_path"] = review["path"]
                if review["verdict"] != "APPROVED":
                    raise PlannerError(review["reason"])
                updated_spec = {**node["spec"], "generated_plan": candidate["generated_plan"]}
                updated_spec.pop("metric_definition_hashes", None)
                required_observations(updated_spec)
            except BudgetError as exc:
                if attempt["status"] == "STARTED":
                    counters[key] -= 1
                    attempts.remove(attempt)
                tree.update(status="BUDGET_PAUSED", termination_reason=str(exc))
                self._save(tree, "METRIC_DEFINITION_REVISION_PAUSED", node["run_id"])
                return
            except (PlannerError, ContractError, OSError, KeyError, TypeError, ValueError) as exc:
                attempt.update(status="REJECTED", reason=str(exc))
                self._save(tree, "METRIC_DEFINITION_REVISION_REJECTED", node["run_id"])
                continue
            hypothesis.update(candidate, evaluation_review={"path": review["path"], "sha256": digest(review)})
            attempt["status"] = "APPROVED"
            node.update(status="DRAFT_SUPERSEDED", metric_revision_approved=True)
            self._save(tree, "METRIC_DEFINITION_REVISION_APPROVED", node["run_id"])
            return
        tree.update(status="COMPONENT_PAUSED",
                    termination_reason=f"{name} 的自动定义修订已达 {MAX_METRIC_DEFINITION_REVISIONS} 次 · {request['reason']}")
        self._save(tree, "METRIC_DEFINITION_REVISION_PAUSED", node["run_id"])

    @staticmethod
    def _metric_revision_candidate(hypothesis: dict, definition: dict, response: dict, *,
                                   allow_registered: bool = False) -> dict:
        """只替换当前指标的版本与定义材料，保持实验和 Claim 不变。"""
        proposal = response.get("proposal")
        validate_artifact("metric_definition_proposal", proposal, source="Builder 定义修订")
        name = definition["metric_id"]
        if (any(proposal[key] != definition[key] for key in ("metric_id", "construct", "direction", "task_types"))
                or proposal.get("definition_origin", "literature_derived")
                != definition.get("definition_origin", "literature_derived")
                or proposal.get("parent_version") != definition["version"]
                or proposal["version"] == definition["version"]
                or not allow_registered and get_metric_definition(name, proposal["version"]) is not None):
            raise PlannerError("修订须提交同一指标的全新子版本并保留构念、方向和适用范围")
        previous = next((row for row in hypothesis.get("metric_definition_proposals", [])
                         if row["metric_id"] == name and row["version"] == definition["version"]), None)
        if previous and (proposal["related_metric_need_id"] != previous["related_metric_need_id"]
                         or response.get("metric_need") is not None):
            raise PlannerError("修订须沿用原有 MetricNeed")
        config = copy.deepcopy(hypothesis["generated_plan"])
        config["metrics"][name]["definition_version"] = proposal["version"]
        updated = {**hypothesis, "generated_plan": config,
                   "metric_definition_proposals": [row for row in hypothesis.get("metric_definition_proposals", [])
                                                   if row["metric_id"] != name] + [proposal]}
        if response.get("metric_need") is not None:
            updated["metric_needs"] = [*hypothesis.get("metric_needs", []), response["metric_need"]]
        need = validate_metric_discovery(updated)[proposal["related_metric_need_id"]]
        claim_ids = {row["claim_id"] for row in hypothesis.get("scientific_claims", []) if row["metric"] == name}
        if not claim_ids.intersection(need["related_claim_ids"]):
            raise PlannerError("新定义须关联当前指标的原有科学主张")
        return updated

    def _execute(self, tree: dict, hypothesis: dict, node: dict) -> None:
        """仅将 Supervisor 批准并复核过的结果交给 Planner。"""
        mode = (load_research_mode(self.root) or {}).get("mode")
        optimization = mode == SOLUTION_OPTIMIZATION
        if mode == INNOVATION:
            self.supervisor.preflight_resources = self._innovation_audit_root(hypothesis)
        elif optimization and hasattr(self.supervisor, "preflight_resources"):
            self.supervisor.preflight_resources = (self._innovation_audit_root(hypothesis)
                                                   if hypothesis.get("dataset_audit_ref") else None)
        spec = node["spec"]
        directory = experiment_directory(self.root, self.state, node)
        if node.get("metric_revision_request") and node["status"] == "METRIC_PREPARATION_PENDING":
            self._revise_failed_metric(tree, hypothesis, node)
            return
        try:
            if node["status"] == "PLANNED" and not directory.exists():
                if self.protocol:
                    if not spec.get("protocol_binding"):
                        node.update(status="DRAFT_SUPERSEDED", error="旧草案尚未审核，等待重新起草")
                        tree["budget"]["cells_used"] -= len(list(experiment_pairs(spec))) * len(experiment_arms(spec))
                        hypothesis["status"] = "QUEUED"
                        tree["current_hypothesis_id"] = None
                        self._save(tree, "DRAFT_SUPERSEDED", node["run_id"])
                        return
                    self.protocol.assert_active(spec)
                node["status"] = "RUNNING"
                self._save(tree, "RUN_STARTED", node["run_id"])
                if self.on_event:
                    self.on_event({"type": "experiment_started", "experiment_id": spec["experiment_id"],
                                   "experiment_kind": spec["experiment_kind"]})
                if "pilot_run_id" in node:
                    pilot = {**node, "run_id": node["pilot_run_id"]}
                    result = self.supervisor.execute(
                        tree["research_id"], spec, directory,
                        pilot_directory=experiment_directory(self.root, self.state, pilot),
                    )
                elif source_run := node.get("metric_revision_source_run_id"):
                    source_node = next(item for item in tree["nodes"] if item.get("run_id") == source_run)
                    result = self.supervisor.execute(
                        tree["research_id"], spec, directory,
                        metric_revision_directory=experiment_directory(self.root, self.state, source_node),
                    )
                else:
                    result = self.supervisor.execute(tree["research_id"], spec, directory)
            elif node["status"] == "METRIC_PREPARATION_PENDING" or (
                node["status"] == "RUNNING" and lifecycle_metrics(spec) and (directory / "metric_preparation.json").is_file()
            ):
                result = self.supervisor.resume_metric_preparation(tree["research_id"], spec, directory)
            else:
                result = self.supervisor.collect(directory, spec)
        except MetricDefinitionRevision as error:
            node.update(status="METRIC_PREPARATION_PENDING", error=str(error),
                        metric_revision_request=error.request)
            self._save(tree, "METRIC_DEFINITION_REVISION_REQUESTED", node["run_id"], details=error.request)
            self._revise_failed_metric(tree, hypothesis, node)
            return
        except MetricUnavailable as error:
            status = "METRIC_PREPARATION_PENDING" if (directory / "metric_preparation.json").is_file() else "PLANNED"
            node.update(status=status, error=str(error))
            tree.update(status="COMPONENT_PAUSED", termination_reason=str(error))
            self._save(tree, "METRIC_PREPARATION_PAUSED", node["run_id"])
            return
        except ProtocolChangeRequested as error:
            raw_request = {**error.request, "base_version": spec["protocol_binding"]["version"],
                           "run_id": node["run_id"]}
            try:
                request = self._record_amendment(
                    tree, hypothesis, raw_request, spec, spec["protocol_binding"]["version"],
                )
            except (ContractError, TypeError, ValueError) as amendment_error:
                node.update(status="AMENDMENT_REJECTED", error=str(amendment_error))
                self._save(tree, "AMENDMENT_REJECTED", node["run_id"])
                self._mark_protocol_blocked(tree, hypothesis, {
                    "reason": f"Worker 协议变更请求已拒绝 · {amendment_error}",
                    "verdict": "NEEDS_REVISION",
                })
                return
            node.update(status="AMENDMENT_REQUESTED", amendment_request=request)
            write_json_atomic(directory / "protocol_change_request.json", request)
            self._save(tree, "AMENDMENT_REQUESTED", node["run_id"])
            return
        except CallRetryExhausted as error:
            node.update(status="FAILED_CONDITIONS", error=str(error))
            node["failure"] = classify_failure("FAILED_CONDITIONS", error, attempt=1,
                                               max_attempts=self.budget.get("max_retries_per_stage", 2) + 1)
            hypothesis.update(status="FAILED_CONDITIONS", failure_reason=str(error))
            tree["current_hypothesis_id"] = None
            self._write_run_dossier(directory, node)
            self._record_dossier_written(tree, node)
            self._save(tree, "CALL_RETRY_EXHAUSTED", node["run_id"])
            return
        except BudgetError as error:
            node.update(status="FAILED_ENGINEERING", error=str(error))
            node["failure"] = classify_failure("BUDGET_EXHAUSTED", error, attempt=1, max_attempts=1,
                                               evidence_refs=["research/llm_budget.json"])
            self._write_run_dossier(directory, node)
            self._record_dossier_written(tree, node)
            self._save(tree, node["status"], node["run_id"])
            raise
        except (ExecutionError, ContractError, OSError) as error:
            node["status"] = getattr(error, "status", "FAILED_ENGINEERING")
            node["error"] = str(error)
            failures = sum(n.get("hypothesis_id") == hypothesis["hypothesis_id"]
                           and bool(n.get("failure")) for n in tree["nodes"])
            retry_limit = min(5, max(0, int(self.budget.get("max_retries_per_stage", 2)))) + 1
            rules = []
            if node["status"] in {"FAILED_POLICY", "QUARANTINED"}:
                rules = ["SUPERVISOR_POLICY_BLOCK"]
            node["failure"] = classify_failure(
                node["status"], error, attempt=max(1, failures + 1), max_attempts=retry_limit,
                evidence_refs=[f"{node['run_id']}/{node['status']}"], supervisor_rule_ids=rules,
            )
            self._write_run_dossier(directory, node)
            self._record_dossier_written(tree, node)
            if node["failure"]["category"] == "POLICY_BLOCKED":
                tree["status"] = "SUPERVISION_BLOCKED"
                tree["termination_reason"] = str(error)
                self._save(tree, "SUPERVISION_BLOCKED", node["run_id"])
                return
            if node["failure"]["category"] == "COMPONENT_FAILURE" and node.get("result"):
                node["status"] = "VERIFIED"
                tree["status"] = "COMPONENT_PAUSED"
                tree["termination_reason"] = str(error)
                self._save(tree, "PAUSED_COMPONENT", node["run_id"])
                return
            if node["failure"]["retryable"]:
                node["status"] = "FAILED_RETRYABLE"
                self._save(tree, "FAILURE_CLASSIFIED", node["run_id"])
                return
            hypothesis.update(status="FAILED_CONDITIONS",
                              failure_reason=f"实验环境或训练条件连续失败 {failures + 1} 次，最后条件：{error}")
            tree["current_hypothesis_id"] = None
            self._save(tree, node["status"], node["run_id"])
            return
        if node.get("exploration_plan"):
            directory.mkdir(parents=True, exist_ok=True)
            write_json_atomic(directory / "exploration_plan.json", node["exploration_plan"])
        if result.get("verification_status") != "VERIFIED":
            raise ExecutionError("FAILED_POLICY", "Supervisor 尚未核验实验结果")
        if node["status"] != "VERIFIED":
            if node.get("status") == "METRIC_PREPARATION_PENDING":
                node.pop("error", None)
            node.update(status="VERIFIED", result=result)
            self._save(tree, "RUN_VERIFIED", node["run_id"])
        elif node["result"] != result:
            raise ExecutionError("FAILED_POLICY", "核验后的结果已改变")
        if self.on_event:
            self.on_event({"type": "experiment_verified", "experiment_id": spec["experiment_id"]})
        if self.protocol and not node.get("result_visibility"):
            node["result_visibility"] = "OBSERVED"
            self._save(tree, "RESULT_EXPOSED", node["run_id"])
        assessment_path = directory / "assessment.json"
        diagnostics = None
        exploration = None
        if assessment_path.is_file():
            assessment = read_json(assessment_path)
            validate_artifact("run_assessment", assessment)
        else:
            try:
                diagnostics, exploration = self._analyze_verified_run(tree, directory, node)
                assessment = self.planner.analyze_experiment(spec, result, {
                    "run_dir": str(self.root),
                    "domain": self.brief.domain, "research_mode": mode,
                    "hypothesis": _hypothesis_for_planner(hypothesis), "background": self.brief.background,
                    "benchmark_evidence": self._benchmark_evidence(hypothesis),
                    "remaining_wall_seconds": int(remaining_seconds(self.state, self.task)),
                    "remaining_experiment_cells": self.budget.get("max_experiment_cells", 24)
                    - tree["budget"]["cells_used"],
                    "verified_history": [
                        {"experiment_kind": item["spec"]["experiment_kind"],
                         "metrics": item["result"]["metrics"], "run_id": item["run_id"]}
                        for item in tree["nodes"] if item.get("assessment")
                        and item.get("hypothesis_id") == hypothesis["hypothesis_id"]
                    ][-3:],
                    "error_analysis": diagnostics,
                    "supplementary_exploration": exploration,
                })
                validate_artifact("run_assessment", assessment)
            except (BudgetError, PlannerError, ContractError, ResearchResultError, DataAnalysisError,
                    OSError, TypeError, ValueError) as error:
                self._pause_for_component(tree, node, directory, error,
                                          budget=isinstance(error, BudgetError))
                return
        if (assessment.get("verification_status") != "VERIFIED"
                or assessment.get("run_id") != node["run_id"]
                or assessment.get("experiment_id") != spec["experiment_id"]
                or assessment.get("metrics") != result["metrics"]
                or not {*assessment["supporting_evidence_ids"], *assessment["contradicting_evidence_ids"],
                        *assessment.get("pilot_evidence_ids", [])} <= set(result["evaluation_ids"])):
            raise ExecutionError("FAILED_POLICY", "科学评估与核验结果不一致")
        confirmation_analysis = result.get("confirmation_analysis")
        if confirmation_analysis and not confirmation_analysis["meets_registered_thresholds"]:
            assessment.update(scientific_status="INCONCLUSIVE", recommended_action="TERMINATE_INCONCLUSIVE")
            assessment.pop("protocol_change_request", None)
            limitation = "预先登记的 Recall、F1 稳定性和单侧检验门槛未同时满足。"
            if limitation not in assessment["limitations"]:
                assessment["limitations"].append(limitation)
        if not assessment_path.is_file():
            write_json_atomic(assessment_path, assessment)
        node["assessment"] = assessment
        plan = node.get("exploration_plan")
        if plan and result.get("verification_status") == "VERIFIED":
            outcome = build_outcome(
                plan, run_id=node["run_id"], result=result, assessment=assessment,
            )
            node["exploration_outcome"] = outcome
            write_json_atomic(directory / "exploration_outcome.json", outcome)
        completed_additional = sum(
            item.get("hypothesis_id") == hypothesis["hypothesis_id"]
            and item.get("spec", {}).get("experiment_kind") == "PILOT"
            and (item.get("research_decision") or {}).get("proposed_action") == "RUN_ADDITIONAL_EVIDENCE"
            and (item.get("assessment") or {}).get("recommended_action") != "PROMOTE_TO_FEASIBILITY"
            and (item.get("research_decision") or {}).get("status") == "APPLIED"
            for item in tree["nodes"]
        )
        if (spec["experiment_kind"] == "PILOT" and completed_additional >= 1
                and assessment.get("recommended_action") != "RUN_CONFIRMATION"):
            self._request_next_branch_decision(tree, node, hypothesis, assessment)
            return
        decision = None
        proposer = getattr(self.planner, "propose_research_decision", None)
        if callable(proposer) and not (optimization and spec["experiment_kind"] == "CONFIRMATION"):
            node["decision_state"] = "PENDING"
            self._save(tree, "RESEARCH_DECISION_PENDING", node["run_id"])
            try:
                parent_id = hypothesis["hypothesis_id"]
                derived_count = sum(item.get("parent_hypothesis_id") == parent_id for item in tree["hypotheses"])
                existing_ids = {item.get("hypothesis_id") for item in tree["hypotheses"]}
                allowed_derived_ids = ([f"{parent_id}-R{index}"
                                        for index in range(1, MAX_DERIVED_HYPOTHESES + 1)
                                        if f"{parent_id}-R{index}" not in existing_ids]
                                       if derived_count < MAX_DERIVED_HYPOTHESES else [])
                decision = proposer(
                    assessment,
                    {"hypothesis_id": hypothesis["hypothesis_id"], "experiment_id": spec["experiment_id"],
                     "experiment_kind": spec["experiment_kind"],
                     "domain": self.brief.domain, "research_mode": mode,
                     "source_hypothesis": _hypothesis_for_planner(hypothesis),
                     "allowed_derived_ids": allowed_derived_ids,
                     "analysis_report": (diagnostics or {}).get("analysis_report") if diagnostics else None,
                     "experiment_spec": spec,
                     "exploration_history": recent_actions(tree["nodes"]),
                     "parameter_values": self.exploration_config.get("parameter_values") or {},
                     "replacement": self.exploration_config.get("replacement"),
                     "replacement_target": self.exploration_config.get("replacement_target"),
                     "rollback": self.exploration_config.get("rollback"),
                     "exploration_targets": self.exploration_config.get("targets") or [],
                     "dossier_outcome": "VERIFIED_RESULT"},
                    [_hypothesis_for_planner(item, status="QUEUED") for item in tree["hypotheses"]
                     if item["status"] in {"QUEUED", "PROMISING"}],
                    [{"hypothesis_id": item.get("hypothesis_id"), "run_id": item.get("run_id"),
                      "status": item.get("status"), "failure_category": (item.get("failure") or {}).get("category")}
                     for item in tree["nodes"] if item.get("hypothesis_id")],
                    {"remaining_wall_seconds": int(remaining_seconds(self.state, self.task)),
                     "remaining_experiment_cells": self.budget.get("max_experiment_cells", 24)
                     - tree["budget"]["cells_used"],
                     "remaining_api_usd": self._remaining_api_usd()},
                )
                self._save(tree, "RESEARCH_DECISION_PROPOSED", decision["decision_id"])
            except (BudgetError, PlannerError, ContractError, OSError) as error:
                self._pause_for_component(tree, node, directory, error, budget=isinstance(error, BudgetError))
                return
            completed_additional = sum(
                item.get("hypothesis_id") == hypothesis["hypothesis_id"]
                and item.get("spec", {}).get("experiment_kind") == "PILOT"
                and (item.get("research_decision") or {}).get("proposed_action") == "RUN_ADDITIONAL_EVIDENCE"
                and (item.get("assessment") or {}).get("recommended_action") != "PROMOTE_TO_FEASIBILITY"
                and (item.get("research_decision") or {}).get("status") == "APPLIED"
                for item in tree["nodes"]
            )
            reason = self._validate_research_decision(tree, hypothesis, node, spec, assessment, decision)
            if reason is None and decision["proposed_action"] == "SPAWN_HYPOTHESIS":
                reason = self._prepare_derived_hypothesis(tree, hypothesis, assessment, decision)
            if reason:
                deferred = decision.get("status") == "DEFERRED"
                iteration_limit = (decision.get("proposed_action") == "RUN_ADDITIONAL_EVIDENCE"
                                   and reason.startswith("The one additional-evidence iteration limit"))
                decision.update(status="REJECTED", rejection_reason=reason)
                node["research_decision"] = decision
                node["assessment"] = assessment
                node["decision_state"] = "APPLIED"
                self._save(tree, "RESEARCH_DECISION_REJECTED", decision["decision_id"])
                if deferred:
                    node["failure"] = classify_failure("BUDGET_PAUSED", reason, attempt=1, max_attempts=1,
                                                        scientific_result_available=True,
                                                        evidence_refs=[node["run_id"]])
                    tree["status"] = "BUDGET_PAUSED"
                    tree["termination_reason"] = reason
                    self._write_run_dossier(directory, node, assessment=assessment, decision=decision,
                                            diagnostics=diagnostics)
                    self._record_dossier_written(tree, node)
                    self._save(tree, "PAUSED_BUDGET", node["run_id"])
                    return
                if iteration_limit:
                    self._request_next_branch_decision(tree, node, hypothesis, assessment)
                    return
                decision = None
            if (optimization and decision and decision["proposed_action"] in {"STOP_RESEARCH", "SWITCH_HYPOTHESIS"}
                    and (assessment["recommended_action"] in {"RUN_CONFIRMATION", "PROMOTE_TO_FEASIBILITY"}
                         or any(item["status"] in {"QUEUED", "PROMISING"} for item in tree["hypotheses"]))):
                decision.update(status="REJECTED", rejection_reason="完成预算内的开发集比较后统一选择确认候选")
                node["research_decision"] = decision
                if assessment["recommended_action"] not in {"RUN_CONFIRMATION", "PROMOTE_TO_FEASIBILITY"}:
                    self._request_next_branch_decision(tree, node, hypothesis, assessment)
                    return
                decision = None
            innovation = mode == INNOVATION
            if (innovation and decision and decision["proposed_action"] == "SWITCH_HYPOTHESIS"
                    and any(item["hypothesis_id"] == decision.get("target_hypothesis_id")
                            and item["status"] == "QUEUED" for item in tree["hypotheses"])):
                decision["user_approval_required"] = False
            if (innovation and decision and decision["proposed_action"] == "STOP_RESEARCH"
                    and not (spec["experiment_kind"] == "CONFIRMATION"
                             and assessment["scientific_status"] == "PRELIMINARY_SUPPORT"
                             and assessment.get("supporting_evidence_ids"))
                    and any(item["status"] == "QUEUED" for item in tree["hypotheses"])):
                self._request_next_branch_decision(tree, node, hypothesis, assessment)
                return
            if decision and decision["user_approval_required"]:
                decision["status"] = "WAITING_HUMAN"
                node["decision_state"] = "WAITING_HUMAN"
                tree["pending_decision"] = decision
                node["research_decision"] = decision
                node["assessment"] = assessment
                self._write_run_dossier(directory, node, assessment=assessment, decision=decision,
                                        diagnostics=diagnostics)
                self._record_dossier_written(tree, node)
                tree["status"] = "WAITING_HUMAN"
                self._save(tree, "USER_DECISION_REQUESTED", decision["decision_id"])
                return
            if decision and decision["proposed_action"] == "STOP_RESEARCH":
                decision["status"] = "APPLIED"
                node["research_decision"] = decision
                node["assessment"] = assessment
                self._write_run_dossier(directory, node, assessment=assessment, decision=decision,
                                        diagnostics=diagnostics)
                self._record_dossier_written(tree, node)
                supported_confirmation = (spec["experiment_kind"] == "CONFIRMATION"
                                           and assessment["scientific_status"] == "PRELIMINARY_SUPPORT"
                                           and bool(assessment["supporting_evidence_ids"]))
                self._finish(tree, "FEASIBILITY_COMPLETE" if supported_confirmation else "INCONCLUSIVE",
                             decision["reason"])
                return
            if decision:
                assessment = {**assessment, "recommended_action": _assessment_action(
                    decision["proposed_action"], spec["experiment_kind"], assessment.get("scientific_status"))}
        try:
            transition = self.decision_policy.decide(spec, assessment)
        except TransitionError as exc:
            raise PlannerError(str(exc)) from exc
        node.pop("failure", None)
        if decision:
            decision["status"] = "APPLIED"
            node["research_decision"] = decision
        node["decision_state"] = "APPLIED"
        hypothesis["status"] = transition.hypothesis_status
        self._write_run_dossier(directory, node, assessment=assessment, decision=decision,
                                diagnostics=diagnostics)
        self._record_dossier_written(tree, node)
        if decision and decision["proposed_action"] == "SWITCH_HYPOTHESIS":
            target = next(item for item in tree["hypotheses"]
                          if item["hypothesis_id"] == decision["target_hypothesis_id"])
            hypothesis["status"] = "INCONCLUSIVE"
            target["status"] = "ACTIVE"
            tree["current_hypothesis_id"] = target["hypothesis_id"]
        if transition.tree_status:
            self._finish(tree, transition.tree_status, transition.termination_reason or transition.action)
            return
        if optimization and spec["experiment_kind"] == "CONFIRMATION":
            self._finish(tree, "INCONCLUSIVE", "独立确认未达到已登记的判定条件。")
            return
        if optimization and (transition.hypothesis_status == "PROMISING" or
                             transition.action in {"TERMINATE_BRANCH", "SWITCH_HYPOTHESIS"}):
            tree["current_hypothesis_id"] = None
            self._save(tree, "ASSESSMENT_APPLIED", node["run_id"])
            return
        if ((transition.action == "TERMINATE_BRANCH"
             or transition.hypothesis_status in {"INCONCLUSIVE", "CONTRADICTED"})
                and not (decision and decision["proposed_action"] == "SWITCH_HYPOTHESIS")):
            tree["current_hypothesis_id"] = None
        self._save(tree, "RESEARCH_DECISION_APPLIED" if decision else "ASSESSMENT_APPLIED",
                   decision["decision_id"] if decision else node["run_id"])
        branch_ended = transition.action in {"TERMINATE_BRANCH", "SWITCH_HYPOTHESIS"}
        if branch_ended and not (decision and decision["proposed_action"] == "SWITCH_HYPOTHESIS"):
            if not any(item.get("status") == "QUEUED" for item in tree["hypotheses"]):
                self._finish(tree, "INCONCLUSIVE", "所有假设分支均已结束，当前证据不足以确认研究假设")
            else:
                self._request_next_branch_decision(tree, node, hypothesis, assessment)

    def _analyze_verified_run(self, tree: dict, directory: Path, node: dict) -> tuple[dict | None, dict | None]:
        """Get sealed diagnostics, optionally explore one finding, then hand both to Planner."""
        verify = getattr(self.supervisor, "verify_analysis_artifacts", None)
        if verify is None:
            # Lightweight Supervisor test doubles can expose verified metrics alone.
            return None, None
        folder = directory / "analysis/error_analysis"
        try:
            summary = node.get("error_analysis")
            if summary is None:
                try:
                    record = self.error_analysis.analyze(directory, node)
                except (OSError, ResearchResultError) as error:
                    raise ExecutionError("COMPONENT_PAUSED", f"ErrorAnalysis 暂不可用，保留已核验结果 · {error}") from error
                receipt = verify(folder)
                if receipt.get("artifact_state") != "APPROVED":
                    raise ExecutionError("FAILED_POLICY", "ErrorAnalysis 产物未通过 Supervisor ArtifactGate")
                summary = {
                    "status": record["status"], "directory": "analysis/error_analysis",
                    "record_sha256": sha256_file(folder / "analysis_record.json"),
                    "source_sha256": record["source_sha256"],
                    "artifact_receipt": "analysis/error_analysis/supervisor/artifact_receipt.json",
                }
                node["error_analysis"] = summary
                self._save(tree, "ERROR_ANALYSIS_VERIFIED", node["run_id"])
            record, receipt = read_approved_analysis(folder, expected_record_sha256=summary["record_sha256"])
            stats = read_json(folder / "stats.json")
            diagnostics = {
                **stats, "limitations": record["limitations"],
                "analysis_report": read_json(folder / "analysis.json") if (folder / "analysis.json").is_file() else None,
                "issues": _diagnostic_rows(folder, receipt, "issues.jsonl"),
                "cases": _diagnostic_rows(folder, receipt, "cases.jsonl"),
                "factors": _diagnostic_rows(folder, receipt, "factors.jsonl"),
            }
            return diagnostics, self._maybe_explore(tree, directory, node, diagnostics)
        except ContractError as error:
            raise ExecutionError("FAILED_POLICY", f"分析产物未通过核验 · {error}") from error

    def _validate_research_decision(self, tree: dict, hypothesis: dict, node: dict, spec: dict,
                                    assessment: dict, decision: dict) -> str | None:
        """Manager 独立校验 ResearchDecision 的证据、目标、预算和批准边界。"""
        actions = {"RETRY_SAME_PROTOCOL", "REVISE_EXPERIMENT", "RUN_ADDITIONAL_EVIDENCE", "RUN_CONFIRMATION",
                   "SWITCH_HYPOTHESIS", "SPAWN_HYPOTHESIS", "TERMINATE_BRANCH", "STOP_RESEARCH",
                   "PAUSE_FOR_HUMAN"}
        if (not isinstance(decision, dict) or decision.get("status") != "PENDING_VALIDATION"
                or decision.get("trigger_run_id") != node["run_id"]
                or decision.get("source_hypothesis_id") != hypothesis["hypothesis_id"]
                or decision.get("proposed_action") not in actions):
            return "Decision binding or action is invalid"
        expected = {*assessment["supporting_evidence_ids"], *assessment["contradicting_evidence_ids"],
                    *assessment.get("pilot_evidence_ids", [])}
        diagnostics = node.get("error_analysis", {})
        diagnosis = experiment_directory(self.root, self.state, node) / "analysis/error_analysis/analysis.json"
        if diagnosis.is_file():
            try:
                report = read_json(diagnosis)
                expected.update(f"analysis:{item['finding_id']}" for item in report.get("findings", []))
                run_directory = experiment_directory(self.root, self.state, node)
                manifest_path = run_directory / "manifest.json"
                protocol_path = run_directory / "runtime_protocol.yaml"
                result_hash = hashlib.sha256(json.dumps(
                    node["result"], ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
                ).encode("utf-8")).hexdigest()
                binding = report.get("source", {})
                if (report.get("run_id") != node["run_id"] or not manifest_path.is_file()
                        or not protocol_path.is_file()
                        or binding.get("manifest_sha256") != sha256_file(manifest_path)
                        or binding.get("result_sha256") != result_hash
                        or binding.get("protocol_sha256") != sha256_file(protocol_path)):
                    return "Decision analysis reference is not bound to the verified run"
            except (ContractError, OSError, TypeError):
                return "Decision analysis report cannot be verified"
        if not set(decision.get("evidence_refs", [])) <= expected:
            return "Decision cites evidence outside the verified result and analysis"
        action = decision["proposed_action"]
        target = decision.get("target_hypothesis_id")
        if action == "RUN_CONFIRMATION" and (
            spec["experiment_kind"] != "PILOT"
            or assessment.get("recommended_action") != action
            or assessment.get("scientific_status") not in {"INCONCLUSIVE", "PRELIMINARY_SUPPORT"}
            or not set(decision.get("evidence_refs", [])).intersection(assessment.get("pilot_evidence_ids", []))
            or decision.get("user_approval_required")
            or target not in {None, hypothesis["hypothesis_id"]}
        ):
            return "Confirmation requires the current hypothesis and a cited Pilot feasibility recommendation"
        if action == "SWITCH_HYPOTHESIS":
            candidate = next((item for item in tree["hypotheses"] if item["hypothesis_id"] == target), None)
            if (candidate is None or candidate["status"] not in {"QUEUED", "PROMISING"}
                    or candidate["hypothesis_id"] == hypothesis["hypothesis_id"]):
                return "Switch target must be another queued hypothesis"
        if action == "SPAWN_HYPOTHESIS":
            optimization = (load_research_mode(self.root) or {}).get("mode") == SOLUTION_OPTIMIZATION
            if optimization and spec["experiment_kind"] != "PILOT":
                return "优化方向须依据开发集诊断衍生，确认集只用于独立验证"
            candidate = decision.get("derived_hypothesis")
            allowed_ids = {f"{hypothesis['hypothesis_id']}-R{index}"
                           for index in range(1, MAX_DERIVED_HYPOTHESES + 1)}
            if (not isinstance(candidate, dict) or candidate.get("hypothesis_id") not in allowed_ids
                    or candidate.get("parent_hypothesis_id") != hypothesis["hypothesis_id"]
                    or not decision.get("user_approval_required")
                    or (not optimization and (
                        not decision.get("derivation_review")
                        or candidate.get("novelty_status") not in {"ACCEPTED", "PROVISIONAL"}
                        or candidate.get("feasibility_status") != "FEASIBLE"
                    ))):
                return "Derived hypothesis lineage or user-approval binding is invalid"
            cost = candidate.get("expected_cost", {})
            if (cost.get("wall_minutes", float("inf")) * 60 > remaining_seconds(self.state, self.task)
                    or cost.get("api_cost_usd", float("inf")) > self._remaining_api_usd()
                    or (not optimization and len(decision.get("required_checks", [])) < 4)):
                decision.update(status="DEFERRED", rejection_reason="Derived idea exceeds budget or lacks required gates")
                return "Derived idea is deferred because its budget or gate record is incomplete"
        if action == "STOP_RESEARCH" and any(
            item["status"] == "QUEUED" for item in tree["hypotheses"]
        ) and not (spec["experiment_kind"] == "CONFIRMATION"
                   and assessment["scientific_status"] == "PRELIMINARY_SUPPORT"
                   and assessment.get("supporting_evidence_ids")) and not decision.get("user_approval_required"):
            return "Stopping while eligible hypotheses remain requires user approval"
        if action in {"REVISE_EXPERIMENT", "RUN_ADDITIONAL_EVIDENCE"} and spec["experiment_kind"] != "PILOT":
            return "Additional or revised evidence after Confirmation requires human review"
        if (action in {"SWITCH_HYPOTHESIS", "SPAWN_HYPOTHESIS", "PAUSE_FOR_HUMAN"}
                and not decision.get("user_approval_required")):
            return "This research action must wait for explicit user approval"
        if action == "RUN_ADDITIONAL_EVIDENCE":
            completed = sum(
                item.get("hypothesis_id") == hypothesis["hypothesis_id"]
                and item.get("spec", {}).get("experiment_kind") == "PILOT"
                and (item.get("research_decision") or {}).get("proposed_action") == "RUN_ADDITIONAL_EVIDENCE"
                and (item.get("assessment") or {}).get("recommended_action") != "PROMOTE_TO_FEASIBILITY"
                and (item.get("research_decision") or {}).get("status") == "APPLIED"
                for item in tree["nodes"]
            )
            if completed >= 1:
                return "The one additional-evidence iteration limit was reached for this hypothesis"
            remaining = self.budget.get("max_experiment_cells", 24) - tree["budget"]["cells_used"]
            needed = len(spec["seeds"]) * 2
            if remaining < needed:
                decision["status"] = "DEFERRED"
                decision["rejection_reason"] = "Additional evidence exceeds remaining cell budget"
                return "Additional evidence is deferred because the remaining experiment budget is insufficient"
        if action == "REVISE_EXPERIMENT" and self.exploration_enabled:
            reason = self._validate_exploration_plan(tree, hypothesis, spec, decision)
            if reason:
                return reason
        return None

    def _validate_exploration_plan(self, tree: dict, hypothesis: dict, spec: dict,
                                   decision: dict) -> str | None:
        """Manager 独立校验细粒度探索计划，避免 LLM 直接决定任意代码修改。"""
        plan = decision.get("exploration")
        errors = validate_plan(plan)
        if errors:
            return "ExplorationPlan is invalid: " + "; ".join(errors[:4])
        if plan.get("parent_run_id") != decision.get("trigger_run_id"):
            return "ExplorationPlan parent_run_id does not match the trigger run"
        if plan.get("created_from_decision_id") != decision.get("decision_id"):
            return "ExplorationPlan decision binding is invalid"
        if plan.get("baseline_artifact_id") not in {
            spec.get("baseline_ref"), hypothesis.get("baseline_ref"),
        }:
            return "ExplorationPlan baseline does not match the current experiment"
        remaining_cells = self.budget.get("max_experiment_cells", 24) - tree["budget"]["cells_used"]
        budget = plan.get("budget") or {}
        if int(budget.get("max_experiments", 0)) > remaining_cells:
            return "ExplorationPlan exceeds the remaining experiment cell budget"
        history = recent_actions(tree["nodes"])
        action_type = plan["action"]["action_type"]
        target = plan["action"]["target"]
        if any(item.get("action_type") == action_type and item.get("target") == target
               for item in history) and not plan["action"].get("new_reason"):
            return "ExplorationPlan repeats an executed action without a new reason"
        change = plan["action"].get("protocol_change_request")
        if change is None:
            if plan["action"].get("executable"):
                return "ExplorationPlan claims executability without a protocol change"
            return "ExplorationPlan has no executable protocol change"
        editable = {"dataset_ref", "split_ref", "baseline_ref", "method_ref", "evaluator_ref",
                    "primary_metric", "secondary_metrics", "metric_directions", "seeds", "resource_budget",
                    "controls", "min_effect", "promotion_conditions", "stop_conditions", "benchmark_context",
                    "generated_plan", "experimental_procedure", "statistical_plan"}
        if change.get("field_path", "").split(".", 1)[0] not in editable:
            return "ExplorationPlan targets an immutable protocol field"
        try:
            current = field_value(spec, change["field_path"])
        except (KeyError, TypeError, ValueError):
            return "ExplorationPlan field path cannot be resolved"
        if current == change.get("proposed_value"):
            return "ExplorationPlan does not change the target field"
        return None

    def _request_next_branch_decision(self, tree: dict, node: dict, hypothesis: dict,
                                     assessment: dict) -> None:
        """结束当前分支并继续已规划队列，按研究模式处理跨方向审批。"""
        hypothesis["status"] = ("CONTRADICTED" if assessment.get("scientific_status") == "CONTRADICTED"
                                else "INCONCLUSIVE")
        tree["current_hypothesis_id"] = None
        remaining = [item for item in tree["hypotheses"] if item.get("status") == "QUEUED"
                     and not self._hypothesis_resource_limit(item)]
        mode = (load_research_mode(self.root) or {}).get("mode")
        if mode == SOLUTION_OPTIMIZATION or (mode == INNOVATION and any(
                item["status"] == "QUEUED" for item in tree["hypotheses"])):
            node["decision_state"] = "APPLIED"
            self._write_run_dossier(experiment_directory(self.root, self.state, node), node, assessment=assessment,
                                    decision=node.get("research_decision"))
            self._record_dossier_written(tree, node)
            event = "NEXT_OPTIMIZATION_CANDIDATE" if mode == SOLUTION_OPTIMIZATION else "NEXT_INNOVATION_CANDIDATE"
            self._save(tree, event, hypothesis["hypothesis_id"])
            return
        if not remaining:
            self._finish(tree, "INCONCLUSIVE", "当前假设分支已结束，剩余候选暂不可执行")
            return
        allowed_refs = [*assessment.get("supporting_evidence_ids", []),
                        *assessment.get("contradicting_evidence_ids", [])]
        analysis_path = experiment_directory(self.root, self.state, node) / "analysis/error_analysis/analysis.json"
        if analysis_path.is_file():
            try:
                analysis = read_json(analysis_path)
                allowed_refs.extend(f"analysis:{item['finding_id']}" for item in analysis.get("findings", []))
            except (ContractError, OSError):
                pass
        dossier = {"run_id": node["run_id"], "hypothesis_id": hypothesis["hypothesis_id"],
                   "evidence_refs": allowed_refs, "assessment": assessment}
        selector = getattr(self.planner, "select_next_hypothesis", None)
        if callable(selector):
            try:
                selection = selector(
                    dossier, [_hypothesis_for_planner(item, status="QUEUED") for item in remaining],
                    [{"hypothesis_id": item.get("hypothesis_id"), "run_id": item.get("run_id"),
                      "status": item.get("status"), "failure_category": (item.get("failure") or {}).get("category")}
                     for item in tree["nodes"] if item.get("hypothesis_id")],
                    {"remaining_wall_seconds": int(remaining_seconds(self.state, self.task)),
                     "remaining_api_usd": self._remaining_api_usd(),
                     "remaining_experiment_cells": self.budget.get("max_experiment_cells", 24)
                     - tree["budget"]["cells_used"]},
                )
                selected = next((item for item in remaining
                                 if item["hypothesis_id"] == selection["hypothesis_id"]), None)
                if selected is None:
                    raise PlannerError("Planner 重新排序的目标不在 Manager 候选集合中")
                reason, refs = selection["reason"], selection["evidence_refs"]
            except (BudgetError, PlannerError) as error:
                selected = sorted(remaining, key=lambda item: (
                    -item["feasibility"]["score"], -item["discovery_value"]["score"],
                    item["expected_cost"]["wall_minutes"], item["hypothesis_id"]))[0]
                reason = f"Planner 备选重排暂不可用，待用户复核按可行性排序的候选 · {error}"
                refs = []
        else:
            selected = sorted(remaining, key=lambda item: (
                -item["feasibility"]["score"], -item["discovery_value"]["score"],
                item["expected_cost"]["wall_minutes"], item["hypothesis_id"]))[0]
            reason, refs = "当前分支已结束，建议由用户审查下一条预算内备选方向。", []
        decision = {
            "schema_version": 1, "decision_id": f"DEC-{node['run_id']}-switch",
            "trigger_run_id": node["run_id"], "source_hypothesis_id": hypothesis["hypothesis_id"],
            "proposed_action": "SWITCH_HYPOTHESIS", "target_hypothesis_id": selected["hypothesis_id"],
            "reason": reason, "evidence_refs": refs,
            "required_checks": ["BUDGET", "DATA_SOURCE", "PROTOCOL"],
            "user_approval_required": True, "status": "WAITING_HUMAN",
        }
        validate_artifact("research_decision", decision)
        node.setdefault("decision_history", []).append(node.get("research_decision"))
        node["research_decision"] = decision
        node["decision_state"] = "WAITING_HUMAN"
        tree["pending_decision"] = decision
        tree["status"] = "WAITING_HUMAN"
        tree["termination_reason"] = reason
        self._write_run_dossier(experiment_directory(self.root, self.state, node), node,
                                assessment=assessment, decision=decision)
        self._record_dossier_written(tree, node)
        self._save(tree, "USER_DECISION_REQUESTED", decision["decision_id"])

    def _prepare_derived_hypothesis(self, tree: dict, parent: dict, assessment: dict,
                                    decision: dict) -> str | None:
        """审核衍生候选的资源和来源，创新研究额外检查新颖性。"""
        optimization = (load_research_mode(self.root) or {}).get("mode") == SOLUTION_OPTIMIZATION
        candidate = decision.get("derived_hypothesis")
        if not isinstance(candidate, dict):
            return "SPAWN_HYPOTHESIS 缺少衍生假设"
        plan = read_json(self.root / "plan" / "research_plan.v1.json")
        evidence = []
        for path in (self.root / "literature" / "evidence.jsonl",
                     self.root / "literature" / "paper_evidence.jsonl"):
            if path.is_file():
                evidence.extend(json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
                                if line.strip())
        try:
            try:
                derived = ResearchPlanner._validate_hypothesis(
                    candidate, {row.get("evidence_id") or row.get("paper_id") for row in evidence},
                    self.brief, True, allow_unreferenced=optimization,
                )
            except (ContractError, PlannerError, ValueError) as error:
                return f"衍生假设未通过 Claim Contract 或结构校验 · {error}"
            if self.protocol is None:
                return "衍生假设缺少 ProtocolManagement，无法复核实验"
            if optimization and derived["candidate_experiment_id"] != GENERATED:
                return "衍生优化方案需要使用支持独立冻结数据和审核实验步骤的通用执行器"
            reviews = []
            revision_count = 0
            supplementary = False
            while not optimization:
                novelty = screen_innovation_novelty(
                    self.brief, derived, self.planner, self.protocol, evidence,
                    plan["literature_synthesis"], len(reviews) + 1, supplementary=supplementary,
                )
                record = {"iteration": len(reviews) + 1, **novelty}
                reviews.append(record)
                if novelty["decision"] == "INSUFFICIENT_EVIDENCE":
                    if not supplementary and novelty["search_status"] != "UNAVAILABLE":
                        record["supplementary_search"] = True
                        supplementary = True
                        continue
                    record["candidate_status"] = "PROVISIONAL_PASS"
                    record["comments"] += " 现有证据不足以裁定重复，继续审核可行性和数据来源。"
                    break
                if novelty["decision"] == "REVISE":
                    if revision_count >= 2:
                        return "衍生假设仍需实质修订，但已达到两次上限，需人工复核"
                    revised = self.planner.revise_innovation_idea(
                        self.brief, derived, novelty, [*novelty["related_works"], *evidence],
                    )
                    changed = _substantive_revision_fields(derived, revised)
                    record["changed_elements"] = changed
                    record["revision_reason"] = novelty["comments"]
                    if not changed:
                        return "衍生假设修订未改变研究问题、核心机制、预测或证伪条件，需人工复核"
                    derived = revised
                    revision_count += 1
                    supplementary = False
                    continue
                if novelty["decision"] in {"PASS", "PROVISIONAL_PASS"}:
                    break
                return "衍生假设被有直接机制证据的相关工作覆盖"
            feasibility = self.planner.assess_innovation_feasibility(
                self.brief, derived, **({"solution_optimization": True} if optimization else {}),
            )
            if feasibility["decision"] != "FEASIBLE":
                return "衍生假设未通过资源可行性门禁"
            derived["feasibility"] = {"score": feasibility["score"], "reason": feasibility["reason"]}
            derived["expected_cost"] = feasibility["expected_cost"]
            if len(tree["hypotheses"]) >= 8:
                return "当前 Research Tree 已达到衍生假设数量上限"
            if (feasibility["expected_cost"]["wall_minutes"] * 60 > remaining_seconds(self.state, self.task)
                    or feasibility["expected_cost"]["api_cost_usd"] > self._remaining_api_usd()
                    or self.budget.get("max_experiment_cells", 24) - tree["budget"]["cells_used"] < 2):
                return "衍生假设预计时间、费用或 Pilot 实验单元超出当前剩余预算"
            snapshot_path = self.root / "plan" / "dataset_constraints.json"
            sources = discover_sources(derived, evidence, plan["literature_synthesis"],
                                       constraints_snapshot=read_json(snapshot_path) if snapshot_path.is_file() else None,
                                       deadline=time.monotonic() + min(25, remaining_seconds(self.state, self.task)),
                                       task=self.task, byte_limit=int(float(self.brief.hard_constraints.get("max_dataset_gb", 1))
                                                      * 10**9))
            if optimization:
                selected_source = next((item for item in sources
                                        if item.get("source_id") and item.get("status") == "AVAILABLE"), None)
                selection = {"recommended_hypothesis_id": derived["hypothesis_id"],
                             "selected_dataset_source_id": selected_source["source_id"] if selected_source else None}
            else:
                try:
                    selection = self.planner.select_innovation_idea(
                        [derived], {derived["hypothesis_id"]: sources}, self.brief.budget, brief=self.brief,
                    )
                except PlannerError as error:
                    return f"衍生假设的数据源选择未通过 · {error}"
                if selection["recommended_hypothesis_id"] != derived["hypothesis_id"]:
                    return "衍生 Idea 的来源选择返回了错误假设"
                selected_source = next((item for item in sources
                                        if item.get("source_id") == selection["selected_dataset_source_id"]
                                        and item.get("status") == "AVAILABLE"), None)
            if selected_source is None:
                return "衍生假设没有通过来源可访问性和数据容量探测"
            freeze_dataset_source(derived, selected_source)
            derived.update(feasibility_status="FEASIBLE", revision_count=revision_count)
            checks = ["FEASIBILITY", "BUDGET", "DATA_SOURCE"]
            if optimization:
                derived.pop("novelty_status", None)
                checks.append("PROTOCOL")
            else:
                derived["novelty_status"] = ("PROVISIONAL" if novelty["decision"] == "PROVISIONAL_PASS"
                                             or record.get("candidate_status") == "PROVISIONAL_PASS" else "ACCEPTED")
                checks.insert(0, "NOVELTY_REVIEW")
            decision["derived_hypothesis"] = derived
            decision["derivation_review"] = {
                **({"novelty_reviews": reviews} if not optimization else {}), "feasibility": feasibility,
                "dataset_selection": selection, "selected_dataset_source": selected_source,
                "required_checks": checks,
            }
            decision["required_checks"] = list(dict.fromkeys([
                *(key for key in decision.get("required_checks", []) if not optimization or key != "NOVELTY_REVIEW"),
                *checks,
            ]))
            validate_artifact("hypothesis", derived)
            return None
        except (BudgetError, ContractError, PlannerError, OSError, TypeError, ValueError) as error:
            return f"衍生假设前置门禁未能完成 · {error}"

    def _write_run_dossier(self, directory: Path, node: dict, *, assessment: dict | None = None,
                           decision: dict | None = None, diagnostics: dict | None = None) -> dict:
        """把当前运行的诊断、失败和决策引用收敛为 Dossier 与唯一报告。"""
        summary = node.get("error_analysis", {})
        analysis_path = Path(summary.get("directory", "")) / "analysis.json"
        absolute_analysis = directory / analysis_path if summary else None
        analysis_ref = None
        if absolute_analysis and absolute_analysis.is_file():
            receipt_path = directory / Path(summary.get("artifact_receipt", ""))
            receipt = read_json(receipt_path) if receipt_path.is_file() else {}
            hashes = receipt.get("file_hashes", {})
            analysis_sha = hashes.get("analysis.json")
            if analysis_sha and sha256_file(absolute_analysis) == analysis_sha:
                analysis_ref = {"path": analysis_path.as_posix(),
                                "sha256": analysis_sha, "status": "COMPLETED"}
        run_directory = directory if "manifest.json" in node else Path(directory)
        tree = read_json(self.path) if self.path.is_file() else {}
        dossier_node = {**node, "research_id": node.get("research_id", tree.get("research_id"))}
        return write_experiment_dossier(run_directory, dossier_node, analysis_ref=analysis_ref,
                                        assessment=assessment or node.get("assessment"),
                                        decision=decision or node.get("research_decision"),
                                        failure=node.get("failure"))

    @staticmethod
    def _record_dossier_written(tree: dict, node: dict) -> None:
        """在研究树记录 Dossier 生成事件，只保存引用而不复制结果正文。"""
        if not any(item.get("event") == "DOSSIER_WRITTEN" and item.get("id") == node["run_id"]
                   for item in tree["events"]):
            tree["events"].append({"at": now_iso(), "event": "DOSSIER_WRITTEN", "id": node["run_id"]})

    def _pause_for_component(self, tree: dict, node: dict, directory: Path, error: BaseException,
                             *, budget: bool = False) -> None:
        """保留已核验运行并暂停树，等待分析、Planner 或预算条件恢复。"""
        failure = classify_failure("BUDGET_EXHAUSTED" if budget else "COMPONENT_PAUSED", error,
                                   attempt=1, max_attempts=1,
                                   component=None if budget else "analysis or Planner",
                                   scientific_result_available=node.get("status") == "VERIFIED",
                                   evidence_refs=[node["run_id"]])
        node["failure"] = failure
        node["status"] = "VERIFIED" if node.get("result") else "COMPONENT_PAUSED"
        tree["status"] = "BUDGET_PAUSED" if budget else "COMPONENT_PAUSED"
        tree["termination_reason"] = str(error)
        self._write_run_dossier(directory, node)
        self._record_dossier_written(tree, node)
        self._save(tree, "PAUSED_BUDGET" if budget else "PAUSED_COMPONENT", node["run_id"])


    def _maybe_explore(self, tree: dict, directory: Path, node: dict, diagnostics: dict) -> dict | None:
        if not diagnostics.get("exploration_questions"):
            return None
        review = node.get("exploration_review")
        if review is None:
            reviewer = getattr(self.planner, "plan_exploratory_analysis", None)
            if reviewer is None:
                return None
            try:
                review = reviewer(node["spec"], diagnostics)
            except (BudgetError, PlannerError) as error:
                review = {"decision": "SKIP", "reason": f"补充探索审核未完成 · {error}"}
            node["exploration_review"] = review
            self._save(tree, "EXPLORATION_REVIEWED", node["run_id"])
        if review["decision"] != "RUN":
            return {"status": "SKIPPED", "reason": review["reason"]}
        exploration = node.get("exploratory_analysis")
        if exploration is None:
            try:
                exploration = self.supervisor.explore_diagnostic(
                    tree["research_id"], node["spec"], directory, review, node["error_analysis"],
                    remaining_seconds(self.state, self.task),
                )
            except ExecutionError as error:
                if error.status == "FAILED_POLICY":
                    raise
                exploration = {"status": "UNAVAILABLE", "reason": str(error)}
            except (DataAnalysisError, BudgetError, OSError, ValueError) as error:
                exploration = {"status": "UNAVAILABLE", "reason": str(error)}
            node["exploratory_analysis"] = exploration
            self._save(tree, "EXPLORATION_FINISHED", node["run_id"])
        if exploration["status"] != "APPROVED":
            return exploration
        folder = directory / exploration["directory"]
        if not folder.resolve().is_relative_to(directory.resolve() / "analysis" / "exploratory"):
            raise ContractError("补充探索产物路径越界")
        read_approved_analysis(folder, expected_record_sha256=exploration["record_sha256"])
        with (folder / "answer.md").open(encoding="utf-8") as answer:
            return {"status": "APPROVED", "question": review["question"],
                    "evidence_refs": review["evidence_refs"], "findings": answer.read(6000),
                    "interpretation": "exploratory_only"}

    def _close_branch(self, tree: dict, hypothesis: dict) -> None:
        """结束没有足够证据继续的分支，允许切换候选。"""
        hypothesis["status"] = "INCONCLUSIVE"
        tree["current_hypothesis_id"] = None

    def _finish(self, tree: dict, status: str, reason: str) -> None:
        """冻结研究树终态和终止理由。"""
        for hypothesis in tree["hypotheses"]:
            if hypothesis["status"] in {"ACTIVE", "PROMISING"}:
                hypothesis["status"] = "INCONCLUSIVE"
        tree.update(status=status, termination_reason=reason, current_hypothesis_id=None)
        self._save(tree, status, tree["research_id"])

    def _save(self, tree: dict, event: str, identifier: str, *, details: dict | None = None) -> None:
        """将事件与状态写入同一个原子文件，避免两份日志失配。"""
        tree["protocol_revision_state"] = self.protocol_revision_state
        at = now_iso()
        tree["updated_at"] = at
        tree["events"].append({"at": at, "event": event, "id": identifier, **(details or {})})
        validate_artifact("research_tree", tree)
        write_json_atomic(self.path, tree)

    def _write_report(self, tree: dict) -> None:
        """复核已登记为 VERIFIED 的结果，再生成面向研究者的总览。"""
        for node in tree["nodes"]:
            if node.get("status") == "VERIFIED":
                result = self.supervisor.collect(experiment_directory(self.root, self.state, node), node["spec"])
                if result != node["result"]:
                    raise ExecutionError("FAILED_POLICY", "研究树中的结果与监督产物不一致")
        write_report(self.root, self.state, tree)

    def _write_claim_evidence(self, tree: dict) -> None:
        """写入 Claim 证据快照；REQUIRED 不一致时明确失败并留下诊断。"""
        if self.claim_contract == CLAIM_MODE_NOT_APPLICABLE:
            return
        if self.claim_contract == CLAIM_MODE_REQUIRED:
            if self.claim_registry is None:
                raise ContractError("Claim Evidence: REQUIRED 研究缺少冻结 Claim Registry")
            for hypothesis in tree.get("hypotheses", []):
                self._required_claim_entry(hypothesis, "Claim Evidence")
        elif self.claim_contract != CLAIM_MODE_LEGACY:
            raise ContractError(
                f"Claim Evidence: 未解析的 Claim Contract · {self.claim_contract!r}")
        try:
            snapshot = evaluate_tree(self.root, self.state, tree, self.claim_registry,
                                     mode=self.claim_contract)
            write_snapshot(self.root, snapshot)
            if self.claim_contract == CLAIM_MODE_REQUIRED and self.protocol is not None:
                self._reconcile_claim_outcome(tree, snapshot)
        except (ContractError, OSError, KeyError, TypeError, ValueError) as error:
            if self.claim_contract == CLAIM_MODE_REQUIRED:
                raise ContractError(f"Claim Evidence 生成失败 · {error}") from error
            # 历史 LEGACY 运行保留可恢复执行，但把失败原因写入 Research Tree 事件。
            self._save(tree, "CLAIM_EVIDENCE_FAILED", tree.get("research_id") or "research",
                       details={"reason": str(error)[:500]})

    def _reconcile_claim_outcome(self, tree: dict, snapshot: dict) -> None:
        """防止 Planner 成功终态与确定性 Claim Evidence 冲突；只降级为证据不足或反驳。"""
        if tree.get("status") != "FEASIBILITY_COMPLETE":
            return
        evidence_statuses = {
            item["hypothesis_id"]: item["status"] for item in snapshot.get("hypotheses", [])
        }
        supported = {key for key, value in evidence_statuses.items() if value == "SUPPORTED"}
        confirmed = {item["hypothesis_id"] for item in tree.get("hypotheses", [])
                     if item.get("status") == "CONFIRMED_WITHIN_SCOPE"}
        if (confirmed and confirmed <= supported) or (not confirmed and supported):
            return
        for hypothesis in tree.get("hypotheses", []):
            if hypothesis.get("status") != "CONFIRMED_WITHIN_SCOPE":
                continue
            evidence_status = evidence_statuses.get(hypothesis["hypothesis_id"])
            hypothesis["status"] = (
                "CONTRADICTED" if evidence_status == "CONTRADICTED" else "INCONCLUSIVE")
        tree["status"] = "INCONCLUSIVE"
        tree["termination_reason"] = "确定性 Claim Evidence 未支持确认性结论，研究不能以成功终态结束。"
        self._save(tree, "CLAIM_EVIDENCE_BLOCKED_CONCLUSION", tree["research_id"])


def _render_derived_hypothesis(hypothesis: dict, audit: dict) -> str:
    """生成衍生假设的最小人读摘要，指回结构化 Research Tree 状态。"""
    return "\n".join([
        f"# {hypothesis['hypothesis_id']} · 衍生假设", "",
        f"父假设：{hypothesis['parent_hypothesis_id']}",
        f"触发运行：{hypothesis['derived_from']['run_id']}",
        f"观察依据：{', '.join(hypothesis['derived_from']['finding_refs'])}", "",
        "## 假设", "", hypothesis["claim"], "", "## 机制", "", hypothesis["mechanism"], "",
        "## 预测与证伪", "", *[f"- 预测：{item}" for item in hypothesis["predictions"]],
        *[f"- 证伪：{item}" for item in hypothesis["falsification_criteria"]], "",
        "## 审查状态", "",
        *([f"- 新颖性：{hypothesis['novelty_status']}"] if hypothesis.get("novelty_status") else []),
        f"- 可行性：{hypothesis['feasibility_status']}",
        f"- DatasetAudit：{audit['audit']['feasibility']['verdict']} · {audit['audit']['feasibility']['reason']}",
        "",
    ])


def _assessment_action(action: str, experiment_kind: str, scientific_status: str) -> str:
    """映射树级允许动作到既有 RunAssessment 与 DecisionPolicy 兼容动作。"""
    return {
        "RUN_CONFIRMATION": "RUN_CONFIRMATION",
        "RETRY_SAME_PROTOCOL": "REPAIR_AND_RETRY",
        "REVISE_EXPERIMENT": "REVISE_EXPERIMENT",
        "RUN_ADDITIONAL_EVIDENCE": ("PROMOTE_TO_FEASIBILITY"
                                     if experiment_kind == "PILOT" and scientific_status == "PRELIMINARY_SUPPORT"
                                     else "REVISE_EXPERIMENT" if experiment_kind == "PILOT"
                                     else "TERMINATE_INCONCLUSIVE"),
        "SWITCH_HYPOTHESIS": "SWITCH_HYPOTHESIS",
        "TERMINATE_BRANCH": "TERMINATE_INCONCLUSIVE",
    }[action]


def _budget_limited_hypothesis(hypothesis: dict) -> bool:
    """新运行按结构化的预算缺口恢复，旧运行兼容历史原因记录。"""
    return bool(hypothesis.get("required_seconds") or hypothesis.get("required_cells")
                or _budget_limited_reason(str(hypothesis.get("failure_reason", ""))))


def _budget_limited_reason(reason: str) -> bool:
    """仅重新激活通过运行时长、费用或实验单元增量能解除的限制。"""
    if "容量" in reason or "字节" in reason:
        return False
    markers = ("预计需要", "预计耗时", "剩余时间", "预计 API 费用", "剩余 API 预算", "剩余 API 费用",
               "剩余费用", "数据集容量", "容量上限", "至少需要", "个实验单元，剩余", "超过任务预算")
    return any(marker in reason for marker in markers)


def _diagnostic_rows(folder: Path, receipt: dict, name: str) -> list[dict]:
    if name not in receipt["file_hashes"]:
        return []
    with (folder / name).open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]
