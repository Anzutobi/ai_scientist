"""在 EXP 中维护单活跃假设、预算与可恢复的实验进度。"""
from __future__ import annotations

from pathlib import Path

from ..contracts.loader import ContractError, now_iso, read_json, validate_artifact, write_json_atomic
from .budget import BudgetError, BudgetExhausted, remaining_seconds
from .catalog import CATALOG
from .execution import ExecutionError, SupervisorAdapter
from .models import ResearchBrief
from .planner import PlannerError, ResearchPlanner

TERMINAL = {"FEASIBILITY_COMPLETE", "BUDGET_EXHAUSTED", "INCONCLUSIVE"}


class ExperimentManager:
    """执行确定性的状态规则，科学建议由 Planner 提供。"""

    def __init__(self, root: Path, state: dict, task: dict, planner: ResearchPlanner,
                 supervisor: SupervisorAdapter) -> None:
        """绑定当前 EXP 运行的文件、预算和依赖。"""
        self.root = root.resolve()
        self.state, self.task = state, task
        self.brief = ResearchBrief.from_task(task)
        self.planner, self.supervisor = planner, supervisor
        self.path = self.root / "research" / "tree.json"
        self.budget = task["budget"]

    def run(self) -> dict:
        """恢复或初始化研究树，按预算推进，直到形成可行性结论。"""
        plan = read_json(self.root / "plan" / "research_plan.v1.json")
        validate_artifact("research_plan", plan)
        tree = read_json(self.path) if self.path.exists() else self._initialize(plan)
        validate_artifact("research_tree", tree)
        try:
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
                    self._finish(tree, "INCONCLUSIVE", "候选已用尽，未达到确认标准")
                    break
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
                    break
            self._execute(tree, hypothesis, node)

    def _initialize(self, plan: dict) -> dict:
        """按证据、成本和已登记实验筛选候选，并保存初始队列。"""
        budget = self.budget
        catalog = {row["executor_id"]: row for row in CATALOG}
        recommendation = read_json(self.root / "plan" / "recommendation.json")
        hypotheses = []
        for spec in plan["hypotheses"]:
            validate_artifact("hypothesis", spec)
            entry = catalog.get(spec["candidate_experiment_id"])
            cost = spec["expected_cost"]
            viable = bool(
                entry and spec["related_evidence_ids"]
                and entry["dataset_ref"] in spec["dataset_candidates"]
                and entry["baseline_ref"] in spec["baseline_candidates"]
                and set(entry["method_refs"]) & set(spec["method_candidates"])
                and set(entry["metrics"]) & set(spec["metric_candidates"])
                and self.brief.hard_constraints.get("max_dataset_gb", 1) * 1e9 >= entry["dataset_bytes"]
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
            "budget": {"cells_used": 0, "tool_calls_reserved": 0, "limits": budget}, "events": [],
        }
        self._save(tree, "RESEARCH_INITIALIZED", plan["research_id"])
        return tree

    def _reserve(self, tree: dict, hypothesis: dict, kind: str, previous: dict | None) -> dict | None:
        """验证 Pilot 或确认实验，原子预留配对训练与评价额度。"""
        limits = tree["budget"]
        remaining_cells = self.budget.get("max_experiment_cells", 24) - limits["cells_used"]
        if remaining_cells < (6 if kind == "CONFIRMATION" else 2) or remaining_seconds(self.state, self.task) < 5:
            self._finish(tree, "BUDGET_EXHAUSTED", "剩余预算无法运行下一个配对实验")
            return None
        experiment_id = f"EXP{len(tree['nodes']):03d}-{hypothesis['hypothesis_id']}"
        available = {**self.budget, "remaining_experiment_cells": remaining_cells,
                     "remaining_wall_seconds": int(remaining_seconds(self.state, self.task)),
                     "remaining_experiment_tool_calls":
                         self.budget.get("max_tool_calls", 250) - limits["tool_calls_reserved"]}
        brief = ResearchBrief(self.brief.research_question, self.brief.domain,
                              available, self.brief.hard_constraints)
        spec = self.planner.design_pilot(brief, hypothesis, tree["research_id"], CATALOG, experiment_id,
                                         kind, previous and previous.get("spec"))
        cells, tools = self._validate_spec(spec, hypothesis, previous)
        if (cells > remaining_cells or tools > available["remaining_experiment_tool_calls"]
                or spec["resource_budget"]["max_wall_seconds"] > remaining_seconds(self.state, self.task)):
            self._finish(tree, "BUDGET_EXHAUSTED", "申请的实验资源超过剩余预算")
            return None
        limits["cells_used"] += cells
        limits["tool_calls_reserved"] += tools
        node = {
            "node_type": "EXPERIMENT", "node_id": experiment_id,
            "parent_id": previous["node_id"] if previous else hypothesis["hypothesis_id"],
            "hypothesis_id": hypothesis["hypothesis_id"], "status": "PLANNED",
            "run_id": f"{tree['research_id']}-{experiment_id}-R01", "spec": spec,
        }
        tree["nodes"].append(node)
        self._save(tree, "EXPERIMENT_RESERVED", experiment_id)
        return node

    def _validate_spec(self, spec: dict, hypothesis: dict, previous: dict | None) -> tuple[int, int]:
        """限制实验只能使用登记的数据、方法、划分和评价口径。"""
        entry = next((r for r in CATALOG if r["executor_id"] == spec["executor_id"]), None)
        keys = ("dataset_ref", "split_ref", "baseline_ref", "evaluator_ref")
        if (not entry or spec["executor_id"] != hypothesis["candidate_experiment_id"]
                or any(spec[key] != entry[key] for key in keys)
                or spec["method_ref"] not in entry["method_refs"]):
            raise PlannerError("实验方案引用了未登记或不匹配的资源")
        metrics = [spec["primary_metric"], *spec["secondary_metrics"]]
        seeds = spec["seeds"]
        policy = spec["resource_budget"]
        confirmation = spec["experiment_kind"] == "CONFIRMATION"
        if (policy["max_wall_seconds"] < entry["minimum_wall_seconds"]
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
            comparable = (*keys, "method_ref", "primary_metric", "secondary_metrics", "min_effect")
            if any(spec[key] != pilot[key] for key in comparable) or seeds[0] != pilot["seeds"][0]:
                raise PlannerError("确认必须沿用 Pilot 的方法与指标，首个种子使用预留确认集")
        return len(seeds) * 2, len(seeds) * 2 * (policy["max_evaluator_calls"] + 2)

    def _execute(self, tree: dict, hypothesis: dict, node: dict) -> None:
        """仅将 Supervisor 批准并复核过的结果交给 Planner。"""
        spec = node["spec"]
        directory = self.root / "experiment" / "runs" / node["run_id"]
        try:
            if node["status"] == "PLANNED" and not directory.exists():
                node["status"] = "RUNNING"
                self._save(tree, "RUN_STARTED", node["run_id"])
                result = self.supervisor.execute(tree["research_id"], spec, directory)
            else:
                result = self.supervisor.collect(directory, spec)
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
        if node["status"] != "VERIFIED":
            node.update(status="VERIFIED", result=result)
            self._save(tree, "RUN_VERIFIED", node["run_id"])
        elif node["result"] != result:
            raise ExecutionError("FAILED_POLICY", "核验后的结果已改变")
        assessment_path = directory / "assessment.json"
        if assessment_path.is_file():
            assessment = read_json(assessment_path)
            validate_artifact("run_assessment", assessment)
            if assessment["run_id"] != node["run_id"] or assessment["metrics"] != result["metrics"]:
                raise ExecutionError("FAILED_POLICY", "评估检查点与核验结果不一致")
        else:
            assessment = self.planner.analyze_experiment(spec, result, {"hypothesis": hypothesis})
            write_json_atomic(assessment_path, assessment)
        node["assessment"] = assessment
        metric = "delta_" + spec["primary_metric"]
        positive = result["metrics"][metric] >= spec["min_effect"]
        action = assessment["recommended_action"]
        if (positive and assessment["scientific_status"] == "PRELIMINARY_SUPPORT"
                and action == "PROMOTE_TO_FEASIBILITY"):
            if spec["experiment_kind"] == "CONFIRMATION":
                hypothesis["status"] = "CONFIRMED_WITHIN_SCOPE"
                self._finish(tree, "FEASIBILITY_COMPLETE", "登记方法在该任务的配对确认实验中给出积极信号")
                return
            hypothesis["status"] = "PROMISING"
        elif action != "REVISE_EXPERIMENT" or spec["experiment_kind"] == "CONFIRMATION":
            self._close_branch(tree, hypothesis)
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
        """汇集已核验结果、初步判断及适用范围，生成可行性研究交付物。"""
        lines = ["# 可行性研究", "", tree["research_question"], "",
                 f"研究状态：{tree['status']}", f"终止原因：{tree['termination_reason']}", "",
                 "文献与候选假设见 [研究计划](../plan/research_plan.v1.json)。",
                 "实验明细及证据引用见 [研究树](tree.json)。", ""]
        for hypothesis in tree["hypotheses"]:
            lines.extend([f"## {hypothesis['hypothesis_id']} · {hypothesis['status']}", "", hypothesis["claim"], ""])
        for node in tree["nodes"]:
            if node.get("status") != "VERIFIED":
                if node.get("error"):
                    lines.extend([f"- {node['node_id']} · {node['status']} · {node['error']}", ""])
                continue
            result = self.supervisor.collect(self.root / "experiment" / "runs" / node["run_id"], node["spec"])
            if result != node["result"]:
                raise ExecutionError("FAILED_POLICY", "研究树中的结果与监督产物不一致")
            assessment = node.get("assessment", {})
            lines.extend([f"### {node['node_id']} · {node['spec']['experiment_kind']}", "",
                          f"运行 ID：{node['run_id']}",
                          *[f"- {key}：{value:.6f}" for key, value in result["metrics"].items()],
                          *[f"- 评价记录：{ref}" for ref in result["evaluation_ids"]],
                          assessment.get("reasoning_summary", "已核验，科学评估尚未完成。"),
                          *assessment.get("limitations", []), ""])
        lines.extend(["## 适用范围", "", "结果限于登记数据集、预设对照和有限的重复划分。"
                      "重复划分之间可能共享样本，所报告的均值用于可行性判断。"])
        path = self.root / "research" / "feasibility.md"
        tmp = path.with_suffix(".tmp")
        tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        tmp.replace(path)
