"""在 EXP 中维护单活跃假设、预算与可恢复的实验进度。"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Callable

from ..analysis.error_analysis import ErrorAnalysisService
from ..analysis.research_result_adapter import ResearchResultError
from ..analysis.service import DataAnalysisError
from ..contracts.loader import ContractError, now_iso, read_json, sha256_file, validate_artifact, write_json_atomic
from ..supervisor.analysis_artifact_gate import read_approved_analysis
from .budget import BudgetError, BudgetExhausted, CallRetryExhausted, remaining_seconds
from .catalog import experiment_entry
from .execution import ExecutionError, SupervisorAdapter
from .dataset_audit import load_innovation_dataset_audit
from .intent import INNOVATION, load_research_mode
from .layout import experiment_directory
from .literature_refs import benchmark_rows
from .models import ResearchBrief
from .policy import DecisionPolicy, PlannerRecommendationPolicy, TransitionError
from .planner import PlannerError, ResearchPlanner
from .protocol_management import (ProtocolChangeRequested, ProtocolManagement, digest, field_value, issue,
                                 normalize_change_request)
from .report import write_report
from .resources import GENERATED, generated_entry

TERMINAL = {"FEASIBILITY_COMPLETE", "BUDGET_EXHAUSTED", "CONDITIONS_LIMITED", "INCONCLUSIVE", "PROTOCOL_BLOCKED"}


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
        self.error_analysis = error_analysis or ErrorAnalysisService()
        self.path = self.root / "research" / "tree.json"
        self.budget = task["budget"]

    def run(self) -> dict:
        """恢复或初始化研究树，按预算推进，直到形成可行性结论。"""
        plan = read_json(self.root / "plan" / "research_plan.v1.json")
        validate_artifact("research_plan", plan)
        tree = read_json(self.path) if self.path.exists() else self._initialize(plan)
        validate_artifact("research_tree", tree)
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
            hypothesis_id = tree.get("current_hypothesis_id")
            if hypothesis_id:
                hypothesis = next(item for item in tree["hypotheses"]
                                  if item["hypothesis_id"] == hypothesis_id)
                hypothesis.update(status="INFEASIBLE_RESOURCE", failure_reason=f"资源预算耗尽 · {error}")
                tree["current_hypothesis_id"] = None
            self._finish(tree, "BUDGET_EXHAUSTED", str(error))
        self._write_report(tree)
        return tree

    def _advance(self, tree: dict) -> None:
        """推进实验队列，等待中的实验优先从检查点恢复。"""
        while tree["status"] not in TERMINAL:
            if not tree["current_hypothesis_id"]:
                hypothesis = next((h for h in tree["hypotheses"] if h["status"] == "QUEUED"), None)
                if hypothesis is None:
                    blocked = any(item["status"] == "BLOCKED_PROTOCOL" for item in tree["hypotheses"])
                    verified = any(item.get("status") == "VERIFIED" for item in tree["nodes"])
                    if blocked and not verified:
                        self._finish(tree, "PROTOCOL_BLOCKED", "未形成可执行的协议，假设未完成检验")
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
                if self.protocol and not self._review_evaluation(tree, hypothesis):
                    continue
                hypothesis["status"] = "ACTIVE"
                self._save(tree, "HYPOTHESIS_ACTIVATED", hypothesis["hypothesis_id"])
            hypothesis = next(h for h in tree["hypotheses"] if h["hypothesis_id"] == tree["current_hypothesis_id"])
            nodes = [n for n in tree["nodes"] if n.get("hypothesis_id") == hypothesis["hypothesis_id"]]
            previous = nodes[-1] if nodes else None
            if previous and previous["status"] in {"PLANNED", "RUNNING", "VERIFIED"} and not previous.get("assessment"):
                node = previous
            else:
                kind = "CONFIRMATION" if hypothesis["status"] == "PROMISING" else "PILOT"
                node = self._reserve(tree, hypothesis, kind, previous)
                if node is None:
                    if tree["status"] in TERMINAL:
                        break
                    continue
            self._execute(tree, hypothesis, node)

    def _initialize(self, plan: dict) -> dict:
        """按证据、成本及可准备的内置或通用资源筛选候选。"""
        budget = self.budget
        recommendation = read_json(self.root / "plan" / "recommendation.json")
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
                entry and spec["related_evidence_ids"]
                and entry["dataset_ref"] in spec["dataset_candidates"]
                and entry["baseline_ref"] in spec["baseline_candidates"]
                and set(entry["method_refs"]) & set(spec["method_candidates"])
                and set(entry["metrics"]) & set(spec["metric_candidates"])
                and max_dataset_bytes >= entry.get("dataset_bytes", 1)
                and cost["wall_minutes"] <= remaining_wall_minutes
                and cost["api_cost_usd"] <= remaining_api_usd
            )
            hypothesis = {**spec, "node_type": "HYPOTHESIS", "parent_id": plan["research_id"],
                          "status": "INFEASIBLE_RESOURCE" if resource_limits else "QUEUED" if viable else "UNVIABLE"}
            if resource_limits:
                hypothesis["failure_reason"] = "资源预估超过任务边界 · " + "；".join(resource_limits)
            elif not viable:
                hypothesis["failure_reason"] = "缺少可调度的已登记实验能力、数据、指标或关联证据"
            hypotheses.append(hypothesis)
        hypotheses.sort(key=lambda h: (
            h["hypothesis_id"] != recommendation["recommended_hypothesis_id"],
            -h["feasibility"]["score"], -h["discovery_value"]["score"],
            -h["performance_value"]["score"], h["expected_cost"]["wall_minutes"], h["hypothesis_id"],
        ))
        tree = {
            "schema_version": 1, "research_id": plan["research_id"], "research_question": plan["research_question"],
            "status": "RESEARCHING", "current_hypothesis_id": None, "hypotheses": hypotheses,
            "nodes": [{"node_type": "RESEARCH_ROOT", "node_id": plan["research_id"]}],
            "budget": {"cells_used": 0, "limits": budget}, "events": [],
        }
        self._save(tree, "RESEARCH_INITIALIZED", plan["research_id"])
        return tree

    def _reserve(self, tree: dict, hypothesis: dict, kind: str, previous: dict | None) -> dict | None:
        """验证 Pilot 或确认实验，原子预留配对训练单元。"""
        if self.protocol and not hypothesis.get("evaluation_review") and not self._review_evaluation(tree, hypothesis):
            return None
        limits = tree["budget"]
        remaining_cells = self.budget.get("max_experiment_cells", 24) - limits["cells_used"]
        minimum_cells = 6 if kind == "CONFIRMATION" else 2
        if remaining_seconds(self.state, self.task) < 5:
            self._mark_resource_infeasible(tree, hypothesis, "剩余时间不足以运行下一个配对实验")
            self._finish(tree, "BUDGET_EXHAUSTED", "剩余时间不足以运行下一个配对实验")
            return None
        if remaining_cells < minimum_cells:
            self._mark_resource_infeasible(
                tree, hypothesis, f"该阶段至少需要 {minimum_cells} 个实验单元，剩余 {remaining_cells} 个"
            )
            return None
        experiment_id = f"EXP{len(tree['nodes']):03d}-{hypothesis['hypothesis_id']}"
        available = {**self.budget, "remaining_experiment_cells": remaining_cells,
                     "remaining_wall_seconds": int(remaining_seconds(self.state, self.task))}
        brief = ResearchBrief(self.brief.research_question, self.brief.domain,
                              available, self.brief.hard_constraints, self.brief.background)
        observed = [node for node in tree["nodes"] if node.get("hypothesis_id") == hypothesis["hypothesis_id"]
                    and (node.get("result_visibility") or node.get("assessment"))]
        raw_request = (previous and (previous.get("amendment_request")
                                     or (previous.get("assessment") or {}).get("protocol_change_request")))
        request = None
        if self.protocol and raw_request:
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
        feedback = None
        review_previous = previous
        mode = load_research_mode(self.root)
        dataset_audit = None
        if kind == "PILOT" and mode and mode["mode"] == INNOVATION:
            try:
                verified_audit = load_innovation_dataset_audit(self.root, hypothesis, require_suitable=True)
            except (DataAnalysisError, OSError, ValueError) as error:
                raise PlannerError(f"Pilot 设计前无法复核所选 Idea 的数据质量审核 · {error}") from error
            dataset_audit = {
                "statistics": verified_audit["statistics"],
                "feasibility": verified_audit["audit"]["feasibility"],
                "source": {key: verified_audit["resource"].get(key) for key in
                           ("source", "revision", "license", "bytes", "sha256")},
            }
        while True:
            options = {"previous_assessment": previous and previous.get("assessment"),
                       "benchmark_evidence": evidence, "dataset_audit": dataset_audit}
            if self.protocol and (feedback or request):
                options["protocol_feedback"] = feedback or {
                    "change_request": request,
                    **({"worker_request": request} if request["requested_by"] == "worker" else {}),
                }
            try:
                spec = self.planner.design_pilot(brief, hypothesis, tree["research_id"], [entry], experiment_id,
                                                 kind, previous and previous.get("spec"), **options)
            except (PlannerError, ContractError) as exc:
                if not self.protocol:
                    raise
                if request:
                    self._mark_protocol_blocked(tree, hypothesis, {
                        "verdict": "NEEDS_REVISION", "reason": f"Planner 无法落实协议变更请求 · {exc}",
                    })
                    return None
                field_path = getattr(exc, "field_path", "experiment")
                review = {"kind": "experiment", "verdict": "NEEDS_REVISION", "reason": str(exc),
                          "issues": [{"field": field_path, "reason": str(exc),
                                      "action": "按反馈修订实验协议"}]}
                feedback = self._revision_feedback(tree, hypothesis, review)
                if feedback is None:
                    self._mark_protocol_blocked(tree, hypothesis, {
                        "verdict": "NEEDS_REVISION", "reason": "Planner 无法生成合规草案，实验协议修订次数已用尽",
                    })
                    return None
                continue
            if not self.protocol:
                cells = self._validate_spec(spec, hypothesis, previous)
                break
            problems = []
            cells = 0
            try:
                cells = self._validate_spec(spec, hypothesis, previous)
            except (ValueError, KeyError, PlannerError) as exc:
                problems.append(issue(getattr(exc, "field_path", "experiment"), str(exc),
                                      "按当前假设、配对约束和已审评价规范修订"))
            if (not problems and (cells > remaining_cells
                                  or spec["resource_budget"]["max_wall_seconds"]
                                  > remaining_seconds(self.state, self.task))):
                limits = []
                if cells > remaining_cells:
                    limits.append(f"需要 {cells} 个实验单元，剩余 {remaining_cells} 个")
                if spec["resource_budget"]["max_wall_seconds"] > remaining_seconds(self.state, self.task):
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
            feedback = self.protocol.experiment(spec, hypothesis, evaluation, evidence, problems,
                                                review_previous, observed)
            if feedback["verdict"] == "APPROVED":
                spec["protocol_binding"] = self.protocol.bind(self.protocol.charter(), evaluation, feedback)
                break
            if feedback["verdict"] == "HUMAN_REVIEW_REQUIRED":
                self._mark_protocol_blocked(tree, hypothesis, feedback)
                return None
            if request:
                revisions = int(request.get("review_revisions", 0))
                if revisions >= 2:
                    self._mark_protocol_blocked(tree, hypothesis, {
                        "verdict": "NEEDS_REVISION",
                        "reason": f"协议变更 {request['field_path']} 经两次修订仍未通过审核",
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
            feedback = self._revision_feedback(tree, hypothesis, feedback)
            if feedback is None:
                self._mark_protocol_blocked(tree, hypothesis, {
                    "verdict": "NEEDS_REVISION", "reason": "同一协议位置已达到两次自动修订上限",
                    "issues": [],
                })
                return None
        if (cells > remaining_cells
                or spec["resource_budget"]["max_wall_seconds"] > remaining_seconds(self.state, self.task)):
            limits = []
            if cells > remaining_cells:
                limits.append(f"需要 {cells} 个实验单元，剩余 {remaining_cells} 个")
            if spec["resource_budget"]["max_wall_seconds"] > remaining_seconds(self.state, self.task):
                limits.append(f"预计需要 {spec['resource_budget']['max_wall_seconds']} 秒，"
                              f"剩余 {int(remaining_seconds(self.state, self.task))} 秒")
            self._mark_resource_infeasible(tree, hypothesis, "；".join(limits))
            return None
        limits["cells_used"] += cells
        node = {
            "node_type": "EXPERIMENT", "node_id": experiment_id,
            "parent_id": previous["node_id"] if previous else hypothesis["hypothesis_id"],
            "hypothesis_id": hypothesis["hypothesis_id"], "status": "PLANNED",
            "run_id": f"{tree['research_id']}-{experiment_id}-R01", "spec": spec,
        }
        if kind == "CONFIRMATION":
            node["pilot_run_id"] = previous.get("pilot_run_id", previous["run_id"])
        tree["nodes"].append(node)
        self._save(tree, "EXPERIMENT_RESERVED", experiment_id)
        return node

    def _review_evaluation(self, tree: dict, hypothesis: dict, request: dict | None = None) -> bool:
        """先审评价能力与适用性，再按字段位置限制协议生成阶段的修订。"""
        evidence = self._benchmark_evidence(hypothesis)
        fields = ("node_type", "parent_id", "status", "evaluation_review", "protocol_review")
        if request:
            original = {key: value for key, value in hypothesis.items() if key not in fields}
            try:
                revised = self.planner.revise_evaluation(original, request, self.brief)
            except (PlannerError, ContractError, ValueError) as exc:
                self._mark_protocol_blocked(tree, hypothesis, {"verdict": "NEEDS_REVISION", "reason": str(exc)})
                return False
            hypothesis.update(revised)
            self._save(tree, "EVALUATION_REVISED", hypothesis["hypothesis_id"])
        review = self.protocol.evaluation(hypothesis, self._entry(hypothesis), evidence,
                                          self.supervisor.evaluators)
        while review["verdict"] == "NEEDS_REVISION" and hypothesis["candidate_experiment_id"] == GENERATED:
            if request:
                feedback = review
            else:
                feedback = self._revision_feedback(tree, hypothesis, review)
                if feedback is None:
                    break
            original = {key: value for key, value in hypothesis.items() if key not in fields}
            try:
                revised = self.planner.revise_evaluation(original, feedback, self.brief)
            except (PlannerError, ContractError, ValueError) as exc:
                review = {**review, "reason": str(exc), "issues": feedback.get("issues", review["issues"])}
                if request:
                    break
                continue
            hypothesis.update(revised)
            self._save(tree, "EVALUATION_REVISED", hypothesis["hypothesis_id"])
            review = self.protocol.evaluation(hypothesis, self._entry(hypothesis), evidence,
                                              self.supervisor.evaluators)
        if review["verdict"] == "APPROVED":
            hypothesis["evaluation_review"] = {"path": review["path"], "sha256": digest(review)}
            self._save(tree, "EVALUATION_APPROVED", hypothesis["hypothesis_id"])
            return True
        self._mark_protocol_blocked(tree, hypothesis, review)
        return False

    def _mark_protocol_blocked(self, tree: dict, hypothesis: dict, review: dict) -> None:
        """暂缓当前假设并保留退修理由，让其他可执行候选继续。"""
        hypothesis.update(status="BLOCKED_PROTOCOL", protocol_review={
            "reason": review["reason"], "verdict": review["verdict"], "path": review.get("path"),
        })
        tree["current_hypothesis_id"] = None
        self._save(tree, "PROTOCOL_BLOCKED", hypothesis["hypothesis_id"])

    def _mark_resource_infeasible(self, tree: dict, hypothesis: dict, reason: str) -> None:
        """将预算不可行记录为假设方向的终止条件，而不反驳科学主张。"""
        hypothesis.update(status="INFEASIBLE_RESOURCE", failure_reason="资源约束 · " + reason)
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
    def _revision_keys(review: dict) -> list[str]:
        """以协议类型和字段位置区分需要修正的独立问题。"""
        kind = review.get("kind", "experiment")
        fields = {".".join(part.strip() for part in item["field"].split(".") if part.strip())
                  for item in review.get("issues", []) if isinstance(item.get("field"), str)}
        return [f"{kind}:{field}" for field in sorted(fields) if field]

    def _revision_feedback(self, tree: dict, hypothesis: dict, review: dict) -> dict | None:
        """为当前尚未达到两次上限的问题计入一次 Planner 修订。"""
        attempts = hypothesis.setdefault("protocol_revision_attempts", {})
        eligible = [key for key in self._revision_keys(review) if attempts.get(key, 0) < 2]
        if not eligible:
            return None
        for key in eligible:
            attempts[key] = attempts.get(key, 0) + 1
        allowed_fields = {key.split(":", 1)[1] for key in eligible}
        feedback = {**review, "issues": [item for item in review.get("issues", [])
                                          if item.get("field") in allowed_fields]}
        self._save(tree, "PROTOCOL_REVISION_REQUESTED", hypothesis["hypothesis_id"])
        return feedback

    def _record_amendment(self, tree: dict, hypothesis: dict, request: dict,
                          base_spec: dict, base_version: int) -> dict:
        """记录独立于协议生成的 Amendment，并拒绝第三次完全相同的字段修改。"""
        normalized = normalize_change_request(request, request.get("requested_by", "planner"), base_version)
        if normalized["base_version"] != base_version:
            raise ContractError("协议变更请求基于过期版本，请按当前版本重新提交")
        editable = {"dataset_ref", "split_ref", "baseline_ref", "method_ref", "evaluator_ref",
                    "primary_metric", "secondary_metrics", "metric_directions", "seeds", "resource_budget",
                    "controls", "min_effect", "promotion_conditions", "stop_conditions", "benchmark_context",
                    "generated_plan"}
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
        return benchmark_rows(path, self.root / "literature" / "evidence.jsonl",
                              hypothesis["related_evidence_ids"])

    def _validate_spec(self, spec: dict, hypothesis: dict, previous: dict | None) -> int:
        """核对本次假设冻结的数据、方法、划分和评价口径。"""
        entry = self._entry(hypothesis)
        if not entry:
            raise PlannerError("当前假设没有可执行的登记资源", "executor_id")
        if spec["executor_id"] != hypothesis["candidate_experiment_id"]:
            raise PlannerError("实验方案更改了假设登记的执行器", "executor_id")
        for field in ("dataset_ref", "split_ref", "baseline_ref", "evaluator_ref"):
            if spec[field] != entry[field]:
                raise PlannerError(f"{field} 与登记资源不一致", field)
        if spec["method_ref"] not in entry["method_refs"]:
            raise PlannerError("method_ref 与登记资源不一致", "method_ref")
        if spec.get("task_type", entry["task_type"]) != entry["task_type"]:
            raise PlannerError("任务类型与登记资源不一致", "task_type")
        if spec["dataset_ref"] not in hypothesis.get("dataset_candidates", []):
            raise PlannerError("数据集未列入假设候选", "dataset_ref")
        if spec["baseline_ref"] not in hypothesis.get("baseline_candidates", []):
            raise PlannerError("基线未列入假设候选", "baseline_ref")
        if spec["executor_id"] == GENERATED and spec.get("generated_plan") != hypothesis.get("generated_plan"):
            raise PlannerError("generated_plan 与已审核的评价方案不一致", "generated_plan")
        metrics = [spec["primary_metric"], *spec["secondary_metrics"]]
        seeds = spec["seeds"]
        policy = spec["resource_budget"]
        confirmation = spec["experiment_kind"] == "CONFIRMATION"
        if policy["max_wall_seconds"] < entry["minimum_wall_seconds"]:
            raise PlannerError("实验时间低于执行器的最低运行要求", "resource_budget.max_wall_seconds")
        for metric in metrics:
            if spec.get("metric_directions", entry["metric_directions"]).get(metric) != entry["metric_directions"].get(metric):
                raise PlannerError(f"{metric} 的方向与登记定义不一致", f"metric_directions.{metric}")
            if metric not in entry["metrics"]:
                field = "primary_metric" if metric == spec["primary_metric"] else "secondary_metrics"
                raise PlannerError(f"{metric} 未由登记评价器支持", field)
            if metric not in hypothesis["metric_candidates"]:
                field = "primary_metric" if metric == spec["primary_metric"] else "secondary_metrics"
                raise PlannerError(f"{metric} 未列入假设评价候选", field)
        if spec["method_ref"] not in hypothesis.get("method_candidates", []):
            raise PlannerError("候选方法未列入假设", "method_ref")
        if len(set(metrics)) != len(metrics):
            raise PlannerError("主要指标和次要指标不能重复", "secondary_metrics")
        if len(set(seeds)) != len(seeds) or any(not 0 <= seed < 2**32 for seed in seeds):
            raise PlannerError("随机种子必须唯一且为无符号 32 位整数", "seeds")
        if not (3 <= len(seeds) <= 5 if confirmation else len(seeds) == 1):
            raise PlannerError("Pilot 需要一个种子，确认需要三至五个种子", "seeds")
        if policy["max_evaluator_calls"] != len(metrics):
            raise PlannerError("评价器调用数必须等于指标数", "resource_budget.max_evaluator_calls")
        for key in ("same_data_split", "paired_seed"):
            if spec["controls"].get(key) is not True:
                raise PlannerError(f"配对实验必须启用 {key}", f"controls.{key}")
        if confirmation:
            pilot = previous["spec"]
            comparable = ("dataset_ref", "split_ref", "baseline_ref", "evaluator_ref",
                          "method_ref", "primary_metric", "secondary_metrics", "min_effect",
                          "promotion_conditions", "benchmark_context", "generated_plan")
            for field in comparable:
                if spec.get(field) != pilot.get(field):
                    raise PlannerError("确认实验必须沿用 Pilot 的方法、数据与指标", field)
            if seeds[0] != pilot["seeds"][0]:
                raise PlannerError("确认实验首个种子必须沿用 Pilot", "seeds")
        return len(seeds) * 2

    def _execute(self, tree: dict, hypothesis: dict, node: dict) -> None:
        """仅将 Supervisor 批准并复核过的结果交给 Planner。"""
        spec = node["spec"]
        directory = experiment_directory(self.root, self.state, node)
        try:
            if node["status"] == "PLANNED" and not directory.exists():
                if self.protocol:
                    if not spec.get("protocol_binding"):
                        node.update(status="DRAFT_SUPERSEDED", error="旧草案尚未审核，等待重新起草")
                        tree["budget"]["cells_used"] -= len(spec["seeds"]) * 2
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
                else:
                    result = self.supervisor.execute(tree["research_id"], spec, directory)
            else:
                result = self.supervisor.collect(directory, spec)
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
            hypothesis.update(status="FAILED_CONDITIONS", failure_reason=str(error))
            tree["current_hypothesis_id"] = None
            self._save(tree, "CALL_RETRY_EXHAUSTED", node["run_id"])
            return
        except BudgetError as error:
            node.update(status="FAILED_ENGINEERING", error=str(error))
            self._save(tree, node["status"], node["run_id"])
            raise
        except (ExecutionError, ContractError, OSError) as error:
            node["status"] = getattr(error, "status", "FAILED_ENGINEERING")
            node["error"] = str(error)
            if node["status"] == "FAILED_CONDITIONS":
                hypothesis.update(status="FAILED_CONDITIONS", failure_reason=str(error))
                tree["current_hypothesis_id"] = None
                self._save(tree, node["status"], node["run_id"])
                return
            failures = sum(n.get("hypothesis_id") == hypothesis["hypothesis_id"]
                           and n.get("status") in {"FAILED_ENGINEERING", "TIMED_OUT"} for n in tree["nodes"])
            retry_limit = min(5, max(0, int(self.budget.get("max_retries_per_stage", 2))))
            if node["status"] in {"FAILED_POLICY", "QUARANTINED"} or failures > retry_limit:
                if node["status"] in {"FAILED_ENGINEERING", "TIMED_OUT"}:
                    hypothesis.update(
                        status="FAILED_CONDITIONS",
                        failure_reason=(f"实验环境或训练条件连续失败 {failures} 次，"
                                        f"最后条件：{node['error']}"),
                    )
                    tree["current_hypothesis_id"] = None
                else:
                    self._close_branch(tree, hypothesis)
            self._save(tree, node["status"], node["run_id"])
            return
        if result.get("verification_status") != "VERIFIED":
            raise ExecutionError("FAILED_POLICY", "Supervisor 尚未核验实验结果")
        if node["status"] != "VERIFIED":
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
        if assessment_path.is_file():
            assessment = read_json(assessment_path)
            validate_artifact("run_assessment", assessment)
        else:
            diagnostics, exploration = self._analyze_verified_run(tree, directory, node)
            assessment = self.planner.analyze_experiment(spec, result, {
                "hypothesis": hypothesis, "background": self.brief.background,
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
        if (assessment.get("verification_status") != "VERIFIED"
                or assessment.get("run_id") != node["run_id"]
                or assessment.get("experiment_id") != spec["experiment_id"]
                or assessment.get("metrics") != result["metrics"]
                or not set(assessment["supporting_evidence_ids"] + assessment["contradicting_evidence_ids"])
                <= set(result["evaluation_ids"])):
            raise ExecutionError("FAILED_POLICY", "科学评估与核验结果不一致")
        try:
            transition = self.decision_policy.decide(spec, assessment)
        except TransitionError as exc:
            raise PlannerError(str(exc)) from exc
        if not assessment_path.is_file():
            write_json_atomic(assessment_path, assessment)
        node["assessment"] = assessment
        hypothesis["status"] = transition.hypothesis_status
        if transition.tree_status:
            self._finish(tree, transition.tree_status, transition.termination_reason or transition.action)
            return
        if transition.hypothesis_status in {"INCONCLUSIVE", "CONTRADICTED"}:
            tree["current_hypothesis_id"] = None
        self._save(tree, "ASSESSMENT_APPLIED", node["run_id"])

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
                    raise ExecutionError("FAILED_POLICY", f"误差分析无法复核实验产物 · {error}") from error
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
                "issues": _diagnostic_rows(folder, receipt, "issues.jsonl"),
                "cases": _diagnostic_rows(folder, receipt, "cases.jsonl"),
                "factors": _diagnostic_rows(folder, receipt, "factors.jsonl"),
            }
            return diagnostics, self._maybe_explore(tree, directory, node, diagnostics)
        except ContractError as error:
            raise ExecutionError("FAILED_POLICY", f"分析产物未通过核验 · {error}") from error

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

    def _save(self, tree: dict, event: str, identifier: str) -> None:
        """将事件与状态写入同一个原子文件，避免两份日志失配。"""
        at = now_iso()
        tree["updated_at"] = at
        tree["events"].append({"at": at, "event": event, "id": identifier})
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


def _diagnostic_rows(folder: Path, receipt: dict, name: str) -> list[dict]:
    if name not in receipt["file_hashes"]:
        return []
    with (folder / name).open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]
