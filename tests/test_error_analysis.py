"""Research Result adapter and deterministic ErrorAnalysis tests."""
from __future__ import annotations

import json
import sys
from pathlib import Path
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scientist_core.research.protocol_compiler import default_statistical_plan, compile_protocol
from scientist_core.analysis.error_analysis import ErrorAnalysisService
from scientist_core.analysis.research_result_adapter import ResearchResultAdapter, ResearchResultError
from scientist_core.contracts.loader import read_json, sha256_file, validate_artifact, validate_jsonl, write_json_atomic


def verified_run(root: Path, seeds: tuple[int, ...] = (42, 43, 44)) -> tuple[Path, dict]:
    """Write a compact run fixture with supervisor-bound per-cell prediction files."""
    run_id = "2026-12-04-001-H1-PILOT"
    directory = root / run_id
    directory.mkdir(parents=True)
    spec = {
        "experiment_id": "EXP001-H1",
        "hypothesis_id": "H1",
        "experiment_kind": "PILOT" if len(seeds) == 1 else "CONFIRMATION",
        "dataset_ref": "sklearn.iris",
        "primary_metric": "accuracy",
        "secondary_metrics": ["macro_f1"],
        "metric_directions": {"accuracy": "maximize", "macro_f1": "maximize"},
        "seeds": list(seeds),
    }
    write_json_atomic(directory / "experiment_spec.json", spec)
    (directory / "runtime_protocol.yaml").write_text("version: 1\n", encoding="utf-8")
    baseline = {"accuracy": [], "macro_f1": []}
    candidate = {"accuracy": [], "macro_f1": []}
    result_cells = []
    evaluation_ids = []
    supervisor_run_ids = []
    for index, seed in enumerate(seeds, 1):
        for arm in ("baseline", "candidate"):
            cell_id = f"cell-{index:02d}-{arm}"
            cell_run_id = f"{run_id}-{cell_id}"
            cell = directory / cell_id
            (cell / "worker").mkdir(parents=True)
            (cell / "evaluator").mkdir()
            report_relative = f"supervisor/{cell_run_id}/artifacts/approved/submission_001/report.json"
            report_path = cell / report_relative
            report_path.parent.mkdir(parents=True)
            metrics = ({"accuracy": 0.6, "macro_f1": 0.55} if arm == "baseline" else
                       {"accuracy": (0.65, 0.70, 0.80)[index - 1], "macro_f1": (0.60, 0.65, 0.72)[index - 1]})
            sample_ids = [101, 102, 103, 104]
            predictions = [0, 1, 1, 1] if arm == "candidate" else [0, 0, 1, 1]
            prediction_path = cell / "worker" / "predictions.json"
            reference_path = cell / "evaluator" / "reference.json"
            split_path = cell / "split.json"
            write_json_atomic(prediction_path, {"sample_ids": sample_ids, "predictions": predictions})
            write_json_atomic(reference_path, {"labels": [0, 0, 1, 1]})
            write_json_atomic(split_path, {"evaluation_ids": sample_ids})
            write_json_atomic(cell / "receipt.json", {"state": "APPROVED", "submission_id": "submission_001"})
            write_json_atomic(report_path, {"run_id": cell_run_id, "metrics": metrics})
            eval_ids = [f"{cell_run_id}/accuracy", f"{cell_run_id}/macro_f1"]
            write_json_atomic(cell / "verified.json", {
                "run_id": cell_run_id,
                "metrics": metrics,
                "report": report_relative,
                "report_sha256": sha256_file(report_path),
                "evaluation_ids": eval_ids,
                "inputs": {
                    "worker/predictions.json": sha256_file(prediction_path),
                    "evaluator/reference.json": sha256_file(reference_path),
                    "split.json": sha256_file(split_path),
                },
            })
            result_cells.append({"arm": arm, "seed": seed, "run_id": cell_run_id,
                                 "metrics": metrics, "evaluation_ids": eval_ids})
            evaluation_ids.extend(eval_ids)
            supervisor_run_ids.append(cell_run_id)
            (baseline if arm == "baseline" else candidate)["accuracy"].append(metrics["accuracy"])
            (baseline if arm == "baseline" else candidate)["macro_f1"].append(metrics["macro_f1"])

    metrics = {"n_seeds": float(len(seeds))}
    for name in ("accuracy", "macro_f1"):
        baseline_mean = sum(baseline[name]) / len(seeds)
        candidate_mean = sum(candidate[name]) / len(seeds)
        metrics.update({f"baseline_{name}": baseline_mean, f"candidate_{name}": candidate_mean,
                        f"delta_{name}": candidate_mean - baseline_mean})
    result = {"run_id": run_id, "research_id": "2026-12-04-001", "verification_status": "VERIFIED",
              "metrics": metrics, "evaluation_ids": evaluation_ids, "cells": result_cells}
    manifest = {
        "research_id": "2026-12-04-001", "experiment_id": spec["experiment_id"], "run_id": run_id,
        "status": "VERIFIED", "experiment_sha256": sha256_file(directory / "experiment_spec.json"),
        "protocol_sha256": sha256_file(directory / "runtime_protocol.yaml"),
        "evaluation_ids": evaluation_ids, "supervisor_run_ids": supervisor_run_ids,
    }
    write_json_atomic(directory / "manifest.json", manifest)
    node = {"run_id": run_id, "status": "VERIFIED", "spec": spec, "result": result}
    return directory, node


class ErrorAnalysisTests(unittest.TestCase):
    def test_registered_sign_analysis_uses_frozen_direction_and_confidence(self):
        """同一组留出样本的三次配对重复，按确认前登记的方向和区间分析。"""
        with tempfile.TemporaryDirectory() as temporary:
            directory, node = verified_run(Path(temporary))
            spec = node["spec"]
            spec["statistical_plan"] = {**default_statistical_plan(spec), "test": "sign_test",
                                        "alternative": "greater", "confidence_level": 0.90}
            path = directory / "experiment_spec.json"
            write_json_atomic(path, spec)
            manifest = read_json(directory / "manifest.json")
            write_json_atomic(directory / "manifest.json", {**manifest, "experiment_sha256": sha256_file(path)})
            ErrorAnalysisService().analyze(directory, node)
            stats = read_json(directory / "analysis/error_analysis/stats.json")
            self.assertTrue(stats["analysis_plan"]["preregistered"])
            primary = stats["metrics"]["accuracy"]
            self.assertEqual(primary["p_value"], 1 / 8)
            self.assertEqual(primary["p_adjusted"], 1 / 4)
            self.assertIsNone(primary["ci95"])
            self.assertEqual(len(primary["confidence_interval"]), 2)
            self.assertGreater(primary["effect_size"], 0)
            self.assertIn("90% CI", (directory / "analysis/error_analysis/report.md").read_text(encoding="utf8"))
            spec["statistical_plan"]["analysis_unit"] = "independent_dataset"
            self.assertEqual(compile_protocol(spec, {}, {})["status"], "FAILED")
            with self.assertRaises(ResearchResultError):
                ErrorAnalysisService().analyze(directory, node)

    def test_verified_paired_run_writes_statistics_cases_and_record(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory, node = verified_run(Path(temporary))

            record = ErrorAnalysisService().analyze(directory, node)
            analysis = directory / "analysis" / "error_analysis"
            stats = read_json(analysis / "stats.json")
            report = read_json(analysis / "analysis.json")
            cases = validate_jsonl(analysis / "cases.jsonl", "case")
            validate_artifact("analysis_report", report)
            self.assertEqual(record["verification_status"], "VERIFIED")
            self.assertEqual(stats["analysis_plan"]["p_adjustment"], "holm")
            self.assertEqual(stats["seed_count"], 3)
            self.assertEqual(cases, 6)
            self.assertEqual(report["source"]["verification_status"], "VERIFIED")
            self.assertEqual(len(report["exploration_candidates"]), 1)
            self.assertTrue(all(item["exploratory_only"] for item in report["findings"]
                                if item["category"] == "error_case"))
            self.assertIn("analysis.json", record["output_files"])
            self.assertEqual(validate_jsonl(analysis / "issues.jsonl", "issue"), 0)
            self.assertEqual(validate_jsonl(analysis / "factors.jsonl", "factor"), 1)
            self.assertEqual(stats["exploration_questions"][0]["question_id"], "class-error-difference")
            self.assertEqual([row["seed"] for row in stats["metrics"]["accuracy"]["paired_by_seed"]], [42, 43, 44])
            self.assertIn("diagnostic only", (analysis / "report.md").read_text(encoding="utf-8"))

    def test_refuses_result_before_supervisor_verification(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory, node = verified_run(Path(temporary))
            node["status"] = "RUNNING"

            with self.assertRaisesRegex(ResearchResultError, "only a VERIFIED"):
                ResearchResultAdapter().adapt(directory, node)

    def test_refuses_tampered_predictions_even_if_tree_still_says_verified(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory, node = verified_run(Path(temporary), seeds=(42,))
            prediction_path = directory / "cell-01-candidate" / "worker" / "predictions.json"
            payload = read_json(prediction_path)
            payload["predictions"][0] = 1
            write_json_atomic(prediction_path, payload)

            with self.assertRaisesRegex(ResearchResultError, "input hash differs"):
                ResearchResultAdapter().adapt(directory, node)

    def test_single_seed_is_reported_as_limited_without_inferential_claim(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory, node = verified_run(Path(temporary), seeds=(42,))

            record = ErrorAnalysisService().analyze(directory, node)
            stats = read_json(directory / "analysis" / "error_analysis" / "stats.json")
            issues_path = directory / "analysis" / "error_analysis" / "issues.jsonl"
            issue = json.loads(issues_path.read_text(encoding="utf-8").strip())
            self.assertEqual(record["status"], "LIMITED")
            self.assertIsNone(stats["metrics"]["accuracy"]["ci95"])
            self.assertIsNone(stats["metrics"]["accuracy"]["p_value"])
            self.assertEqual(stats["analysis_plan"]["interpretation"], "feasibility_signal_only")
            self.assertEqual(validate_jsonl(issues_path.with_name("cases.jsonl"), "case"), 0)
            self.assertFalse(issue["needs_rerun"])

    def test_verified_aggregates_survive_missing_sample_sidecars(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory, node = verified_run(Path(temporary))
            for cell in directory.glob("cell-*-candidate"):
                (cell / "evaluator/reference.json").unlink()
            record = ErrorAnalysisService().analyze(directory, node)
            analysis = directory / "analysis/error_analysis"
            stats = read_json(analysis / "stats.json")
            self.assertEqual(record["status"], "LIMITED")
            self.assertFalse(stats["sample_level_available"])
            self.assertIsNotNone(stats["metrics"]["accuracy"]["ci95"])
            self.assertEqual(stats["exploration_questions"], [])
            self.assertEqual(validate_jsonl(analysis / "cases.jsonl", "case"), 0)
            self.assertFalse((analysis / "verified_samples.jsonl").exists())


if __name__ == "__main__":
    unittest.main()
