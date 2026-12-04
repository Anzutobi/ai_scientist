"""Adapt only Supervisor-verified research results for deterministic diagnosis."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import math
from pathlib import Path
from typing import Any, Mapping

from ..contracts.loader import read_json, sha256_file


class ResearchResultError(ValueError):
    """Raised when a research result is incomplete or lacks Supervisor proof."""


@dataclass(frozen=True)
class SamplePredictions:
    """Verified targets and predictions for one paired candidate cell."""

    cell_id: str
    seed: int
    metric_values: dict[str, float]
    sample_ids: tuple[Any, ...]
    targets: tuple[Any, ...]
    predictions: tuple[Any, ...]
    target_name: str


@dataclass(frozen=True)
class VerifiedResearchRun:
    """A run whose protocol, result summary, inputs, and receipts agree."""

    run_id: str
    verification_status: str
    research_id: str
    hypothesis_id: str
    experiment_id: str
    experiment_kind: str
    dataset_ref: str
    primary_metric: str
    metrics: tuple[str, ...]
    directions: dict[str, str]
    paired_values: dict[str, dict[str, tuple[float, ...]]]
    candidate_samples: tuple[SamplePredictions, ...]
    manifest_sha256: str
    protocol_sha256: str
    result_sha256: str
    source_sha256: str


class ResearchResultAdapter:
    """Verify a current run directory before exposing its research outputs."""

    def adapt(self, experiment_directory: Path, node: dict) -> VerifiedResearchRun:
        """Read the verified run manifest and bind metrics to approved cell files."""
        directory = experiment_directory.resolve()
        result = node.get("result")
        spec = node.get("spec")
        if node.get("status") != "VERIFIED" or not isinstance(result, dict):
            raise ResearchResultError("ErrorAnalysis accepts only a VERIFIED ResearchTree node")
        if result.get("verification_status") != "VERIFIED":
            raise ResearchResultError("Supervisor did not verify this research result")
        manifest_path = directory / "manifest.json"
        manifest = read_json(manifest_path)
        run_id = node.get("run_id")
        if (manifest.get("status") != "VERIFIED" or manifest.get("run_id") != run_id
                or result.get("run_id") != run_id or manifest.get("experiment_id") != spec.get("experiment_id")
                or manifest.get("research_id") != result.get("research_id", manifest.get("research_id"))):
            raise ResearchResultError("verified manifest, tree node, and Supervisor result do not match")
        spec_path = directory / "experiment_spec.json"
        snapshot_spec = read_json(spec_path)
        if (any(snapshot_spec.get(key) != value for key, value in spec.items())
                or manifest.get("experiment_sha256") != sha256_file(spec_path)):
            raise ResearchResultError("experiment specification changed after Supervisor verification")
        protocol_path = directory / "runtime_protocol.yaml"
        if manifest.get("protocol_sha256") != sha256_file(protocol_path):
            raise ResearchResultError("runtime protocol changed after Supervisor verification")

        spec = snapshot_spec
        metric_names = (spec["primary_metric"], *spec.get("secondary_metrics", []))
        expected_seeds = tuple(spec["seeds"])
        cells = result.get("cells")
        if not isinstance(cells, list) or len(cells) != len(expected_seeds) * 2:
            raise ResearchResultError("Supervisor result is missing paired seed cells")
        paired: dict[int, dict[str, dict[str, float]]] = {
            seed: {} for seed in expected_seeds
        }
        cell_by_seed_arm: dict[tuple[int, str], dict] = {}
        seed_indexes = {seed: index for index, seed in enumerate(expected_seeds, 1)}
        for cell in cells:
            seed, arm = cell.get("seed"), cell.get("arm")
            if seed not in paired or arm not in {"baseline", "candidate"} or (seed, arm) in cell_by_seed_arm:
                raise ResearchResultError("Supervisor result contains an unknown or duplicate seed cell")
            cell_id = f"cell-{seed_indexes[seed]:02d}-{arm}"
            folder = directory / cell_id
            receipt = read_json(folder / "receipt.json")
            verified_path = folder / "verified.json"
            verified = read_json(verified_path)
            report_relative = verified.get("report")
            report_path = (folder / report_relative).resolve() if isinstance(report_relative, str) else None
            expected_report = (folder / "supervisor" / cell.get("run_id") / "artifacts" / "approved"
                               / receipt.get("submission_id", "") / "report.json").resolve()
            if (receipt.get("state") != "APPROVED" or verified.get("run_id") != cell.get("run_id")
                    or report_path != expected_report or not report_path.is_file()
                    or sha256_file(report_path) != verified.get("report_sha256")):
                raise ResearchResultError(f"{cell_id} lacks its matching approved Supervisor report")
            if (verified.get("metrics") != cell.get("metrics")
                    or verified.get("evaluation_ids") != cell.get("evaluation_ids")):
                raise ResearchResultError(f"{cell_id} result differs from the ResearchTree summary")
            inputs = verified.get("inputs")
            if not isinstance(inputs, dict) or not inputs:
                raise ResearchResultError(f"{cell_id} Supervisor receipt is missing its source hashes")
            for relative, expected_hash in inputs.items():
                source = (folder / relative).resolve()
                if not source.is_relative_to(folder.resolve()) or not source.is_file() or sha256_file(source) != expected_hash:
                    raise ResearchResultError(f"{cell_id} verified input hash differs: {relative}")
            cell_by_seed_arm[(seed, arm)] = {**cell, "cell_id": cell_id}
            values = cell.get("metrics")
            if not isinstance(values, dict):
                raise ResearchResultError("verified cell is missing its metric values")
            paired[seed][arm] = {metric: _finite(values.get(metric), f"{cell.get('run_id')}/{metric}")
                                 for metric in metric_names}
        if any(set(arms) != {"baseline", "candidate"} for arms in paired.values()):
            raise ResearchResultError("each seed must have one baseline and one candidate result")

        supervisor_ids = [cell.get("run_id") for cell in cells]
        if manifest.get("supervisor_run_ids") != supervisor_ids:
            raise ResearchResultError("run manifest does not bind the verified Supervisor cells")
        evaluation_ids = [identifier for cell in cells for identifier in cell.get("evaluation_ids", [])]
        if manifest.get("evaluation_ids") != evaluation_ids:
            raise ResearchResultError("run manifest evaluation IDs differ from the verified cells")

        baseline_values = {metric: tuple(paired[seed]["baseline"][metric] for seed in expected_seeds)
                           for metric in metric_names}
        candidate_values = {metric: tuple(paired[seed]["candidate"][metric] for seed in expected_seeds)
                            for metric in metric_names}
        self._verify_summary(result.get("metrics", {}), baseline_values, candidate_values, metric_names)
        directions = dict(spec.get("metric_directions", {}))
        for metric in metric_names:
            directions.setdefault(metric, "minimize" if metric in {"mae", "rmse"} else "maximize")
            if directions[metric] not in {"minimize", "maximize"}:
                raise ResearchResultError(f"metric direction is invalid for {metric}")

        samples = tuple(self._candidate_samples(directory, spec, expected_seeds, cell_by_seed_arm))
        result_hash = hashlib.sha256(_canonical_json(result)).hexdigest()
        manifest_hash = sha256_file(manifest_path)
        source_hash = hashlib.sha256(_canonical_json({
            "manifest_sha256": manifest_hash,
            "result_sha256": result_hash,
        })).hexdigest()
        return VerifiedResearchRun(
            run_id=run_id,
            verification_status="VERIFIED",
            research_id=manifest["research_id"],
            hypothesis_id=spec["hypothesis_id"],
            experiment_id=spec["experiment_id"],
            experiment_kind=spec["experiment_kind"],
            dataset_ref=spec["dataset_ref"],
            primary_metric=spec["primary_metric"],
            metrics=metric_names,
            directions=directions,
            paired_values={metric: {"baseline": baseline_values[metric], "candidate": candidate_values[metric]}
                           for metric in metric_names},
            candidate_samples=samples,
            manifest_sha256=manifest_hash,
            protocol_sha256=sha256_file(protocol_path),
            result_sha256=result_hash,
            source_sha256=source_hash,
        )

    @staticmethod
    def _verify_summary(result_metrics: dict, baseline: dict, candidate: dict, metrics: tuple[str, ...]) -> None:
        for metric in metrics:
            pairs = baseline[metric], candidate[metric]
            summaries = {
                f"baseline_{metric}": sum(pairs[0]) / len(pairs[0]),
                f"candidate_{metric}": sum(pairs[1]) / len(pairs[1]),
                f"delta_{metric}": sum(b - a for a, b in zip(*pairs)) / len(pairs[0]),
            }
            for name, expected in summaries.items():
                actual = _finite(result_metrics.get(name), name)
                if not math.isclose(actual, expected, rel_tol=1e-12, abs_tol=1e-12):
                    raise ResearchResultError(f"verified summary differs from cell values for {name}")

    @staticmethod
    def _candidate_samples(directory: Path, spec: dict, seeds: tuple[int, ...], cells: dict) -> list[SamplePredictions]:
        samples = []
        for index, seed in enumerate(seeds, 1):
            cell = cells[(seed, "candidate")]
            cell_id = f"cell-{index:02d}-candidate"
            folder = directory / cell_id
            receipt = read_json(folder / "receipt.json")
            verified = read_json(folder / "verified.json")
            if receipt.get("state") != "APPROVED" or verified.get("run_id") != cell.get("run_id"):
                raise ResearchResultError(f"{cell_id} has no matching approved Supervisor receipt")
            prediction_path = folder / "worker" / "predictions.json"
            reference_path = folder / "evaluator" / "reference.json"
            split_path = folder / "split.json"
            for path in (prediction_path, reference_path, split_path):
                relative = path.relative_to(folder).as_posix()
                if verified.get("inputs", {}).get(relative) != sha256_file(path):
                    raise ResearchResultError(f"{cell_id} input hash differs from its verified receipt")
            prediction = read_json(prediction_path)
            reference = read_json(reference_path)
            split = read_json(split_path)
            ids = split.get("evaluation_ids", [])
            predicted = prediction.get("predictions", [])
            if prediction.get("sample_ids") != ids or len(predicted) != len(ids):
                raise ResearchResultError(f"{cell_id} prediction IDs do not match the frozen split")
            target_name = "labels" if "labels" in reference else "targets"
            targets = reference.get(target_name)
            if targets is None:
                continue
            if len(targets) != len(ids):
                raise ResearchResultError(f"{cell_id} verified targets do not match the frozen split")
            samples.append(SamplePredictions(
                cell_id=cell_id,
                seed=seed,
                metric_values=dict(cell["metrics"]),
                sample_ids=tuple(ids),
                targets=tuple(targets),
                predictions=tuple(predicted),
                target_name=target_name,
            ))
        return samples


def _finite(value: Any, field: str) -> float:
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ResearchResultError(f"{field} must be a finite number")
    return float(value)


def _canonical_json(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def verified_prediction_jsonl(samples: Any) -> bytes:
    """Serialize only verified candidate predictions and labels as stable JSONL."""
    lines = []
    for sample in samples:
        if isinstance(sample, SamplePredictions):
            cell_id, seed, metrics = sample.cell_id, sample.seed, sample.metric_values
            identifiers, targets, predictions = sample.sample_ids, sample.targets, sample.predictions
        elif isinstance(sample, Mapping):
            cell_id, seed, metrics = sample["cell_id"], sample["seed"], sample["metric_values"]
            identifiers, targets, predictions = sample["sample_ids"], sample["targets"], sample["predictions"]
        else:
            raise ResearchResultError("verified sample data has an invalid representation")
        if not (len(identifiers) == len(targets) == len(predictions)):
            raise ResearchResultError(f"verified sample row count differs for {cell_id}")
        for identifier, target, prediction in zip(identifiers, targets, predictions):
            row = {"cell_id": cell_id, "seed": seed, "sample_id": identifier,
                   "target": target, "prediction": prediction, "metrics": metrics}
            lines.append(json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False))
    return ("\n".join(lines) + ("\n" if lines else "")).encode("utf-8")
