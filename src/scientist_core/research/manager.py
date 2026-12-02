"""在 EXP 中维护单活跃假设、预算与可恢复的实验进度。"""
from __future__ import annotations

from pathlib import Path
from typing import Callable

from ..contracts.loader import ContractError, now_iso, read_json, validate_artifact, write_json_atomic
from .budget import BudgetError, BudgetExhausted, remaining_seconds
from .catalog import experiment_entry
from .execution import ExecutionError, SupervisorAdapter
from .layout import experiment_directory
from .literature_refs import benchmark_rows
from .models import ResearchBrief
from .policy import DecisionPolicy, PlannerRecommendationPolicy, TransitionError
from .planner import PlannerError, ResearchPlanner
from .protocol_management import ProtocolChangeRequested, ProtocolManagement, digest, issue
from .report import write_report
from .resources import GENERATED, generated_entry

TERMINAL = {"FEASIBILITY_COMPLETE", "BUDGET_EXHAUSTED", "INCONCLUSIVE", "PROTOCOL_BLOCKED"}


class ExperimentManager:
    """维护研究进度；研究判断通过可替换策略接口应用 Planner 建议。"""

    def __init__(self, root: Path, state: dict, task: dict, planner: ResearchPlanner,
                 supervisor: SupervisorAdapter, decision_policy: DecisionPolicy | None = None,
                 on_event: Callable[[dict], None] | None = None,
                 protocol: ProtocolManagement | None = None) -> None:
        """绑定实验服务、进度回调以及默认采用 Planner 建议的决策策略。"""
        self.root = root.resolve()
        self.state, self.task = state, task
        self.brief = ResearchBrief.from_task(task)
        self.planner, self.supervisor = planner, supervisor
        self.decision_policy = decision_policy or PlannerRecommendationPolicy()
        self.on_event = on_event
        self.protocol = protocol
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
            self._advance(tree)
        except BudgetExhausted as error:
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
                    else:
                        self._finish(tree, "INCONCLUSIVE", "候选已用尽，未达到确认标准")
                    break
                if self.protocol and not self._review_evaluation(tree, hypothesis):
                    continue
                hypothesis["status"] = "ACTIVE"
                tree["current_hypothesis_id"] = hypothesis["hypothesis_id"]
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
        for spec in plan["hypotheses"]:
            validate_artifact("hypothesis", spec)
            entry = self._entry(spec)
            cost = spec["expected_cost"]
            max_dataset_bytes = float(self.brief.hard_constraints.get("max_dataset_gb", 1)) * 1e9
            viable = bool(
                entry and spec["related_evidence_ids"]
                and entry["dataset_ref"] in spec["dataset_candidates"]
                and entry["baseline_ref"] in spec["baseline_candidates"]
                and set(entry["method_refs"]) & set(spec["method_candidates"])
                and set(entry["metrics"]) & set(spec["metric_candidates"])
                and max_dataset_bytes >= entry.get("dataset_bytes", 1)
                and cost["wall_minutes"] <= remaining_seconds(self.state, self.task) / 60
                and cost["api_cost_usd"] <= budget["max_cost_usd"]
            )
            hypotheses.append({**spec, "node_type": "HYPOTHESIS", "parent_id": plan["research_id"],
                               "status": "QUEUED" if viable else "UNVIABLE"})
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
        if remaining_cells < (6 if kind == "CONFIRMATION" else 2) or remaining_seconds(self.state, self.task) < 5:
            self._finish(tree, "BUDGET_EXHAUSTED", "剩余预算无法运行下一个配对实验")
            return None
        experiment_id = f"EXP{len(tree['nodes']):03d}-{hypothesis['hypothesis_id']}"
        available = {**self.budget, "remaining_experiment_cells": remaining_cells,
                     "remaining_wall_seconds": int(remaining_seconds(self.state, self.task))}
        brief = ResearchBrief(self.brief.research_question, self.brief.domain,
                              available, self.brief.hard_constraints, self.brief.background)
        observed = [node for node in tree["nodes"] if node.get("hypothesis_id") == hypothesis["hypothesis_id"]
                    and (node.get("result_visibility") or node.get("assessment"))]
        request = previous and previous.get("amendment_request")
        if self.protocol and request and request["field"].startswith(("generated_plan", "dataset", "metric", "evaluation")):
            if observed:
                self._mark_protocol_blocked(tree, hypothesis, {
                    "reason": "结果可见后申请更改数据或评价规范，待人工审核",
                    "verdict": "HUMAN_REVIEW_REQUIRED",
                })
                return None
            if not self._review_evaluation(tree, hypothesis, {"worker_request": request}):
                return None
        entry = self._entry(hypothesis)
        if entry is None:
            raise PlannerError("当前假设的实验任务已不在登记表中")
        evidence = self._benchmark_evidence(hypothesis)
        feedback = None
        for _ in range(2 if self.protocol else 1):
            options = {"previous_assessment": previous and previous.get("assessment"),
                       "benchmark_evidence": evidence}
            if self.protocol and (feedback or (previous and previous.get("amendment_request"))):
                options["protocol_feedback"] = feedback or {"worker_request": previous["amendment_request"]}
            try:
                spec = self.planner.design_pilot(brief, hypothesis, tree["research_id"], [entry], experiment_id,
                                                 kind, previous and previous.get("spec"), **options)
            except (PlannerError, ContractError) as exc:
                if not self.protocol:
                    raise
                feedback = {"verdict": "NEEDS_REVISION", "reason": str(exc)}
                continue
            if not self.protocol:
                cells = self._validate_spec(spec, hypothesis, previous)
                break
            problems = []
            cells = 0
            try:
                cells = self._validate_spec(spec, hypothesis, previous)
                if cells > remaining_cells or spec["resource_budget"]["max_wall_seconds"] > remaining_seconds(self.state, self.task):
                    problems.append(issue("resource_budget", "申请的实验资源超过剩余预算", "缩减实验时间或规模"))
            except (ValueError, KeyError, PlannerError) as exc:
                problems.append(issue("experiment", str(exc), "按当前假设、配对约束和已审评价规范修订"))
            binding = hypothesis["evaluation_review"]
            evaluation = read_json(self.root / binding["path"])
            if digest(evaluation) != binding["sha256"]:
                raise ContractError("已审核的评价规范已更改")
            feedback = self.protocol.experiment(spec, hypothesis, evaluation, evidence, problems, previous, observed)
            if feedback["verdict"] == "APPROVED":
                spec["protocol_binding"] = self.protocol.bind(self.protocol.charter(), evaluation, feedback)
                break
            if feedback["verdict"] == "HUMAN_REVIEW_REQUIRED":
                self._mark_protocol_blocked(tree, hypothesis, feedback)
                return None
        else:
            self._mark_protocol_blocked(tree, hypothesis, feedback)
            return None
        if (cells > remaining_cells
                or spec["resource_budget"]["max_wall_seconds"] > remaining_seconds(self.state, self.task)):
            self._finish(tree, "BUDGET_EXHAUSTED", "申请的实验资源超过剩余预算")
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
        """对每个候选先审评价，失败后仅退回该分支一次。"""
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
        for attempt in range(2):
            review = self.protocol.evaluation(hypothesis, self._entry(hypothesis), evidence,
                                              self.supervisor.evaluators)
            if review["verdict"] == "APPROVED":
                hypothesis["evaluation_review"] = {"path": review["path"], "sha256": digest(review)}
                self._save(tree, "EVALUATION_APPROVED", hypothesis["hypothesis_id"])
                return True
            if attempt == 0 and review["verdict"] == "NEEDS_REVISION" and hypothesis["candidate_experiment_id"] == GENERATED:
                original = {key: value for key, value in hypothesis.items() if key not in fields}
                try:
                    revised = self.planner.revise_evaluation(original, review, self.brief)
                except (PlannerError, ContractError, ValueError):
                    break
                hypothesis.update(revised)
                self._save(tree, "EVALUATION_REVISED", hypothesis["hypothesis_id"])
            else:
                break
        self._mark_protocol_blocked(tree, hypothesis, review)
        return False

    def _mark_protocol_blocked(self, tree: dict, hypothesis: dict, review: dict) -> None:
        """暂缓当前假设并保留退修理由，让其他可执行候选继续。"""
        hypothesis.update(status="BLOCKED_PROTOCOL", protocol_review={
            "reason": review["reason"], "verdict": review["verdict"], "path": review.get("path"),
        })
        tree["current_hypothesis_id"] = None
        self._save(tree, "PROTOCOL_BLOCKED", hypothesis["hypothesis_id"])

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
        keys = ("dataset_ref", "split_ref", "baseline_ref", "evaluator_ref")
        if (not entry or spec["executor_id"] != hypothesis["candidate_experiment_id"]
                or any(spec[key] != entry[key] for key in keys)
                or spec["method_ref"] not in entry["method_refs"]
                or spec.get("task_type", entry["task_type"]) != entry["task_type"]
                or spec["dataset_ref"] not in hypothesis.get("dataset_candidates", [])
                or spec["baseline_ref"] not in hypothesis.get("baseline_candidates", [])
                or (spec["executor_id"] == GENERATED
                    and spec.get("generated_plan") != hypothesis.get("generated_plan"))):
            raise PlannerError("实验方案引用了未登记或不匹配的资源")
        metrics = [spec["primary_metric"], *spec["secondary_metrics"]]
        seeds = spec["seeds"]
        policy = spec["resource_budget"]
        confirmation = spec["experiment_kind"] == "CONFIRMATION"
        if (policy["max_wall_seconds"] < entry["minimum_wall_seconds"]
                or any(spec.get("metric_directions", entry["metric_directions"]).get(metric)
                       != entry["metric_directions"].get(metric)
                       for metric in metrics)
                or not set(metrics) <= set(entry["metrics"])
                or not set(metrics) <= set(hypothesis["metric_candidates"])
                or spec["method_ref"] not in hypothesis.get("method_candidates", [])
                or len(set(metrics)) != len(metrics)
                or len(set(seeds)) != len(seeds) or any(not 0 <= seed < 2**32 for seed in seeds)
                or not (3 <= len(seeds) <= 5 if confirmation else len(seeds) == 1)
                or policy["max_evaluator_calls"] != len(metrics)
                or any(spec["controls"].get(key) is not True for key in ("same_data_split", "paired_seed"))):
            raise PlannerError("实验的指标、随机种子或配对对照不符合 V1 契约")
        if confirmation:
            pilot = previous["spec"]
            comparable = (*keys, "method_ref", "primary_metric", "secondary_metrics", "min_effect",
                          "promotion_conditions", "benchmark_context", "generated_plan")
            if any(spec.get(key) != pilot.get(key) for key in comparable) or seeds[0] != pilot["seeds"][0]:
                raise PlannerError("确认必须沿用 Pilot 的方法与指标，首个种子使用预留确认集")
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
            request = {**error.request, "base_version": spec["protocol_binding"]["version"],
                       "run_id": node["run_id"]}
            node.update(status="AMENDMENT_REQUESTED", amendment_request=request)
            write_json_atomic(directory / "protocol_change_request.json", request)
            self._save(tree, "AMENDMENT_REQUESTED", node["run_id"])
            if any(item is not node and item.get("hypothesis_id") == node["hypothesis_id"]
                   and item.get("amendment_request") for item in tree["nodes"]):
                self._mark_protocol_blocked(tree, hypothesis, {
                    "reason": "此分支的 Worker 已请求过协议变更，后续变更需要人工处理",
                    "verdict": "HUMAN_REVIEW_REQUIRED",
                })
            return
        except BudgetError as error:
            node.update(status="FAILED_ENGINEERING", error=str(error))
            self._save(tree, node["status"], node["run_id"])
            raise
        except (ExecutionError, ContractError, OSError) as error:
            node["status"] = getattr(error, "status", "FAILED_ENGINEERING")
            node["error"] = str(error)
            failures = sum(n.get("hypothesis_id") == hypothesis["hypothesis_id"]
                           and n.get("status") in {"FAILED_ENGINEERING", "TIMED_OUT"} for n in tree["nodes"])
            if spec["experiment_kind"] == "CONFIRMATION" or node["status"] in {"FAILED_POLICY", "QUARANTINED"} or (
                failures > self.budget.get("max_retries_per_stage", 2)
            ):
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
