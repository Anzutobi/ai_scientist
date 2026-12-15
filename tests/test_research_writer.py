"""验证 Writer 输入 manifest 的 hash、引用和终态边界。"""
from __future__ import annotations

import json
import importlib.util
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import yaml

from scientist_core.contracts.loader import (ContractError, now_iso, read_json, sha256_file,
                                             write_json_atomic, write_jsonl_atomic)
from scientist_core.research.dossier import write_experiment_dossier
from scientist_core.research.paper_artifacts import write_academic_paper_artifacts
from scientist_core.research.writer import (
    build_writer_input,
    load_verified_writer_sources,
    write_research_report,
)
from scientist_core.stages.base import StageContext
from scientist_core.stages.research_write import ResearchWriteStage

LIMITATIONS_TEXT = (
    "This study covers one dataset and a narrow sample, so external validity outside this scope is unknown. "
    "The design compares one method pair without an ablation. "
    "Statistical uncertainty rests on the registered seeds and the confidence interval. "
    "Only the registered metric measures the intended construct. "
    "Reproduction cost and wall-clock time are limited to the recorded budget."
)
DEFAULT_SECTIONS = ("1. Introduction", "2. Related Work", "3. Method", "4. Experimental Setup",
                    "5. Results", "6. Analysis", "7. Limitations", "8. Reproducibility", "9. Appendix")


def report_body(claim_text: str, sections=DEFAULT_SECTIONS, *, extra: dict | None = None) -> str:
    """构造满足写作门禁的正文；Limitations 覆盖方法、数据、统计、测量与复现。"""
    paragraphs = []
    for section in sections:
        text = claim_text + (" " + LIMITATIONS_TEXT if "Limitations" in section else "")
        if extra and section in extra:
            text += "\n\n" + extra[section]
        paragraphs.append(f"## {section}\n{text}")
    return "\n\n".join(paragraphs)


class ResearchWriterTests(unittest.TestCase):
    def _research(self, root: Path, *, with_approved_analysis: bool = False) -> tuple[Path, dict]:
        task = yaml.safe_load((Path(__file__).resolve().parents[1] / "configs/feasibility_task.yaml")
                              .read_text(encoding="utf-8"))
        task.update(task_id="writer-fixture", question="Does the verified baseline improve accuracy?")
        (root / "task.yaml").write_text(yaml.safe_dump(task, allow_unicode=True), encoding="utf-8")
        state = {"run_id": "research-writer-001", "output_layout": "by_hypothesis", "created_at": now_iso()}
        write_json_atomic(root / "state.json", state)
        (root / "literature").mkdir()
        write_jsonl_atomic(root / "literature/evidence.jsonl", [{
            "evidence_id": "P1", "title": "A paper",
            "authors": ["Example Author"], "year": 2025,
            "source": {"type": "paper", "url": "https://example.org/paper.pdf", "doi": "10.1000/example"},
            "claim": "A bounded prior result.",
        }])
        (root / "plan").mkdir()
        write_json_atomic(root / "plan/research_mode.json", {
            "mode": "INNOVATION_DISCOVERY", "reason": "Review a new mechanism.", "source": "PLANNER",
        })
        (root / "H1").mkdir()
        (root / "H1/假设.md").write_text("# H1\nA testable scoped hypothesis.\n", encoding="utf-8")
        write_json_atomic(root / "plan/recommendation.json", {"recommended_hypothesis_id": "H1"})
        tree = {"research_id": state["run_id"], "research_question": task["question"],
                "status": "FEASIBILITY_COMPLETE", "termination_reason": "confirmation complete",
                "hypotheses": [{"hypothesis_id": "H1", "status": "CONFIRMED_WITHIN_SCOPE"}],
                "nodes": []}
        run = root / "H1/runs/run-writer-001"
        run.mkdir(parents=True)
        spec = {"schema_version": 1, "research_id": state["run_id"], "hypothesis_id": "H1", "experiment_id": "EXP001-H1",
                "experiment_kind": "CONFIRMATION", "research_question": task["question"],
                "dataset_ref": "sklearn.iris", "baseline_ref": "knn.raw", "method_ref": "knn.scaled",
                "primary_metric": "accuracy", "secondary_metrics": [], "seeds": [42, 43, 44],
                "metric_directions": {"accuracy": "maximize"}}
        (run / "runtime_protocol.yaml").write_text("status: APPROVED\n", encoding="utf-8")
        (run / "experiment_spec.json").write_text(
            json.dumps(spec, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8",
        )
        evaluation_ids = ["run-writer-001-baseline", "run-writer-001-candidate"]
        verified_result = {
            "verification_status": "VERIFIED", "run_id": run.name, "evaluation_ids": evaluation_ids,
            "metrics": {"baseline_accuracy": 0.7, "candidate_accuracy": 0.8,
                        "delta_accuracy": 0.1, "improvement_accuracy": 0.1},
            "cells": [
                {"arm": "baseline", "seed": seed, "metrics": {"accuracy": 0.7 + (seed - 42) * 0.01},
                 "evaluation_ids": [f"{evaluation_ids[0]}-{seed}"]}
                for seed in (42, 43, 44)
            ] + [
                {"arm": "candidate", "seed": seed, "metrics": {"accuracy": 0.8 + (seed - 42) * 0.01},
                 "evaluation_ids": [f"{evaluation_ids[1]}-{seed}"]}
                for seed in (42, 43, 44)
            ],
        }
        manifest = {
            "research_id": state["run_id"], "experiment_id": spec["experiment_id"],
            "run_id": run.name, "status": "VERIFIED",
            "experiment_sha256": sha256_file(run / "experiment_spec.json"),
            "protocol_sha256": sha256_file(run / "runtime_protocol.yaml"),
            "evaluation_ids": evaluation_ids,
        }
        write_json_atomic(run / "manifest.json", manifest)
        node = {"run_id": run.name, "status": "VERIFIED", "spec": spec,
                "result": verified_result}
        analysis_ref = None
        if with_approved_analysis:
            analysis_dir = run / "analysis/error_analysis"
            supervisor_dir = analysis_dir / "supervisor"
            supervisor_dir.mkdir(parents=True)
            analysis = {
                "schema_version": 1, "analysis_id": "analysis-writer-fixture",
                "research_id": state["run_id"], "hypothesis_id": "H1",
                "experiment_id": spec["experiment_id"], "run_id": run.name,
                "status": "COMPLETED",
                "source": {"verification_status": "VERIFIED"},
                "scope": {"experiment_kind": "CONFIRMATION", "seed_count": 3},
                "metric_diagnostics": {"analysis_plan": {"interpretation": "diagnostic_only"},
                                       "metrics": {"accuracy": {
                                           "paired_delta": {"mean": 0.1},
                                           "test": {"ci95": [0.02, 0.18]},
                                           "p_adjusted": 0.04,
                                       }}},
                "findings": [{"finding_id": "finding-001", "category": "error_case",
                              "description": "One approved diagnostic identifies a repeated minority error.",
                              "exploratory_only": True}],
            }
            write_json_atomic(analysis_dir / "analysis.json", analysis)
            analysis_sha = sha256_file(analysis_dir / "analysis.json")
            source_sha = "a" * 64
            record = {"schema_version": 1, "task_id": "analysis-writer-fixture",
                      "research_id": state["run_id"], "hypothesis_id": "H1",
                      "experiment_run_id": run.name, "analysis_type": "error_diagnostic",
                      "status": "COMPLETED", "verification_status": "VERIFIED",
                      "source_sha256": source_sha, "output_files": {"analysis.json": analysis_sha},
                      "generated_at": now_iso()}
            write_json_atomic(analysis_dir / "analysis_record.json", record)
            audit_path = supervisor_dir / "audit.jsonl"
            audit_path.write_text('{"kind":"ANALYSIS_ACTION_COMPLETED","ok":true}\n', encoding="utf-8")
            write_json_atomic(supervisor_dir / "artifact_receipt.json", {
                "analysis_id": record["task_id"], "artifact_state": "APPROVED",
                "analysis_record_sha256": sha256_file(analysis_dir / "analysis_record.json"),
                "source_sha256": source_sha, "audit_sha256": sha256_file(audit_path),
                "file_hashes": record["output_files"],
            })
            analysis_ref = {"path": "analysis/error_analysis/analysis.json",
                            "sha256": analysis_sha, "status": "COMPLETED"}
        write_experiment_dossier(run, node, analysis_ref=analysis_ref, assessment={
            "verification_status": "VERIFIED", "run_id": run.name, "experiment_id": spec["experiment_id"],
            "scientific_status": "PRELIMINARY_SUPPORT", "recommended_action": "PROMOTE_TO_FEASIBILITY",
            "reasoning_summary": "The verified scoped results support the registered hypothesis.",
            "limitations": ["Only the registered dataset and split are covered."],
        }, decision=None)
        tree["nodes"].append({"node_type": "EXPERIMENT", "node_id": spec["experiment_id"],
                              "hypothesis_id": "H1", **node})
        write_json_atomic(root / "research/tree.json", tree)
        return root, task

    def test_writer_reads_hash_bound_sources_and_rejects_unknown_citations(self):
        with tempfile.TemporaryDirectory() as temporary:
            root, _ = self._research(Path(temporary))
            package = build_writer_input(root)["input"]
            self.assertEqual(package["research_mode"], "INNOVATION_DISCOVERY")
            dossier = package["experiment_dossiers"][0]
            self.assertTrue(dossier["experiment_manifest"]["path"].endswith("/manifest.json"))
            self.assertTrue(dossier["experiment_spec"]["path"].endswith("/experiment_spec.json"))
            valid_path = dossier["dossier_path"]
            claim_text = "The candidate score increased within the verified scope."
            body = report_body(claim_text)
            valid_claim = {"claim_id": "claim-001", "text": claim_text,
                           "claim_type": "confirmatory", "supports": ["H1"],
                           "evidence": [{"kind": "dossier", "ref": valid_path}],
                           "uncertainty": "One registered dataset and split limit generalization.",
                           "section": "Results"}
            response = {"title": "A scoped and verified research report",
                        "abstract": claim_text, "body": body,
                        "claims": [valid_claim]}
            result = write_research_report(root, lambda _: response)
            self.assertEqual(result["claim_count"], 1)
            self.assertTrue((root / "paper/paper.md").is_file())
            self.assertEqual(read_json(root / "paper/writer_input.json")["experiment_dossiers"][0]["dossier_sha256"],
                             sha256_file(root / valid_path))
            bad = {**response, "claims": [{**valid_claim,
                                             "evidence": [{"kind": "literature", "ref": "NOT_REGISTERED"}]}]}
            with self.assertRaisesRegex(ValueError, "unregistered literature"):
                write_research_report(root, lambda _: bad)

    def test_academic_adapter_keeps_existing_claims_and_uses_verified_seed_values(self):
        """LaTeX、结果表和 BibTeX 只排版现有 claims 与冻结结果来源。"""
        with tempfile.TemporaryDirectory() as temporary:
            root, _ = self._research(Path(temporary))
            dossier = build_writer_input(root)["input"]["experiment_dossiers"][0]
            claim_text = "The registered candidate differs within the verified Iris comparison and remains within scope."
            literature_text = "The literature source remains explicitly identified [cite:P1]."
            sections = ("Introduction", "Related Work", "Method", "Experimental Setup", "Results",
                        "Analysis", "Limitations", "Reproducibility", "Appendix")
            body = report_body(claim_text, sections, extra={"Related Work": literature_text})
            claims = [
                {"claim_id": "claim-001", "text": claim_text, "claim_type": "descriptive",
                 "supports": ["H1"], "evidence": [{"kind": "dossier", "ref": dossier["dossier_path"]}],
                 "uncertainty": "Only the registered dataset and split are covered.", "section": "Results"},
                {"claim_id": "claim-002", "text": literature_text, "claim_type": "literature",
                 "supports": ["H1"], "evidence": [{"kind": "literature", "ref": "P1"}],
                 "uncertainty": "The source is included as retrieved background.", "section": "Related Work"},
            ]
            response = {"title": "A verified paper artifact fixture",
                        "abstract": claim_text + " The conclusion remains within the registered scope.",
                        "body": body, "claims": claims}
            write_research_report(root, lambda _: response)
            original_paper = (root / "paper/paper.md").read_bytes()
            original_claims = (root / "paper/claims.jsonl").read_bytes()

            result = write_academic_paper_artifacts(root)

            paper_dir = root / "paper"
            self.assertEqual((paper_dir / "paper.md").read_bytes(), original_paper)
            self.assertEqual((paper_dir / "claims.jsonl").read_bytes(), original_claims)
            self.assertTrue((paper_dir / "paper.template.tex").is_file())
            self.assertTrue((paper_dir / "refs.bib").is_file())
            self.assertTrue((paper_dir / "README.md").is_file())
            self.assertTrue((paper_dir / "tables/verified_metrics.tex").is_file())
            seed_table = (paper_dir / "tables/per_seed_results.tex").read_text(encoding="utf-8")
            self.assertIn("42", seed_table)
            self.assertIn("43", seed_table)
            self.assertIn("44", seed_table)
            self.assertIn("0.7", seed_table)
            self.assertIn("0.8", seed_table)
            tex = (paper_dir / "paper.tex").read_text(encoding="utf-8")
            self.assertIn("\\bibliography{refs}", tex)
            self.assertIn("\\cite{ref-", tex)
            self.assertIn("\\input{tables/per_seed_results.tex}", tex)
            bibliography = (paper_dir / "refs.bib").read_text(encoding="utf-8")
            self.assertIn("A paper", bibliography)
            self.assertIn("https://example.org/paper.pdf", bibliography)
            checklist = (paper_dir / "checklist.md").read_text(encoding="utf-8")
            self.assertIn("WRITE-NUMBER-TRACE", checklist)
            self.assertIn("PAPER-PDF | NOT RUN", checklist)
            self.assertIn("PAPER-RESULT-TABLES", {item["id"] for item in result["checks"]})

    def test_academic_adapter_preserves_frozen_writer_input_hashes(self):
        """适配层复用 WRITE 阶段输入快照，不能用变更后的来源重新封存。"""
        with tempfile.TemporaryDirectory() as temporary:
            root, _ = self._research(Path(temporary))
            package = build_writer_input(root)["input"]
            package_bytes = (root / "paper/writer_input.json").read_bytes()
            dossier = package["experiment_dossiers"][0]
            source_path = root / dossier["dossier_path"]
            source_path.write_text(source_path.read_text(encoding="utf-8") + "\n", encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "hash changed"):
                load_verified_writer_sources(root)

            self.assertEqual((root / "paper/writer_input.json").read_bytes(), package_bytes)

    def test_write_stage_keeps_review_report_when_academic_artifacts_are_disabled(self):
        """默认测试设置保留 Markdown 报告和 claims，不生成排版副产物。"""
        with tempfile.TemporaryDirectory() as temporary:
            root, _ = self._research(Path(temporary))
            context = StageContext(run_dir=root, task={"writing": {"generate_academic_paper": False}}, state={})
            with patch("scientist_core.stages.research_write.write_research_report",
                       return_value={"paper": "paper/paper.md", "claims": "paper/claims.jsonl",
                                     "checklist": "paper/checklist.md", "claim_count": 1}), \
                 patch("scientist_core.stages.research_write.write_academic_paper_artifacts") as academic_writer:
                result = ResearchWriteStage().run(context)

            academic_writer.assert_not_called()
            self.assertIn("paper/paper.md", result.artifacts)
            self.assertIn("PAPER-LATEX-SKIPPED", {check.id for check in result.checks})
            self.assertFalse((root / "paper/paper.tex").exists())

    def test_academic_adapter_wraps_long_claim_evidence_and_generates_reproducible_tables(self):
        """长证据路径采用可折行表格列，逐 seed 表仅记录已核验原值。"""
        with tempfile.TemporaryDirectory() as temporary:
            root, _ = self._research(Path(temporary))
            dossier = build_writer_input(root)["input"]["experiment_dossiers"][0]
            claim_text = "A registered comparison remains within the available verified evidence scope."
            evidence = [{"kind": "dossier", "ref": dossier["dossier_path"]}]
            body = report_body(claim_text, ("Introduction", "Related Work", "Method", "Experimental Setup",
                                            "Results", "Analysis", "Limitations", "Reproducibility",
                                            "Appendix"))
            response = {
                "title": "A long-evidence formatting fixture",
                "abstract": claim_text + " Results remain limited to the registered setting.",
                "body": body,
                "claims": [{"claim_id": "claim-001", "text": claim_text, "claim_type": "descriptive",
                            "supports": ["H1"], "evidence": evidence,
                            "uncertainty": "The evidence covers one registered dataset and split.",
                            "section": "Results"}],
            }
            write_research_report(root, lambda _: response)

            result = write_academic_paper_artifacts(root)

            self.assertTrue(all(item["ok"] for item in result["checks"] if item["severity"] == "fail"))
            claims_table = (root / "paper/tables/claims.tex").read_text(encoding="utf-8")
            self.assertIn(r"L{.22\linewidth}", claims_table)
            self.assertIn(r"\begin{longtable}", claims_table)
            self.assertIn(r"\endfirsthead", claims_table)
            seed_table = (root / "paper/tables/per_seed_results.tex").read_text(encoding="utf-8")
            self.assertIn("run-writer-001", seed_table)
            self.assertIn("42", seed_table)

    def test_academic_adapter_uses_only_supervisor_approved_analysis(self):
        """AnalysisReport 表只从哈希回执批准的 ErrorAnalysis 读取。"""
        with tempfile.TemporaryDirectory() as temporary:
            root, _ = self._research(Path(temporary), with_approved_analysis=True)
            package = build_writer_input(root)["input"]
            dossier = package["experiment_dossiers"][0]
            self.assertEqual(set(dossier["analysis_approval"]), {"record", "receipt", "audit"})
            claim_text = "The verified comparison is restricted to the registered scope."
            body = report_body(claim_text, ("Introduction", "Related Work", "Method", "Experimental Setup",
                                            "Results", "Analysis", "Limitations", "Reproducibility",
                                            "Appendix"))
            response = {"title": "Approved diagnostics remain traceable",
                        "abstract": claim_text + " This is limited to the registered scope.", "body": body,
                        "claims": [{"claim_id": "claim-001", "text": claim_text,
                                    "claim_type": "descriptive", "supports": ["H1"],
                                    "evidence": [{"kind": "dossier", "ref": dossier["dossier_path"]}],
                                    "uncertainty": "Only one registered setting was assessed.",
                                    "section": "Results"}]}
            write_research_report(root, lambda _: response)
            result = write_academic_paper_artifacts(root)
            self.assertTrue(next(check["ok"] for check in result["checks"] if check["id"] == "PAPER-LATEX-SOURCE"))
            self.assertNotIn("bibtex paper", (root / "paper/build.ps1").read_text(encoding="utf-8"))
            table = (root / "paper/tables/error_analysis.tex").read_text(encoding="utf-8")
            self.assertIn("0.1", table)
            self.assertIn("0.02", table)
            self.assertIn("0.18", table)
            self.assertIn("0.04", table)
            findings = (root / "paper/tables/error_findings.tex").read_text(encoding="utf-8")
            self.assertIn("exploratory", findings)
            self.assertIn("repeated minority error", findings)

    def test_writer_input_binds_experiment_manifest_and_rejects_changes(self):
        """WriterInputPackage 冻结 Supervisor manifest 与 ExperimentSpec 的 SHA-256。"""
        with tempfile.TemporaryDirectory() as temporary:
            root, _ = self._research(Path(temporary))
            package = build_writer_input(root)["input"]
            reference = package["experiment_dossiers"][0]["experiment_manifest"]
            manifest = root / reference["path"]
            manifest.write_text(manifest.read_text(encoding="utf-8") + "\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "manifest hash changed"):
                build_writer_input(root)

    def test_writer_refuses_unhashed_or_traversing_sources(self):
        with tempfile.TemporaryDirectory() as temporary:
            root, _ = self._research(Path(temporary))
            package = build_writer_input(root)["input"]
            source = root / "literature/evidence.jsonl"
            source.write_text(source.read_text(encoding="utf-8") + "\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "hash changed"):
                from scientist_core.research.writer import _load_sources
                _load_sources(root, package)

    def test_writer_repairs_unsupported_numbers_using_verified_number_allowlist(self):
        """数值门禁退修时提供核验数值白名单，并要求 Writer 删除无来源数字。"""
        with tempfile.TemporaryDirectory() as temporary:
            root, _ = self._research(Path(temporary))
            package = build_writer_input(root)["input"]
            dossier = package["experiment_dossiers"][0]
            claim_text = "The candidate scored higher than the baseline in the verified comparison."
            valid_body = report_body(claim_text)
            valid_claim = {"claim_id": "claim-001", "text": claim_text,
                           "claim_type": "confirmatory", "supports": ["H1"],
                           "evidence": [{"kind": "dossier", "ref": dossier["dossier_path"]}],
                           "uncertainty": "The result covers only the registered dataset and split.",
                           "section": "Results"}
            valid_response = {"title": "A bounded verified comparison",
                              "abstract": claim_text + " Within the current scope, only this split was evaluated.",
                              "body": valid_body, "claims": [valid_claim]}
            invalid_response = {**valid_response, "abstract": valid_response["abstract"] + " The model uses 150 settings."}
            requests = []

            def writer(messages):
                requests.append(messages)
                return invalid_response if len(requests) == 1 else valid_response

            result = write_research_report(root, writer)
            self.assertEqual(result["claim_count"], 1)
            repair = json.loads(requests[1][-1]["content"])
            self.assertEqual(repair["verified_experimental_numbers"], ["0.1", "0.7", "0.8", "3"])
            self.assertIn("150", repair["validation_error"])
            self.assertIn("删除所有其他数值主张", requests[1][0]["content"])

    def test_writer_uses_verified_dossier_fallback_after_repeated_numeric_failures(self):
        """Writer 数值修复耗尽后只用 Confirmation Dossier 指标形成可核验报告。"""
        with tempfile.TemporaryDirectory() as temporary:
            root, _ = self._research(Path(temporary))
            package = build_writer_input(root)["input"]
            dossier = package["experiment_dossiers"][0]
            claim_text = "The candidate score improved within the registered comparison."
            body = report_body(claim_text)
            invalid = {
                "title": "A verified scoped comparison", "abstract": claim_text + " The improvement was 95.0%.",
                "body": body, "claims": [{"claim_id": "claim-001", "text": claim_text,
                    "claim_type": "confirmatory", "supports": ["H1"],
                    "evidence": [{"kind": "dossier", "ref": dossier["dossier_path"]}],
                    "uncertainty": "One registered dataset and split limit generalization.", "section": "Results"}],
            }
            result = write_research_report(root, lambda _: invalid)
            paper = (root / result["paper"]).read_text(encoding="utf-8")
            claims = [json.loads(line) for line in (root / result["claims"]).read_text(encoding="utf-8").splitlines()]
            self.assertIn("0.7000", paper)
            self.assertIn("0.8000", paper)
            self.assertNotIn("95.0%", paper)
            self.assertTrue(any(claim["evidence"][0]["ref"] == dossier["dossier_path"] for claim in claims))

    def test_writer_fallback_does_not_copy_numbered_task_prompt_or_example_methods(self):
        """降级报告沿用当前研究快照，不把任务清单数字当作实验数值。"""
        from scientist_core.research.writer import (
            _load_sources, _numbers_in, _numeric_prose, _reportable_result_numbers,
            _verified_result_report,
        )

        with tempfile.TemporaryDirectory() as temporary:
            root, _ = self._research(Path(temporary))
            task = yaml.safe_load((root / "task.yaml").read_text(encoding="utf-8"))
            task["question"] = (
                "Assess a training-fold feature selection mechanism. Tasks 1 through 15 prescribe "
                "100 bootstrap samples, a 95 percent confidence interval, and separate pilot and confirmation studies."
            )
            (root / "task.yaml").write_text(yaml.safe_dump(task, allow_unicode=True), encoding="utf-8")
            tree = read_json(root / "research/tree.json")
            tree["research_question"] = task["question"]
            write_json_atomic(root / "research/tree.json", tree)
            package = build_writer_input(root)["input"]
            sources = _load_sources(root, package)

            fallback = _verified_result_report(package, sources)
            reportable = _reportable_result_numbers(sources, package)
            verified = set(reportable)
            verified.update(format(float(value) * 100, ".12g") for value in reportable
                            if abs(float(value)) <= 1)
            for claim in fallback["claims"]:
                self.assertLessEqual(_numbers_in(_numeric_prose(claim["text"])), verified)
            self.assertNotIn("Iris KNN", fallback["title"])
            self.assertNotIn("StandardScaler", fallback["title"])
            self.assertFalse(any("100 bootstrap samples" in claim["text"] for claim in fallback["claims"]))

    def test_writer_negative_gate_ignores_failed_unselected_hypotheses(self):
        """所选候选的报告不要求收录其他候选分支的负结果。"""
        with tempfile.TemporaryDirectory() as temporary:
            root, _ = self._research(Path(temporary))
            tree = read_json(root / "research/tree.json")
            tree["hypotheses"].append({"hypothesis_id": "H2", "status": "FAILED_CONDITIONS"})
            write_json_atomic(root / "research/tree.json", tree)
            package = build_writer_input(root)["input"]
            dossier = package["experiment_dossiers"][0]
            claim_text = "The selected candidate has a bounded verified comparison."
            body = report_body(claim_text)
            invalid = {
                "title": "A verified scoped comparison", "abstract": claim_text + " The improvement was 95.0%.",
                "body": body, "claims": [{"claim_id": "claim-001", "text": claim_text,
                    "claim_type": "confirmatory", "supports": ["H1"],
                    "evidence": [{"kind": "dossier", "ref": dossier["dossier_path"]}],
                    "uncertainty": "One registered dataset and split limit generalization.", "section": "Results"}],
            }
            result = write_research_report(root, lambda _: invalid)
            self.assertIsNotNone(result["paper"])
            self.assertTrue((root / result["paper"]).is_file())
            claims = [json.loads(line) for line in (root / result["claims"]).read_text(encoding="utf-8").splitlines()]
            self.assertFalse(any(claim["claim_type"] == "negative_result" for claim in claims))

    def test_writer_refuses_traversing_source_paths(self):
        """Writer 输入白名单拒绝越出研究目录的相对路径。"""
        with tempfile.TemporaryDirectory() as temporary:
            root, _ = self._research(Path(temporary))
            package = build_writer_input(root)["input"]
            package["research_tree"]["path"] = "../outside.json"
            with self.assertRaisesRegex(ValueError, "remain under"):
                from scientist_core.research.writer import _load_sources
                _load_sources(root, package)

    def test_writer_input_records_claim_registry_binding(self):
        """WriterInputPackage 绑定冻结的 Claim Registry 与证据快照。"""
        from scientist_core.research import claims as claim_lib

        with tempfile.TemporaryDirectory() as temporary:
            root, _ = self._research(Path(temporary))
            self.assertIsNone(build_writer_input(root)["input"]["claim_registry"])
            registry = claim_lib.build_registry(
                "research-writer-001", [{"hypothesis_id": "H1", "status": "ACTIVE"}], allow_legacy=True)
            claim_lib.freeze_registry(root, registry)
            write_json_atomic(root / "research/claim_evidence.json", {
                "schema_version": 1, "research_id": "research-writer-001", "generated_at": now_iso(),
                "registry": {"version": 1, "sha256": claim_lib.registry_sha256(registry)},
                "claims": [], "hypotheses": [{"hypothesis_id": "H1", "status": "LEGACY_UNSTRUCTURED",
                                              "claim_statuses": {}}],
            })
            package = build_writer_input(root)["input"]
            self.assertEqual(package["claim_registry"]["path"], "plan/claims.v1.json")
            self.assertEqual(package["claim_evidence"]["path"], "research/claim_evidence.json")

    def test_academic_adapter_keeps_deterministic_template_baseline(self):
        """模板文件保留确定性基线，最终稿才使用模型生成的标题与正文。"""
        with tempfile.TemporaryDirectory() as temporary:
            root, _ = self._research(Path(temporary))
            dossier = build_writer_input(root)["input"]["experiment_dossiers"][0]
            claim_text = "The registered comparison remains within the verified scope."
            response = {
                "title": "A model-authored verified report", "abstract": claim_text,
                "body": report_body(claim_text),
                "claims": [{"claim_id": "claim-001", "text": claim_text, "claim_type": "descriptive",
                            "supports": ["H1"], "evidence": [{"kind": "dossier", "ref": dossier["dossier_path"]}],
                            "uncertainty": "One registered dataset and split limit generalization.",
                            "section": "Results"}],
            }
            write_research_report(root, lambda _: response)
            write_academic_paper_artifacts(root)
            final = (root / "paper/paper.tex").read_text(encoding="utf-8")
            baseline = (root / "paper/paper.template.tex").read_text(encoding="utf-8")
            self.assertIn("A model-authored verified report", final)
            self.assertIn("Verified evidence for the registered research hypothesis", baseline)
            self.assertNotEqual(final, baseline)

    def test_academic_adapter_switches_document_class_and_rejects_unknown(self):
        """模板切换只替换文档类；未知值在排版前拒绝。"""
        with tempfile.TemporaryDirectory() as temporary:
            root, _ = self._research(Path(temporary))
            dossier = build_writer_input(root)["input"]["experiment_dossiers"][0]
            claim_text = "The registered comparison remains within the verified scope."
            response = {
                "title": "A verified scoped report", "abstract": claim_text, "body": report_body(claim_text),
                "claims": [{"claim_id": "claim-001", "text": claim_text, "claim_type": "descriptive",
                            "supports": ["H1"], "evidence": [{"kind": "dossier", "ref": dossier["dossier_path"]}],
                            "uncertainty": "One registered dataset and split limit generalization.",
                            "section": "Results"}],
            }
            write_research_report(root, lambda _: response)
            with patch.dict(os.environ, {"SCIENTIST_PAPER_TEMPLATE": "article"}):
                write_academic_paper_artifacts(root)
            tex = (root / "paper/paper.tex").read_text(encoding="utf-8")
            self.assertIn(r"\documentclass[UTF8,11pt]{article}", tex)
            self.assertIn(r"\usepackage[UTF8]{ctex}", tex)
            with patch.dict(os.environ, {"SCIENTIST_PAPER_TEMPLATE": "neurips"}):
                with self.assertRaisesRegex(ContractError, "SCIENTIST_PAPER_TEMPLATE"):
                    write_academic_paper_artifacts(root)

    @unittest.skipUnless(importlib.util.find_spec("matplotlib"), "matplotlib not installed")
    def test_academic_adapter_draws_effect_ci_from_approved_analysis(self):
        """效应量图只读取已批准 AnalysisReport 的区间，不在排版层重算统计量。"""
        with tempfile.TemporaryDirectory() as temporary:
            root, _ = self._research(Path(temporary), with_approved_analysis=True)
            dossier = build_writer_input(root)["input"]["experiment_dossiers"][0]
            claim_text = "The approved diagnostic bounds the registered comparison."
            response = {
                "title": "An approved diagnostic figure", "abstract": claim_text,
                "body": report_body(claim_text),
                "claims": [{"claim_id": "claim-001", "text": claim_text, "claim_type": "descriptive",
                            "supports": ["H1"], "evidence": [{"kind": "dossier", "ref": dossier["dossier_path"]}],
                            "uncertainty": "One registered dataset and split limit generalization.",
                            "section": "Results"}],
            }
            write_research_report(root, lambda _: response)
            write_academic_paper_artifacts(root)
            figures = {path.name for path in (root / "paper/figures").iterdir()}
            self.assertIn("accuracy_effect_ci.pdf", figures)
            self.assertIn("accuracy_effect_ci.png", figures)
            tex = (root / "paper/paper.tex").read_text(encoding="utf-8")
            self.assertIn("figures/accuracy_effect_ci.pdf", tex)
            self.assertIn("95% confidence interval", tex)

    def test_writer_claim_registry_gate_rejects_confirmatory_contradiction(self):
        """只有 SUPPORTED 的假设才能被写成确认性结论。"""
        from scientist_core.research.writer import _claim_registry_consistent

        claim = {"claim_type": "confirmatory", "supports": ["H1"]}
        self.assertFalse(_claim_registry_consistent([claim], {"H1": "CONTRADICTED"}))
        self.assertTrue(_claim_registry_consistent(
            [{**claim, "claim_type": "negative_result"}], {"H1": "CONTRADICTED"}))
        self.assertTrue(_claim_registry_consistent([claim], {"H1": "SUPPORTED"}))
        self.assertFalse(_claim_registry_consistent([{**claim, "supports": ["H9"]}], {"H1": "SUPPORTED"}))
        for status in ("INCONCLUSIVE", "UNTESTED", "MEASUREMENT_INVALID",
                       "PRELIMINARY_SUPPORT", "LEGACY_UNSTRUCTURED"):
            self.assertFalse(_claim_registry_consistent([claim], {"H1": status}))

    def test_writer_uses_deterministic_result_claim_as_single_quantitative_source(self):
        """程序结果 Claim 是定量事实唯一来源，重复数字的 LLM Claim 被丢弃。"""
        with tempfile.TemporaryDirectory() as temporary:
            root, _ = self._research(Path(temporary))
            dossier = build_writer_input(root)["input"]["experiment_dossiers"][0]
            result_text = ("In the preregistered CONFIRMATION comparison, the candidate `accuracy` was "
                           "0.8000 versus 0.7000 for the baseline, the paired improvement was 0.1000.")
            qualitative = "The pattern is consistent with a stable preprocessing effect."
            response = {
                "title": "A verified deterministic result", "abstract": result_text,
                "body": report_body(result_text),
                "claims": [
                    {"claim_id": "claim-001",
                     "text": "The candidate accuracy improved by 0.1000 over the baseline.",
                     "claim_type": "confirmatory", "supports": ["H1"],
                     "evidence": [{"kind": "dossier", "ref": dossier["dossier_path"]}],
                     "uncertainty": "One registered dataset and split limit generalization.",
                     "section": "Results"},
                    {"claim_id": "claim-002", "text": qualitative, "claim_type": "descriptive",
                     "supports": ["H1"], "evidence": [{"kind": "dossier", "ref": dossier["dossier_path"]}],
                     "uncertainty": "The interpretation is not a causal estimate.", "section": "Analysis"},
                ],
            }
            deterministic = [{
                "claim_id": "claim-001", "text": result_text, "claim_type": "confirmatory",
                "supports": ["H1"], "evidence": [{"kind": "dossier", "ref": dossier["dossier_path"]}],
                "uncertainty": "One registered dataset and split limit generalization.",
                "section": "Results", "scientific_claim_id": "H1-C1",
                "evidence_status": "SUPPORTED", "required_stage": "CONFIRMATION",
            }]
            with patch("scientist_core.research.writer.build_result_claims", return_value=deterministic):
                result = write_research_report(root, lambda _: response)
            claims = [json.loads(line) for line in (root / result["claims"]).read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(claims), 2)
            self.assertEqual(claims[0]["scientific_claim_id"], "H1-C1")
            self.assertEqual(claims[1]["text"], qualitative)
            self.assertEqual(claims[1]["claim_id"], "claim-002")
            self.assertTrue((root / "paper/result_claims.jsonl").is_file())


if __name__ == "__main__":
    unittest.main()
