"""用固定文献和模型响应验证实际 CLI 到真实 Supervisor 的链路。"""
from contextlib import redirect_stdout
from importlib.util import find_spec
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scientist_core.capabilities.search import Paper, SearchReport
from scientist_core.cli import main
from scientist_core.contracts.loader import now_iso, read_json, read_yaml
from scientist_core.research.worker_agent import source_for
from scientist_core.study_cli import _progress
from tests.test_research_manager import experiment, plan_fixture

ROOT = Path(__file__).resolve().parents[1]
SUPERVISOR = ROOT / "src/scientist_core/supervisor"
QUOTE = "We evaluated the nearest-neighbor classifier on Iris against raw KNN using accuracy."
HTML = f"<html><h2>4 Experimental Setup</h2><p>{QUOTE}</p></html>"


class ResearchProgressTests(unittest.TestCase):
    def test_experiment_stage_start_and_training_have_distinct_messages(self):
        """实验阶段先说明在审核协议，只有启动训练时才显示预实验正在运行。"""
        with redirect_stdout(StringIO()) as output:
            _progress({"type": "stage_started", "stage": "EXP"})
            _progress({"type": "experiment_started", "experiment_kind": "PILOT", "experiment_id": "EXP001-H1"})
        lines = output.getvalue().splitlines()
        self.assertEqual(lines[0], "正在准备实验并审核候选协议……")
        self.assertIn("正在运行预实验 EXP001-H1", lines[1])


def search(query, limit_per_source, sources, **kwargs):
    """返回可供真实 LIT 去重、排名和全文读取的固定文献。"""
    papers = [Paper(
        title=f"KNN accuracy on Iris, study {index}", authors=("Fixture author",),
        year=2024, doi=f"10.1000/study-{index}", url=f"https://example.org/{index}",
        abstract=QUOTE, venue="Test Journal", source="openalex",
        peer_reviewed=True, html_url=f"https://example.org/{index}/fulltext",
    ) for index in range(1, 6)]
    return SearchReport(query, limit_per_source, tuple(sources), papers,
                        {"openalex": len(papers)}, {}, now_iso())


def model_response(messages, config):
    """模拟模型端点的结构化结果，保留生产 Planner 和 Worker 的验证。"""
    system = messages[0]["content"]
    value = json.loads(messages[-1]["content"]) if messages[-1]["content"].startswith(("{", "[")) else {}
    plan = plan_fixture()
    if "目录标题" in system:
        response = {"title": "Iris：KNN 标准化"}
    elif "WriterInputPackage" in system:
        refs = value["writer_input"]["experiment_dossiers"]
        claim_text = "The confirmation run did not support an improvement from StandardScaler on the registered Iris comparison."
        limitations = (
            claim_text + " This study covers one dataset and a narrow sample, so external validity outside "
            "this scope is unknown. The design compares one method pair without an ablation. Statistical "
            "uncertainty rests on the registered seeds and the confidence interval. Only the registered "
            "metric measures the intended construct. Reproduction cost and wall-clock time are limited to "
            "the recorded budget."
        )
        body = "\n\n".join(
            f"## {section}\n{limitations if 'Limitations' in section else claim_text}"
            for section in ("Introduction", "Related Work", "Method", "Experimental Setup", "Results",
                            "Analysis", "Limitations", "Reproducibility", "Appendix")
        )
        response = {
            "title": "A verified scoped comparison",
            "abstract": claim_text + " The evidence remains limited to the registered scope.",
            "body": body,
            "claims": [{"claim_id": "claim-001", "text": claim_text,
                        "claim_type": "negative_result", "supports": [value["writer_input"]["selected_hypothesis_id"]],
                        "evidence": [{"kind": "dossier", "ref": refs[-1]["dossier_path"]}],
                        "uncertainty": "Evidence covers only the registered dataset, protocol, and evaluated seeds.",
                        "section": "Results"}],
        }
    elif "研究意图判断模式" in system:
        response = {"mode": "DIRECT_EXPERIMENT", "reason": "数据、KNN 标准化干预与比较指标均已指定。"}
    elif "scientific_protocol_schema" in value:
        from tests.test_scientific_protocol import design_fixture
        response = {"scientific_protocol": design_fixture(value["research_question"], "sklearn.iris",
                                                          ["accuracy", "macro_f1"])}
    elif value.get("protocol_review_kind") == "scientific":
        from tests.test_scientific_protocol import review_fixture
        response = review_fixture(value["draft"], "sklearn.iris.v1")
    elif "allowed_fields" in value:
        response = {"dataset_ref": "sklearn.iris", "executor_id": "sklearn.iris.v1",
                    "baseline_method_ref": "classification.knn",
                    "candidate_method_ref": "classification.scaled_knn",
                    "primary_metric": "accuracy", "secondary_metrics": ["macro_f1"]}
    elif "direct_experiment_spec" in value:
        direct = dict(plan["hypotheses"][0])
        direct["related_evidence_ids"] = ["ev-001", "doi:10.1000/study-1"]
        response = {"hypotheses": [direct]}
    elif "protocol_review_kind" in value:
        response = {"verdict": "APPROVED", "reason": "The fixture protocol has a matched holdout and metric.",
                    "issues": [], "evidence_refs": []}
    elif "baseline_method" in value:
        response = {arm: source_for(value[f"{arm}_method"]) for arm in ("baseline", "candidate")}
    elif "verified_result" in value:
        result = value["verified_result"]
        if not result["cells"] or not all(row["evaluation_ids"] for row in result["cells"]):
            raise AssertionError("Planner should receive the verified scores for each paired run")
        if not value["research_context"]["benchmark_evidence"]:
            raise AssertionError("Planner should receive benchmark evidence linked to the hypothesis")
        positive = result["metrics"]["delta_accuracy"] >= value["experiment_spec"]["min_effect"]
        response = {
            "scientific_status": "PRELIMINARY_SUPPORT" if positive else "INCONCLUSIVE",
            "recommended_action": "PROMOTE_TO_FEASIBILITY" if positive else "TERMINATE_INCONCLUSIVE",
            "supporting_evidence_ids": result["evaluation_ids"][:1] if positive else [],
            "contradicting_evidence_ids": [], "limitations": ["Limited to the registered holdout."],
            "reasoning_summary": "The verified paired contrast was compared with the frozen threshold.",
        }
        if value["experiment_spec"]["experiment_kind"] == "PILOT":
            assert "方法机制是否合理" in system
            assert result["cells"][0]["sample_counts"]["target_fraction"] == 0.2
            response.update(
                recommended_action="RUN_CONFIRMATION", pilot_evidence_ids=result["evaluation_ids"][:1],
                reasoning_summary="The paired Pilot ran reliably at small scale and justifies a held-out test.",
            )
    elif "run_assessment" in value and "available_actions" in value:
        assessment = value["run_assessment"]
        if value["dossier_context"].get("experiment_kind") == "PILOT":
            assert "RUN_CONFIRMATION" in value["available_actions"]
            action = "RUN_CONFIRMATION"
        elif assessment["recommended_action"] == "PROMOTE_TO_FEASIBILITY":
            action = "STOP_RESEARCH"
        else:
            action = "TERMINATE_BRANCH"
        targets = value.get("available_target_hypothesis_ids", [])
        action = "SWITCH_HYPOTHESIS" if action == "SWITCH_HYPOTHESIS" and targets else (
            "STOP_RESEARCH" if action == "SWITCH_HYPOTHESIS" else action
        )
        response = {
            "proposed_action": action,
            "target_hypothesis_id": targets[0] if action == "SWITCH_HYPOTHESIS" else None,
            "reason": "继续收集独立证据，或由用户确认下一条备选研究路线。",
            "evidence_refs": (assessment["supporting_evidence_ids"] + assessment["contradicting_evidence_ids"]
                              + assessment.get("pilot_evidence_ids", [])),
            "required_checks": ["BUDGET", "PROTOCOL"],
            "user_approval_required": action == "SWITCH_HYPOTHESIS",
        }
    elif "previous_experiment" in value:
        kind = value["experiment_kind"]
        response = experiment(kind, [42] if kind == "PILOT" else [42, 43, 44],
                              value["hypothesis"]["hypothesis_id"])
        response["benchmark_context"] = "The source provides the metric but no comparable holdout result."
    elif "experiment_catalog" in value:
        hypotheses = plan["hypotheses"]
        hypotheses.append({**hypotheses[0], "hypothesis_id": "H3",
                           "claim": "Distance weighting with scaling improves Iris classification.",
                           "method_candidates": ["knn.standardized_distance"]})
        for hypothesis in hypotheses:
            hypothesis["related_evidence_ids"] = ["ev-001", "doi:10.1000/study-1"]
        response = {"hypotheses": hypotheses}
    elif "文献综合模式" in system:
        response = {**plan["literature_synthesis"], "evidence_refs": ["ev-001", "doi:10.1000/study-1"]}
    elif "假设评议模式" in system:
        response = {"recommended_hypothesis_id": "H1", "reason": "The first hypothesis has a paired control.",
                    "risks": [], "evidence_refs": ["ev-001"]}
    elif "field_evidence" in system:
        items = {"methods": "nearest-neighbor classifier", "baselines": "raw KNN",
                 "datasets": "Iris", "metrics": "accuracy"}
        response = {"methods": [items["methods"]], "field_evidence": [
            {"field": field, "value": field_value, "quote": QUOTE} for field, field_value in items.items()
        ]}
    elif isinstance(value, list):
        response = {"claims": [{"id": row["id"], "claim": QUOTE} for row in value]}
    else:
        response = {"query_en": "KNN accuracy on Iris", "keywords": ["KNN", "Iris"],
                    "openalex_queries": ["Iris KNN accuracy"], "arxiv_queries": ["all:iris AND all:knn"]}
    return response, {"prompt_tokens": 100, "completion_tokens": 30}


@unittest.skipUnless(find_spec("sklearn") and
                     (SUPERVISOR / "experiment_gateway.py").is_file(),
                     "需要 research 依赖和本地 SupervisorSystem")
class ResearchCliTests(unittest.TestCase):
    """通过正式命令行路径覆盖阶段推进、真实训练和诚实的终止状态。"""

    def test_verified_pilot_and_confirmation(self):
        """固定检索和模型响应，真实执行预实验和确认实验。"""
        with TemporaryDirectory(prefix="scientist-full-") as temporary, redirect_stdout(StringIO()) as output:
            root = Path(temporary)
            runs = root / "研究产物"
            question = "在 sklearn.iris 数据集上标准化能改善 KNN 分类准确率吗？"
            with patch.dict(os.environ, {
                "SCIENTIST_LLM_BASE_URL": "http://127.0.0.1:9999/v1",
                "SCIENTIST_LLM_MODEL": "test-model",
                "SCIENTIST_SUPERVISOR_ROOT": str(SUPERVISOR),
                "SCIENTIST_GENERATE_ACADEMIC_PAPER": "true",
            }), patch("scientist_core.stages.literature.search_all", side_effect=search), \
                 patch("scientist_core.capabilities.deep_read._fetch_text", return_value=HTML), \
                 patch("scientist_core.capabilities.llm.chat_json_with_usage", side_effect=model_response), \
                 patch("builtins.input", side_effect=[question, "", "没什么补充的", "", "", str(runs), ""]):
                exit_code = main(["study"])
            run = next(runs.iterdir()).resolve()
            task = read_yaml(run / "task.yaml")
            self.assertEqual(task["question"], question)
            self.assertNotIn("background", task)
            self.assertEqual(task["budget"]["max_wall_minutes"], 900)
            state = read_json(run / "state.json")
            self.assertEqual(state["status"], "DONE", [
                path.read_text(encoding="utf-8") for path in (run / "gates").glob("*.json")
            ])
            self.assertEqual(exit_code, 0)
            self.assertEqual(state["study_title"], "Iris-KNN-标准化")
            self.assertEqual(run.name, state["run_id"] + "_Iris-KNN-标准化")
            self.assertTrue((run / "research/llm_budget.json").is_file())
            tree = read_json(run / "research/tree.json")
            self.assertEqual(tree["status"], "INCONCLUSIVE", tree)
            self.assertEqual({item["hypothesis_id"] for item in tree["hypotheses"]}, {"H1"})
            registry = read_json(run / "plan/claims.v1.json")
            self.assertEqual(registry["version"], 1)
            self.assertEqual([item["hypothesis_id"] for item in registry["hypotheses"]], ["H1"])
            claim_evidence = read_json(run / "research/claim_evidence.json")
            self.assertEqual(claim_evidence["registry"]["version"], 1)
            self.assertEqual([item["hypothesis_id"] for item in claim_evidence["hypotheses"]], ["H1"])
            nodes = [node for node in tree["nodes"] if node["node_type"] == "EXPERIMENT"]
            first_hypothesis = [node for node in nodes if node["hypothesis_id"] == "H1"]
            self.assertEqual([node["spec"]["experiment_kind"] for node in first_hypothesis],
                             ["PILOT", "CONFIRMATION"], [
                                 (node["status"], node.get("error"), node.get("result", {}).get("metrics"))
                                 for node in nodes
                             ])
            self.assertTrue(all(node["status"] == "VERIFIED" for node in nodes))
            self.assertLessEqual(tree["budget"]["cells_used"], 12)
            report = (run / "总览.md").read_text(encoding="utf-8")
            self.assertIn("[H1](H1/假设.md)", report)
            self.assertNotIn("[H2](H2/假设.md)", report)
            self.assertFalse((run / "H2/假设.md").exists())
            assessment = first_hypothesis[0]["assessment"]
            self.assertEqual(assessment["scientific_status"], "INCONCLUSIVE")
            self.assertEqual(assessment["supporting_evidence_ids"], [])
            self.assertEqual(first_hypothesis[0]["research_decision"]["proposed_action"], "RUN_CONFIRMATION")
            self.assertEqual(first_hypothesis[-1]["research_decision"]["proposed_action"], "TERMINATE_BRANCH")
            self.assertIn("每组训练 18 条，评价 6 条", report)
            self.assertIn("预先登记的晋升条件", report)
            self.assertIn("no comparable holdout result", report)
            self.assertIn("**推荐 H1**", report)
            self.assertIn("启动假设 · H1", report)
            self.assertIn("允许「计算指标 accuracy」 × 2", report)
            self.assertIn("允许「提交报告」 × 2", report)
            self.assertIn("Supervisor 交付回执 · 已批准 × 2", report)
            self.assertIn("Worker 完成 2 组训练", report)
            self.assertIn("复用预实验代码", report)
            self.assertIn(str(run / "总览.md"), output.getvalue())
            self.assertIn("正在运行预实验", output.getvalue())
            self.assertIn("正在运行确认实验", output.getvalue())
            self.assertIn("已通过核验", output.getvalue())
            self.assertTrue((run / "gates/05_write.json").is_file())
            self.assertTrue((run / "paper/writer_input.json").is_file())
            self.assertTrue((run / "paper/paper.md").is_file(),
                            read_json(run / "gates/05_write.json"))
            self.assertTrue((run / "paper/claims.jsonl").is_file())
            self.assertTrue((run / "paper/checklist.md").is_file())
            for relative in ("paper/paper.tex", "paper/paper.template.tex", "paper/refs.bib",
                             "paper/README.md", "paper/Makefile", "paper/build.ps1",
                             "paper/tables/per_seed_results.tex", "paper/tables/verified_metrics.tex"):
                self.assertTrue((run / relative).is_file(), relative)
            paper_gate = read_json(run / "gates/05_write.json")
            self.assertIn("PAPER-LATEX-SOURCE", {item["id"] for item in paper_gate["checks"]})
            self.assertIn("PAPER-PDF | NOT RUN", (run / "paper/checklist.md").read_text(encoding="utf-8"))
            self.assertIn("did not support", (run / "paper/paper.md").read_text(encoding="utf-8"))
            pilot, confirmation = [
                run / "H1" / "runs" / item["run_id"] for item in first_hypothesis
            ]
            hypothesis = (run / "H1/假设.md").read_text(encoding="utf-8")
            for directory in (pilot, confirmation):
                self.assertIn(f"runs/{directory.name}/experiment_spec.json", hypothesis)
                self.assertIn(f"H1/runs/{directory.name}/worker_implementation.json", report)
            self.assertEqual(read_json(run / "research/protocols/charter-v001.json")["verdict"], "APPROVED")
            self.assertEqual(read_json(run / "H1/protocols/evaluation-v001.json")["verdict"], "APPROVED")
            frozen_spec = read_json(run / "plan/user_experiment_spec.json")
            self.assertEqual(frozen_spec["dataset"], "sklearn.iris")
            self.assertEqual(frozen_spec["primary_metric"], "accuracy")
            self.assertEqual(frozen_spec["secondary_metrics"], ["macro_f1"])
            self.assertIn("experiment_stages", frozen_spec["fixed_fields"])
            self.assertEqual(frozen_spec["experiment_stages"], ["PILOT", "CONFIRMATION"])
            self.assertIn("dataset", frozen_spec["field_sources"])
            self.assertEqual(frozen_spec["resolved_fields"]["pilot_seeds"], [42])
            self.assertEqual(frozen_spec["resolved_fields"]["confirmation_seeds"], [42, 43, 44])
            self.assertEqual(frozen_spec["resolved_fields"]["estimator_params"]["n_neighbors"], 5)
            self.assertEqual(frozen_spec["resolved_fields"]["estimator_params"]["weights"], "uniform")
            self.assertEqual(frozen_spec["resolved_fields"]["distance_metric"], "minkowski")
            self.assertEqual(frozen_spec["resolved_fields"]["distance_p"], 2)
            self.assertEqual(first_hypothesis[0]["spec"]["seeds"], [42])
            self.assertEqual(first_hypothesis[1]["spec"]["seeds"], [42, 43, 44])
            self.assertEqual(first_hypothesis[0]["spec"]["split_ref"],
                             first_hypothesis[1]["spec"]["split_ref"])
            for version, directory in enumerate((pilot, confirmation), 1):
                manifest = read_json(directory / "manifest.json")
                binding = manifest["protocol_binding"]
                self.assertEqual(binding["version"], version)
                self.assertEqual(read_yaml(directory / "runtime_protocol.yaml")["approval"], binding)
                approved = read_json(run / binding["path"])
                self.assertEqual(approved["verdict"], "APPROVED")
            pilot_split = read_json(pilot / "cell-01-baseline/split.json")
            self.assertEqual(pilot_split, read_json(pilot / "cell-01-candidate/split.json"))
            for cell in confirmation.glob("cell-*"):
                confirmation_split = read_json(cell / "split.json")
                self.assertEqual(len(confirmation_split["train_ids"]), 90)
                self.assertEqual(len(confirmation_split["evaluation_ids"]), 30)
                self.assertTrue(set(pilot_split["train_ids"] + pilot_split["evaluation_ids"])
                                .isdisjoint(confirmation_split["evaluation_ids"]))
            pilot_code = read_json(pilot / "worker_implementation.json")
            confirmation_code = read_json(confirmation / "worker_implementation.json")
            self.assertEqual(confirmation_code["provider"], "pilot_snapshot")
            self.assertEqual(confirmation_code["source_hashes"], pilot_code["source_hashes"])
