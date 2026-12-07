"""验证 Writer 输入 manifest 的 hash、引用和终态边界。"""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

import yaml

from scientist_core.contracts.loader import now_iso, read_json, sha256_file, write_json_atomic, write_jsonl_atomic
from scientist_core.research.dossier import write_experiment_dossier
from scientist_core.research.writer import build_writer_input, write_research_report


class ResearchWriterTests(unittest.TestCase):
    def _research(self, root: Path) -> tuple[Path, dict]:
        task = yaml.safe_load((Path(__file__).resolve().parents[1] / "configs/feasibility_task.yaml")
                              .read_text(encoding="utf-8"))
        task.update(task_id="writer-fixture", question="Does the verified baseline improve accuracy?")
        (root / "task.yaml").write_text(yaml.safe_dump(task, allow_unicode=True), encoding="utf-8")
        state = {"run_id": "research-writer-001", "output_layout": "by_hypothesis", "created_at": now_iso()}
        write_json_atomic(root / "state.json", state)
        (root / "literature").mkdir()
        write_jsonl_atomic(root / "literature/evidence.jsonl", [{"evidence_id": "P1", "claim": "A bounded prior result."}])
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
        spec = {"research_id": state["run_id"], "hypothesis_id": "H1", "experiment_id": "EXP001-H1",
                "experiment_kind": "CONFIRMATION", "research_question": task["question"],
                "dataset_ref": "sklearn.iris", "baseline_ref": "knn.raw", "method_ref": "knn.scaled",
                "primary_metric": "accuracy", "secondary_metrics": [], "seeds": [42, 43, 44],
                "metric_directions": {"accuracy": "maximize"}}
        (run / "manifest.json").write_text("{}", encoding="utf-8")
        (run / "runtime_protocol.yaml").write_text("status: APPROVED\n", encoding="utf-8")
        node = {"run_id": run.name, "status": "VERIFIED", "spec": spec,
                "result": {"metrics": {"baseline_accuracy": 0.7, "candidate_accuracy": 0.8,
                                          "delta_accuracy": 0.1, "improvement_accuracy": 0.1}}}
        write_experiment_dossier(run, node, analysis_ref=None, assessment={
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
            valid_path = dossier["dossier_path"]
            claim_text = "The candidate score increased within the verified scope."
            body = "\n\n".join(f"## {section}\n{claim_text}"
                                for section in ("1. Introduction", "2. Related Work", "3. Method",
                                                "4. Experimental Setup", "5. Results", "6. Analysis",
                                                "7. Limitations", "8. Reproducibility", "9. Appendix"))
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
            valid_body = "\n\n".join(
                f"## {section}\n{claim_text} Within the current scope, the evidence covers only this registered dataset and split."
                for section in ("1. Introduction", "2. Related Work", "3. Method", "4. Experimental Setup",
                                "5. Results", "6. Analysis", "7. Limitations", "8. Reproducibility", "9. Appendix")
            )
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
            body = "\n\n".join(f"## {section}\n{claim_text}"
                                for section in ("1. Introduction", "2. Related Work", "3. Method",
                                                "4. Experimental Setup", "5. Results", "6. Analysis",
                                                "7. Limitations", "8. Reproducibility", "9. Appendix"))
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

    def test_writer_refuses_traversing_source_paths(self):
        """Writer 输入白名单拒绝越出研究目录的相对路径。"""
        with tempfile.TemporaryDirectory() as temporary:
            root, _ = self._research(Path(temporary))
            package = build_writer_input(root)["input"]
            package["research_tree"]["path"] = "../outside.json"
            with self.assertRaisesRegex(ValueError, "remain under"):
                from scientist_core.research.writer import _load_sources
                _load_sources(root, package)


if __name__ == "__main__":
    unittest.main()
