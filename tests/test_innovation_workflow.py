"""覆盖创新 Idea 的限次修订、数据筛选、冻结与恢复路径。"""
from __future__ import annotations

import hashlib
from pathlib import Path
import json
import os
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from scientist_core.contracts.loader import now_iso, read_json, sha256_file, validate_artifact, write_json_atomic
from scientist_core.research.dataset_audit import load_innovation_dataset_audit, prepare_innovation_dataset
from scientist_core.research.innovation import InnovationDiscoveryWorkflow
from scientist_core.research.execution import SupervisorAdapter
from scientist_core.research.manager import ExperimentManager
from scientist_core.research.models import ResearchBrief
from scientist_core.research.planner import PlannerError, ResearchPlanner
from scientist_core.research.resources import GENERATED, prepare_resources
from scientist_core.research.intent import INNOVATION, select_research_mode
from scientist_core.stages.base import StageContext
from scientist_core.stages.research_plan import ResearchPlanStage
from scientist_core.contracts.loader import write_jsonl_atomic
import time
from tests.test_research_planner import hypothesis


def innovative_hypothesis(identifier: str) -> dict:
    """构造带公开候选来源和通用执行协议的创新 Idea。"""
    idea = hypothesis(identifier)
    idea.update(
        candidate_experiment_id=GENERATED,
        dataset_candidates=["demo.dataset"],
        baseline_candidates=["baseline"],
        method_candidates=["candidate"],
        metric_candidates=["accuracy"],
        generated_plan={
            "task_type": "classification",
            "dataset": {
                "ref": "demo.dataset", "source": "discover:public", "format": "csv", "target": "label",
            },
            "metrics": {"accuracy": {"recipe": "accuracy", "direction": "maximize"}},
        },
    )
    return idea


class NoveltySearch:
    """为不同 Idea 返回固定且可审计的相近论文检索结果。"""

    def __init__(self):
        self.calls = []

    def search_related_works(self, query):
        self.calls.append(query)
        return ({"status": "FOUND", "query": query},
                [{"paper_id": "R1", "title": "Related result", "source_url": "https://example.org/paper",
                  "abstract": "A relevant limitation."}])


class ScriptedPlanner:
    """以可重复返回值驱动创新工作流的科学裁决边界。"""

    def __init__(self, *, no_sources=False, revise_all=False):
        self.no_sources = no_sources
        self.revise_all = revise_all
        self.reviews = {}
        self.revisions = {}
        self.selections = 0

    def review_innovation_novelty(self, brief, hypothesis, references, evidence, synthesis, iteration):
        self.reviews[hypothesis["hypothesis_id"]] = self.reviews.get(hypothesis["hypothesis_id"], 0) + 1
        if self.revise_all or hypothesis["hypothesis_id"] == "H1" and iteration == 1:
            decision = "REVISE"
        elif hypothesis["hypothesis_id"] == "H3":
            decision = "REJECT"
        else:
            decision = "ACCEPT"
        return {"decision": decision, "similarity_score": 0.25,
                "comments": "相近研究的条件范围仍有可检验空白。",
                "evidence_refs": ["EV_001"]}

    def revise_innovation_idea(self, brief, hypothesis, review, references):
        self.revisions[hypothesis["hypothesis_id"]] = self.revisions.get(hypothesis["hypothesis_id"], 0) + 1
        return {**hypothesis, "claim": f"Revised claim with a controlled mechanism for {hypothesis['hypothesis_id']}."}

    def assess_innovation_feasibility(self, brief, hypothesis):
        score = 0.9 if hypothesis["hypothesis_id"] == "H1" else 0.8
        return {"decision": "FEASIBLE", "score": score, "reason": "CPU protocol and current task budget suffice.",
                "expected_cost": {"wall_minutes": 5.0, "api_cost_usd": 0.05}}

    def select_innovation_idea(self, hypotheses, sources, budget, *, brief=None):
        self.selections += 1
        selected = "H2" if "H2" in sources else next(iter(sources))
        available = [item for item in sources[selected] if item["status"] == "AVAILABLE"]
        source_id = available[-1]["source_id"]
        return {"recommended_hypothesis_id": selected, "reason": "H2 has the best available evidence and data.",
                "selected_dataset_source_id": source_id,
                "risks": ["A broader literature search may reveal more work."], "evidence_refs": []}


def source_resolver(no_sources=False):
    """模拟无下载的来源 HEAD 检查，只返回来源状态。"""
    def resolve(idea):
        """模拟一个 Idea 的 HEAD 来源验证结果。"""
        available = not no_sources and idea["hypothesis_id"] == "H2"
        primary = {
            "url": "https://huggingface.co/datasets/demo/data.csv",
            "source_id": hashlib.sha256(b"https://huggingface.co/datasets/demo/data.csv").hexdigest()[:16],
            "file_type": "csv", "size_bytes": 120, "status": "AVAILABLE" if available else "UNAVAILABLE",
            **({} if available else {"reason": "no public file"}),
        }
        if not available:
            return idea, [primary]
        alternate_url = "https://huggingface.co/datasets/demo/revision-2.csv"
        return idea, [primary, {**primary, "url": alternate_url,
                               "source_id": hashlib.sha256(alternate_url.encode("utf-8")).hexdigest()[:16],
                               "sha256": "e" * 64, "version": "b" * 40}]
    return resolve


class InnovationWorkflowTests(unittest.TestCase):
    def setUp(self):
        """创建隔离的研究目录和有引文的 Planner 输入。"""
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        (self.root / "plan").mkdir()
        self.task = {"budget": {"max_wall_minutes": 20, "max_cost_usd": 1}}
        self.state = {"run_id": "research-innovation-001", "created_at": now_iso()}
        self.brief = ResearchBrief("Can a constrained new method improve small-sample accuracy?",
                                   "machine-learning", self.task["budget"], {})
        self.evidence = [{"evidence_id": "EV_001", "claim": "A prior method has a documented limitation."}]
        self.synthesis = {"summary": "The literature leaves a bounded mechanism unclear.",
                          "research_gaps": ["The limited-sample setting."],
                          "unknowns": [], "evidence_refs": ["EV_001"]}

    def workflow(self, planner):
        """绑定测试中的可恢复状态机和检索替身。"""
        return InnovationDiscoveryWorkflow(self.root, self.state, self.task, self.brief, planner, NoveltySearch(),
                                           self.evidence, [], self.synthesis)

    def test_revise_feasibility_select_audit_and_resume_without_repeating_reviews(self):
        planner = ScriptedPlanner()
        workflow = self.workflow(planner)
        audit = {
            "audit": {"status": "APPROVED", "scope": "research",
                      "directory": "analysis/dataset_audit/dataset-audit-H2",
                      "task_id": "dataset-audit-H2", "record_sha256": "a" * 64,
                      "artifact_receipt_sha256": "b" * 64, "artifact_state": "APPROVED",
                      "hypothesis_id": "H2",
                      "feasibility": {"verdict": "SUITABLE", "reason": "Two classes and sufficient rows."}},
            "statistics": {"rows_checked": 40, "blockers": []},
            "resource": {"source": "https://huggingface.co/datasets/demo/data.csv"},
        }
        calls = []
        selected_url = "https://huggingface.co/datasets/demo/revision-2.csv"
        result = workflow.run(
            [innovative_hypothesis(f"H{index}") for index in range(1, 4)],
            source_resolver(),
            lambda idea: calls.append(idea["hypothesis_id"]) or
                         (audit if idea["generated_plan"]["dataset"]["source"] == selected_url
                          else self.fail("Planner's exact source ID was not frozen before download")),
        )
        self.assertEqual(result["status"], "READY")
        self.assertEqual([idea["hypothesis_id"] for idea in result["hypotheses"]], ["H1", "H2", "H3"])
        self.assertEqual(result["recommendation"]["recommended_hypothesis_id"], "H2")
        self.assertEqual(result["hypotheses"][1]["generated_plan"]["dataset"]["source"], selected_url)
        self.assertEqual(result["hypotheses"][1]["generated_plan"]["dataset"]["sha256"], "e" * 64)
        self.assertEqual(result["hypotheses"][1]["candidate_experiment_id"], GENERATED)
        self.assertEqual(result["hypotheses"][0]["candidate_experiment_id"], "unsupported")
        saved = read_json(self.root / "plan/innovation_discovery.json")
        self.assertEqual(saved["phase"], "READY")
        self.assertEqual(saved["ideas"][0]["revision_count"], 1)
        self.assertEqual(len(saved["ideas"][0]["novelty_reviews"]), 2)
        self.assertEqual(saved["ideas"][2]["status"], "NOVELTY_REJECTED")
        self.assertEqual(calls, ["H2"])
        validate_artifact("innovation_discovery", saved)

        resumed = self.workflow(planner).run(
            [innovative_hypothesis(f"H{index}") for index in range(1, 4)],
            lambda _: self.fail("a frozen source must not be rediscovered"),
            lambda _: self.fail("a ready audit must not run twice"),
        )
        self.assertEqual(resumed["status"], "READY")
        self.assertEqual(planner.selections, 1)
        self.assertEqual(planner.reviews, {"H1": 2, "H2": 1, "H3": 1})

    def test_exhausted_revision_cap_rejects_and_no_sources_falls_back(self):
        planner = ScriptedPlanner(revise_all=True)
        result = self.workflow(planner).run(
            [innovative_hypothesis(f"H{index}") for index in range(1, 4)],
            source_resolver(no_sources=True),
            lambda _: self.fail("data audit cannot run when no source passed discovery"),
        )
        self.assertEqual(result["status"], "KNOWLEDGE_FALLBACK")
        saved = read_json(self.root / "plan/innovation_discovery.json")
        self.assertEqual(saved["phase"], "KNOWLEDGE_FALLBACK")
        self.assertTrue(all(idea["status"] == "NOVELTY_REJECTED" for idea in saved["ideas"]))
        self.assertTrue(all(idea["revision_count"] == 2 for idea in saved["ideas"]))
        self.assertTrue(all(planner.reviews[idea] == 3 for idea in planner.reviews))

    def test_no_constraint_approved_fallback_stops_for_human_review(self):
        """候选兜底未找到任务约束合格项时停在 NEEDS_HUMAN，不启动数据审核。"""
        class PlannerWithoutFallback(ScriptedPlanner):
            def select_innovation_idea(self, hypotheses, sources, budget, *, brief=None):
                return {"recommended_hypothesis_id": None, "selected_dataset_source_id": None,
                        "reason": "No fallback candidate passed the task-constraint checks.",
                        "selection_source": "score_fallback", "fallback_reason": "invalid IDs twice",
                        "selected_idea_id": None, "task_constraint_check": "failed", "risks": []}

        workflow = self.workflow(PlannerWithoutFallback())
        result = workflow.run(
            [innovative_hypothesis(f"H{index}") for index in range(1, 4)],
            source_resolver(),
            lambda _: self.fail("a human decision is required before data audit"),
        )
        saved = read_json(self.root / "plan/innovation_discovery.json")
        self.assertEqual(result["status"], "NEEDS_HUMAN")
        self.assertEqual(saved["phase"], "NEEDS_HUMAN")
        self.assertIn("task-constraint checks", saved["needs_human_reason"])
        self.assertNotIn("selection", saved)

    def test_innovation_selection_provenance_is_kept_in_workflow_record(self):
        """有约束通过的兜底方向在结构化筛查记录中保留来源和原因。"""
        class FallbackPlanner(ScriptedPlanner):
            def select_innovation_idea(self, hypotheses, sources, budget, *, brief=None):
                result = super().select_innovation_idea(hypotheses, sources, budget, brief=brief)
                return {**result, "selection_source": "score_fallback",
                        "fallback_reason": "Planner returned invalid Idea ID twice",
                        "selected_idea_id": result["recommended_hypothesis_id"],
                        "task_constraint_check": "passed"}

        audit = {
            "audit": {"status": "APPROVED", "scope": "research",
                      "directory": "analysis/dataset_audit/dataset-audit-H2",
                      "task_id": "dataset-audit-H2", "record_sha256": "a" * 64,
                      "artifact_receipt_sha256": "b" * 64, "artifact_state": "APPROVED",
                      "hypothesis_id": "H2",
                      "feasibility": {"verdict": "SUITABLE", "reason": "Labels and fields support a bounded pilot."}},
            "statistics": {"rows_checked": 40, "blockers": []},
            "resource": {"source": "https://huggingface.co/datasets/demo/data.csv"},
        }
        workflow = self.workflow(FallbackPlanner())
        result = workflow.run(
            [innovative_hypothesis(f"H{index}") for index in range(1, 4)], source_resolver(),
            lambda _: audit,
        )
        saved = read_json(self.root / "plan/innovation_discovery.json")
        self.assertEqual(result["status"], "READY")
        self.assertEqual(saved["selection"]["selection_source"], "score_fallback")
        self.assertEqual(saved["selection"]["selected_idea_id"], "H2")
        self.assertEqual(saved["selection"]["task_constraint_check"], "passed")
        self.assertEqual(saved["selection"]["fallback_reason"], "Planner returned invalid Idea ID twice")

    def test_manager_supplies_verified_audit_to_pilot_design(self):
        """Manager 在调用 Pilot 设计前复核并传入所选 Idea 的 DA Worker 统计。"""
        plan_dir = self.root / "plan"
        plan_dir.mkdir(exist_ok=True)
        write_json_atomic(plan_dir / "research_mode.json", {
            "mode": INNOVATION, "reason": "测试创新方向。", "source": "PLANNER",
        })
        idea = innovative_hypothesis("H1")
        idea["related_evidence_ids"] = ["EV_001"]
        planner = SimpleNamespace(design_pilot=Mock(
            side_effect=PlannerError("stop after validating design context"),
        ))
        manager = ExperimentManager(self.root, self.state, self.task, planner, object())
        manager._benchmark_evidence = lambda _: []
        tree = {"research_id": self.state["run_id"], "nodes": [{"node_type": "RESEARCH_ROOT"}],
                "budget": {"cells_used": 0}}
        bundle = {"statistics": {"rows_checked": 40, "blockers": []},
                  "audit": {"feasibility": {"verdict": "SUITABLE", "reason": "Labels are balanced."}},
                  "resource": {"source": "https://example.org/data.csv"}}
        with patch("scientist_core.research.manager.load_innovation_dataset_audit", return_value=bundle):
            with self.assertRaisesRegex(PlannerError, "stop after validating"):
                manager._reserve(tree, idea, "PILOT", None)
        planner.design_pilot.assert_called_once()
        self.assertEqual(planner.design_pilot.call_args.kwargs["dataset_audit"]["statistics"], bundle["statistics"])

    def test_mode_router_persists_innovation_discovery(self):
        """Planner 结构化路由结果写入任务快照并通过模式契约。"""
        decision = select_research_mode(
            self.root, self.brief,
            lambda _: {"mode": INNOVATION, "reason": "提出并审查新的研究机制。"},
        )
        self.assertEqual(decision["mode"], INNOVATION)
        validate_artifact("research_mode", decision)


class LocalAnalysisGateway:
    """在测试进程执行已登记的只读 CSV Skill，并模拟封存的 Supervisor 回执。"""

    def execute_analysis_action(self, action, *, workspace):
        """用受控子进程执行已登记的数据质量脚本。"""
        script = (Path(__file__).resolve().parents[1] / "src/da_worker/skills/dataset-quality/scripts/audit_dataset.py")
        result = subprocess.run(
            [sys.executable, str(script)], cwd=workspace, text=True, encoding="utf-8",
            input=json.dumps({"arguments": action["arguments"]}), capture_output=True, check=True, timeout=10,
        )
        return {"ok": True, "exit_code": 0, "stdout": result.stdout}

    def validate_analysis_artifacts(self, record, workspace):
        """写入与 DataAnalysisService 输出哈希匹配的 Supervisor 回执。"""
        audit_path = workspace / "supervisor/audit.jsonl"
        audit_path.parent.mkdir(parents=True, exist_ok=True)
        audit_path.write_text('{"kind":"ANALYSIS_ACTION_COMPLETED","ok":true}\n', encoding="utf-8")
        receipt = {
            "analysis_id": record["task_id"], "artifact_state": "APPROVED",
            "analysis_record_sha256": sha256_file(workspace / "analysis_record.json"),
            "source_sha256": record["source_sha256"], "audit_sha256": sha256_file(audit_path),
            "file_hashes": record["output_files"],
        }
        write_json_atomic(workspace / "supervisor/artifact_receipt.json", receipt)
        return receipt


class DatasetAuditFieldTests(unittest.TestCase):
    """验证声明特征名称与 CSV 表头的无歧义分隔符映射。"""

    def test_dataset_audit_resolves_underscores_to_csv_spaces(self):
        with TemporaryDirectory(prefix="audit-fields-") as temporary:
            root = Path(temporary)
            data_dir = root / "data"
            data_dir.mkdir()
            dataset = data_dir / "dataset"
            dataset.write_text(
                "id,diagnosis,concave points_mean,empty column\n"
                "1,M,0.1,\n2,B,0.2,\n3,M,0.3,\n4,B,0.4,\n"
                "5,M,0.5,\n6,B,0.6,\n7,M,0.7,\n8,B,0.8,\n"
                "9,M,0.9,\n10,B,1.0,\n11,M,1.1,\n12,B,1.2,\n",
                encoding="utf-8",
            )
            script = (Path(__file__).resolve().parents[1] /
                      "src/da_worker/skills/dataset-quality/scripts/audit_dataset.py")
            result = subprocess.run(
                [sys.executable, str(script)], cwd=root, text=True, encoding="utf-8",
                input=json.dumps({"arguments": {
                    "format": "csv", "target": "diagnosis", "task_type": "classification",
                    "features": ["concave_points_mean"], "path": "data/dataset",
                }}), capture_output=True, check=True, timeout=10,
            )
            stats = json.loads(result.stdout)
        self.assertEqual(stats["rows_checked"], 12)
        self.assertNotIn("数据缺少协议指定的输入特征", stats["blockers"])
        self.assertEqual(stats["possible_target_leakage"], [])


class DatasetReadinessPlanner:
    """以确定性 Planner 裁定测试数据是否适合 Pilot。"""

    def assess_innovation_dataset(self, brief, hypothesis, audit, resource):
        """按结构统计阻断项给出可确定复现的数据适用性意见。"""
        return {"verdict": "SUITABLE" if not audit["blockers"] else "UNSUITABLE",
                "reason": "字段和标签支持受限的 Pilot。" if not audit["blockers"]
                else "结构化统计发现数据阻断。"}


class DatasetReadinessTests(unittest.TestCase):
    def test_data_is_downloaded_audited_and_reused_before_pilot_planning(self):
        """确认 DA Worker 统计经 Supervisor 封存，并绑定冻结的数据契约。"""
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            inputs = root / "inputs"
            inputs.mkdir()
            (inputs / "dataset.csv").write_text(
                "feature,label\n" + "".join(f"{row},{row % 2}\n" for row in range(40)), encoding="utf-8",
            )
            idea = innovative_hypothesis("H1")
            idea["generated_plan"]["dataset"].update(
                source="local:dataset.csv", format="csv", target="label",
            )
            task = {"budget": {"max_wall_minutes": 20, "max_cost_usd": 1},
                    "constraints": {"max_dataset_gb": 0.01}}
            state = {"run_id": "research-audit-001", "created_at": now_iso()}
            brief = ResearchBrief("Can a new controlled method work?", "machine-learning",
                                  task["budget"], {}, "The test file is authorized.")
            protocol = type("Review", (), {
                "review_analysis": lambda _self, task_spec, source_sha: {
                    "verdict": "APPROVED",
                    "draft": {"task": task_spec, "dataset_sha256": source_sha},
                },
            })()
            with patch.dict(os.environ, {"SCIENTIST_RESOURCE_ROOT": str(inputs)}):
                result = prepare_innovation_dataset(
                    root, idea, task, state, brief, DatasetReadinessPlanner(), protocol,
                    lambda **_: LocalAnalysisGateway(), byte_limit=100_000, offline=False,
                )
                verified = load_innovation_dataset_audit(root, idea, require_suitable=True)
                pilot = root / "H1" / "runs" / "research-audit-001-EXP001-H1-R01"
                frozen = prepare_resources(
                    pilot, {"hypothesis_id": "H1", "generated_plan": idea["generated_plan"]},
                    deadline=time.monotonic() + 10, byte_limit=100_000, offline=True, pilot=None,
                    frozen_from=root,
                )
                SupervisorAdapter._verify_dataset_audit(pilot, frozen)
            self.assertEqual(result["audit"]["artifact_state"], "APPROVED")
            self.assertEqual(verified["statistics"]["rows_checked"], 40)
            self.assertEqual(verified["audit"]["feasibility"]["verdict"], "SUITABLE")
            self.assertTrue((root / "resources/dataset").is_file())
            self.assertTrue((root / verified["audit"]["directory"] / "analysis_record.json").is_file())
            self.assertEqual(frozen["files"][0]["sha256"], verified["resource"]["sha256"])


class InnovationPlanStageTests(unittest.TestCase):
    def test_plan_freezes_one_idea_only_after_source_probe_and_data_audit(self):
        """PLAN 只把完成来源探测和数据审核的首选 Idea 交给 EXP。"""
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "literature").mkdir()
            (root / "plan").mkdir()
            evidence = [{"evidence_id": "EV_001", "claim": "The prior method has a measured limitation."}]
            write_jsonl_atomic(root / "literature/evidence.jsonl", evidence)
            (root / "task.yaml").write_text("task: fixture\n", encoding="utf-8")
            task = {
                "question": "Can a new constrained mechanism improve the outcome?",
                "domain": "machine-learning", "budget": {"max_wall_minutes": 30, "max_cost_usd": 1,
                    "max_reading_rounds": 0, "max_deep_reads": 0, "max_deep_read_rounds": 0},
                "constraints": {"max_dataset_gb": 1, "offline": False},
            }
            state = {"run_id": "research-innovation-plan", "workflow": "research",
                     "created_at": now_iso(), "supplement_round": 0, "deep_read_round": 0}

            class Chat:
                config = SimpleNamespace(model="fixture-model")

            hypotheses = []
            for index in range(1, 4):
                idea = innovative_hypothesis(f"H{index}")
                idea["related_evidence_ids"] = ["EV_001"]
                idea["generated_plan"]["dataset"].update(source="discover:public")
                hypotheses.append(idea)

            class Planner:
                def __init__(self, _chat=None):
                    pass

                def classify_intent(self, _brief):
                    return {"mode": INNOVATION, "reason": "开放问题要求研究新的机制。"}

                def synthesize_literature(self, _brief, _evidence, _enrichment):
                    return {"summary": "The prior evidence leaves a testable mechanism open.",
                            "research_gaps": ["The mechanism is untested."], "unknowns": [],
                            "evidence_refs": ["EV_001"]}

                def generate_innovative_ideas(self, *_args):
                    return hypotheses

                def review_innovation_novelty(self, *_args):
                    return {"decision": "ACCEPT", "similarity_score": 0.1,
                            "comments": "No obvious duplicate appears in current evidence.",
                            "evidence_refs": ["EV_001"]}

                def assess_innovation_feasibility(self, _brief, idea):
                    return {"decision": "FEASIBLE", "score": 0.9,
                            "reason": "The bounded CPU experiment is executable.",
                            "expected_cost": {"wall_minutes": 4.0, "api_cost_usd": 0.1}}

                def select_innovation_idea(self, _ideas, sources, _budget, *, brief=None):
                    source_id = next(item["source_id"] for item in sources["H2"]
                                     if item["status"] == "AVAILABLE")
                    return {"recommended_hypothesis_id": "H2", "reason": "H2 has the best evidence and source.",
                            "selected_dataset_source_id": source_id, "risks": [], "evidence_refs": []}

            class Protocol:
                def __init__(self, *_args):
                    pass

                def charter(self):
                    return {"verdict": "APPROVED"}

                def search_related_works(self, _query):
                    return {"status": "NO_RESULTS"}, []

            class Supervisor:
                def __init__(self, *_args, **_kwargs):
                    pass

                def create_analysis_gateway(self, **_kwargs):
                    raise AssertionError("PLAN audit was stubbed at its reviewed service boundary")

            dataset_source = {
                "url": "https://huggingface.co/datasets/demo/data/resolve/" + "a" * 40 + "/data.csv",
                "source_id": hashlib.sha256(b"https://huggingface.co/datasets/demo/data/resolve/" + b"a" * 40 + b"/data.csv").hexdigest()[:16],
                "status": "AVAILABLE", "file_type": "csv", "version": "a" * 40,
                "license": "cc0-1.0", "size_bytes": 120, "sha256": "b" * 64,
            }
            audit = {"scope": "research", "directory": "analysis/dataset_audit/dataset-audit-H2",
                     "task_id": "dataset-audit-H2", "record_sha256": "c" * 64,
                     "artifact_receipt_sha256": "d" * 64, "artifact_state": "APPROVED",
                     "hypothesis_id": "H2", "feasibility": {"verdict": "SUITABLE",
                                                                    "reason": "The labels are balanced."}}

            def write_audit(run_root, idea, *_args, **_kwargs):
                write_json_atomic(run_root / "resources/manifest.json", {
                    "files": [{"path": "dataset", "source": dataset_source["url"],
                               "sha256": dataset_source["sha256"], "bytes": dataset_source["size_bytes"]}],
                    "dataset_audit": audit,
                })
                return {"audit": audit, "statistics": {"rows_checked": 40, "blockers": []},
                        "resource": dataset_source}

            context = StageContext(root, task, state)
            with patch("scientist_core.stages.research_plan.ResearchChat", return_value=Chat()), \
                 patch("scientist_core.stages.research_plan.ResearchPlanner", Planner), \
                 patch("scientist_core.stages.research_plan.ProtocolManagement", Protocol), \
                 patch("scientist_core.stages.research_plan.SupervisorAdapter", Supervisor), \
                 patch("scientist_core.stages.research_plan.evaluate",
                       return_value=SimpleNamespace(search_sufficient=True)), \
                 patch("scientist_core.stages.research_plan.enrichment_summary",
                       return_value={"missing_fields": []}), \
                 patch("scientist_core.stages.research_plan.discover_sources", return_value=[dataset_source]), \
                 patch("scientist_core.stages.research_plan.prepare_innovation_dataset", side_effect=write_audit):
                gate = ResearchPlanStage().run(context)

            self.assertTrue(gate.checks[0].ok, gate.checks)
            plan = read_json(root / "plan/research_plan.v1.json")
            self.assertEqual(read_json(root / "plan/recommendation.json")["recommended_hypothesis_id"], "H2")
            self.assertEqual(plan["hypotheses"][1]["candidate_experiment_id"], GENERATED)
            self.assertEqual(sum(item["candidate_experiment_id"] != "unsupported"
                                 for item in plan["hypotheses"]), 1)
            self.assertTrue((root / "plan/innovation.md").is_file())


if __name__ == "__main__":
    unittest.main()
