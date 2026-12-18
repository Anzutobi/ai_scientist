"""Adapt only Supervisor-verified research results for deterministic diagnosis."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import math
from pathlib import Path
import re
from typing import Any, Mapping

from ..contracts.loader import read_json, sha256_file
from ..research.data_intervention import experiment_pairs
from ..research.experiment_procedure import experiment_arms, experiment_comparisons, primary_comparison
from ..research.layout import filesystem_path

SAMPLE_SIDECARS = ("worker/predictions.json", "evaluator/reference.json", "split.json")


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
    features: tuple[Mapping[str, Any], ...] | None = None
    group_id: str = "candidate"


@dataclass(frozen=True)
class AnalysisInput:
    """Unified aggregate and sample-level input verified from a Research run."""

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
    task_type: str
    paired_values: dict[str, dict[str, tuple[float, ...]]]
    seeds: tuple[int, ...]
    candidate_samples: tuple[SamplePredictions, ...]
    manifest_sha256: str
    protocol_sha256: str
    result_sha256: str
    source_sha256: str
    condition_indexes: tuple[int, ...] = ()
    statistical_plan: dict | None = None
    condition_definitions: dict[int, tuple[dict, ...]] | None = None
    comparisons: tuple[dict, ...] = ()

    @property
    def sample_level_available(self) -> bool:
        return bool(self.candidate_samples)


class ResearchResultAdapter:
    """Verify a current run directory before exposing its research outputs."""

    def adapt(self, experiment_directory: Path, node: dict) -> AnalysisInput:
        """Read the verified run manifest and bind metrics to approved cell files."""
        directory = filesystem_path(experiment_directory.resolve())
        result = node.get("result")
        spec = node.get("spec")
        if node.get("status") != "VERIFIED" or not isinstance(result, dict):
            raise ResearchResultError("ErrorAnalysis accepts only a VERIFIED ResearchTree node")
        if result.get("verification_status") != "VERIFIED" or not isinstance(spec, dict):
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
        pairs = tuple((condition, seed) for condition, seed, _ in experiment_pairs(spec))
        condition_definitions = {}
        for condition, _, interventions in experiment_pairs(spec):
            condition_definitions[condition] = tuple(dict(item) for item in interventions)
        expected_seeds = tuple(seed for _, seed in pairs)
        multiple_conditions = len(pairs) != len(spec["seeds"])
        cells = result.get("cells")
        arms = set(experiment_arms(spec))
        if not arms:
            # 仅含评价产物的历史/最小清单没有方法字段，按已验证单元的角色恢复两组结构。
            arms = {cell.get("arm") for cell in cells or [] if cell.get("arm") in {"baseline", "candidate"}}
        if not isinstance(cells, list) or len(cells) != len(expected_seeds) * len(arms):
            raise ResearchResultError("Supervisor result is missing paired seed cells")
        paired: dict[tuple[int, int], dict[str, dict[str, float]]] = {pair: {} for pair in pairs}
        cell_by_pair_arm: dict[tuple[tuple[int, int], str], dict] = {}
        pair_indexes = {pair: index for index, pair in enumerate(pairs, 1)}
        for cell in cells:
            seed, arm = cell.get("seed"), cell.get("arm")
            pair = (cell.get("condition_index", 1), seed)
            if pair not in paired or arm not in arms or (pair, arm) in cell_by_pair_arm:
                raise ResearchResultError("Supervisor result contains an unknown or duplicate seed cell")
            cell_id = f"cell-{pair_indexes[pair]:02d}-{arm}"
            folder = directory / cell_id
            receipt = read_json(folder / "receipt.json")
            verified_path = folder / "verified.json"
            verified = read_json(verified_path)
            report_relative = verified.get("report")
            report_path = (folder / report_relative).resolve() if isinstance(report_relative, str) else None
            cell_run_id = f"{run_id}-{cell_id}"
            submission = receipt.get("submission_id")
            if not isinstance(submission, str) or not re.fullmatch(r"submission_[0-9]+", submission):
                raise ResearchResultError(f"{cell_id} has an invalid Supervisor receipt ID")
            expected_report = (folder / "supervisor" / cell_run_id / "artifacts" / "approved"
                               / submission / "report.json").resolve()
            if (receipt.get("state") != "APPROVED" or verified.get("run_id") != cell.get("run_id")
                    or cell.get("run_id") != cell_run_id or report_path != expected_report
                    or not expected_report.is_relative_to(folder.resolve()) or not filesystem_path(report_path).is_file()
                    or sha256_file(filesystem_path(report_path)) != verified.get("report_sha256")):
                raise ResearchResultError(f"{cell_id} lacks its matching approved Supervisor report")
            approved = read_json(filesystem_path(report_path))
            if (approved.get("run_id") != cell_run_id or approved.get("metrics") != cell.get("metrics")
                    or verified.get("metrics") != cell.get("metrics")
                    or verified.get("evaluation_ids") != cell.get("evaluation_ids")):
                raise ResearchResultError(f"{cell_id} result differs from the ResearchTree summary")
            inputs = verified.get("inputs")
            if not isinstance(inputs, dict) or not inputs:
                raise ResearchResultError(f"{cell_id} Supervisor receipt is missing its source hashes")
            for relative, expected_hash in inputs.items():
                resolved = (folder / relative).resolve()
                if not resolved.is_relative_to(folder.resolve()):
                    raise ResearchResultError(f"{cell_id} verified input path leaves the cell: {relative}")
                source = filesystem_path(resolved)
                if relative in SAMPLE_SIDECARS and not source.exists():
                    continue
                if not source.is_file() or sha256_file(source) != expected_hash:
                    raise ResearchResultError(f"{cell_id} verified input hash differs: {relative}")
            cell_by_pair_arm[(pair, arm)] = {**cell, "inputs": inputs}
            values = cell.get("metrics")
            if not isinstance(values, dict):
                raise ResearchResultError("verified cell is missing its metric values")
            paired[pair][arm] = {metric: _finite(values.get(metric), f"{cell.get('run_id')}/{metric}")
                                 for metric in metric_names}
        if any(set(values) != arms for values in paired.values()):
            raise ResearchResultError("each seed must have every planned experiment arm")

        supervisor_ids = [cell.get("run_id") for cell in cells]
        if manifest.get("supervisor_run_ids") != supervisor_ids:
            raise ResearchResultError("run manifest does not bind the verified Supervisor cells")
        evaluation_ids = [identifier for cell in cells for identifier in cell.get("evaluation_ids", [])]
        if manifest.get("evaluation_ids") != evaluation_ids:
            raise ResearchResultError("run manifest evaluation IDs differ from the verified cells")

        group_values = {
            metric: {group: tuple(paired[pair][group][metric] for pair in pairs) for group in arms}
            for metric in metric_names
        }
        summary = result.get("metrics", {})
        comparisons = experiment_comparisons(spec)
        if not comparisons and arms == {"baseline", "candidate"}:
            comparisons = [{"comparison_id": "C1", "reference_group": "baseline",
                            "target_group": "candidate", "role": "primary"}]
        self._verify_summary(summary, group_values, comparisons, metric_names, spec)
        directions = dict(spec.get("metric_directions", {}))
        for metric in metric_names:
            directions.setdefault(metric, "minimize" if metric in {"mae", "rmse"} else "maximize")
            if directions[metric] not in {"minimize", "maximize"}:
                raise ResearchResultError(f"metric direction is invalid for {metric}")

        task_type = spec.get("task_type")
        if task_type is None:
            task_type = "regression" if spec.get("evaluator_ref") == "builtin.regression.v1" else "classification"
        primary = primary_comparison(spec)
        target_group = primary.get("target_group", "candidate")
        samples = (tuple(self._candidate_samples(directory, pairs, cell_by_pair_arm, target_group))
                   if task_type in {"classification", "regression"} else ())
        result_hash = hashlib.sha256(_canonical_json(result)).hexdigest()
        manifest_hash = sha256_file(manifest_path)
        source_hash = hashlib.sha256(_canonical_json({
            "manifest_sha256": manifest_hash,
            "result_sha256": result_hash,
        })).hexdigest()
        return AnalysisInput(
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
            task_type=task_type,
            paired_values=group_values,
            seeds=expected_seeds,
            candidate_samples=samples,
            manifest_sha256=manifest_hash,
            protocol_sha256=sha256_file(protocol_path),
            result_sha256=result_hash,
            source_sha256=source_hash,
            statistical_plan=(dict(spec["statistical_plan"]) if isinstance(spec.get("statistical_plan"), dict) else None),
            condition_definitions=condition_definitions if multiple_conditions else None,
            condition_indexes=tuple(condition for condition, _ in pairs) if multiple_conditions else (),
            comparisons=tuple(comparisons),
        )

    @staticmethod
    def _verify_summary(result_metrics: dict, group_values: dict, comparisons: list[dict],
                        metrics: tuple[str, ...], spec: dict) -> None:
        primary = primary_comparison(spec)
        primary_id = primary.get("comparison_id")
        for metric in metrics:
            values = group_values[metric]
            for group, rows in values.items():
                name = f"{group}_{metric}"
                if name in result_metrics:
                    actual = _finite(result_metrics.get(name), name)
                    if not math.isclose(actual, sum(rows) / len(rows), rel_tol=1e-12, abs_tol=1e-12):
                        raise ResearchResultError(f"verified summary differs from cell values for {name}")
            for comparison in comparisons:
                reference, target = comparison["reference_group"], comparison["target_group"]
                deltas = [b - a for a, b in zip(values[reference], values[target])]
                for name in (f"delta_{comparison['comparison_id']}_{metric}",
                             *((f"delta_{metric}",) if comparison["comparison_id"] == primary_id else ())):
                    if name not in result_metrics:
                        continue
                    actual = _finite(result_metrics.get(name), name)
                    if not math.isclose(actual, sum(deltas) / len(deltas), rel_tol=1e-12, abs_tol=1e-12):
                        raise ResearchResultError(f"verified summary differs from cell values for {name}")
            if "candidate" in values and "control" in values:
                delta = sum(values["candidate"]) / len(values["candidate"]) - sum(values["control"]) / len(values["control"])
                name = f"delta_control_{metric}"
                if name in result_metrics and not math.isclose(
                        _finite(result_metrics.get(name), name), delta, rel_tol=1e-12, abs_tol=1e-12):
                    raise ResearchResultError(f"verified summary differs from control cells for {name}")

    @staticmethod
    def _candidate_samples(directory: Path, pairs: tuple[tuple[int, int], ...], cells: dict,
                           target_group: str = "candidate") -> list[SamplePredictions]:
        samples = []
        for index, (condition, seed) in enumerate(pairs, 1):
            cell = cells[((condition, seed), target_group)]
            cell_id = f"cell-{index:02d}-{target_group}"
            folder = directory / cell_id
            verified_inputs = cell["inputs"]
            if any(name not in verified_inputs or not (folder / name).is_file() for name in SAMPLE_SIDECARS):
                continue
            prediction_path, reference_path, split_path = (folder / name for name in SAMPLE_SIDECARS)
            training_path = folder / "worker/training_data.json"
            prediction = read_json(prediction_path)
            reference = read_json(reference_path)
            split = read_json(split_path)
            ids = split.get("evaluation_ids", [])
            predicted = prediction.get("predictions", [])
            if prediction.get("sample_ids") != ids or len(predicted) != len(ids):
                raise ResearchResultError(f"{cell_id} prediction IDs do not match the frozen split")
            target_name = "labels" if "labels" in reference else "targets"
            targets = reference.get(target_name)
            if not ids or targets is None:
                continue
            if not isinstance(targets, list) or len(targets) != len(ids):
                raise ResearchResultError(f"{cell_id} verified targets do not match the frozen split")
            features = None
            training_hash = verified_inputs.get("worker/training_data.json")
            if training_hash and training_path.is_file() and sha256_file(training_path) == training_hash:
                training = read_json(training_path)
                values = training.get("evaluation_features")
                if training.get("evaluation_ids") == ids and isinstance(values, list) and len(values) == len(ids):
                    if all(isinstance(row, dict) for row in values):
                        features = tuple(values)
                    elif all(isinstance(row, list) for row in values):
                        features = tuple({f"feature_{i}": value for i, value in enumerate(row)} for row in values)
            samples.append(SamplePredictions(
                cell_id=cell_id,
                seed=seed,
                metric_values=dict(cell["metrics"]),
                sample_ids=tuple(ids),
                targets=tuple(targets),
                predictions=tuple(predicted),
                target_name=target_name,
                features=features,
                group_id=target_group,
            ))
        return samples


def _finite(value: Any, field: str) -> float:
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ResearchResultError(f"{field} must be a finite number")
    return float(value)


def _canonical_json(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def verified_prediction_jsonl(samples: Any, *, max_bytes: int | None = None) -> bytes | None:
    """Serialize verified sample evidence, returning no export if the bound is exceeded."""
    result = bytearray()
    for sample in samples:
        if isinstance(sample, SamplePredictions):
            cell_id, seed, metrics = sample.cell_id, sample.seed, sample.metric_values
            identifiers, targets, predictions = sample.sample_ids, sample.targets, sample.predictions
            features = sample.features
        elif isinstance(sample, Mapping):
            cell_id, seed, metrics = sample["cell_id"], sample["seed"], sample["metric_values"]
            identifiers, targets, predictions = sample["sample_ids"], sample["targets"], sample["predictions"]
            features = sample.get("features")
        else:
            raise ResearchResultError("verified sample data has an invalid representation")
        if not (len(identifiers) == len(targets) == len(predictions)):
            raise ResearchResultError(f"verified sample row count differs for {cell_id}")
        for index, (identifier, target, prediction) in enumerate(zip(identifiers, targets, predictions)):
            row = {"cell_id": cell_id, "seed": seed, "sample_id": identifier,
                   "target": target, "prediction": prediction, "metrics": metrics}
            if features is not None:
                if len(features) != len(identifiers):
                    raise ResearchResultError(f"verified feature row count differs for {cell_id}")
                row["features"] = features[index]
            line = json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                              allow_nan=False).encode("utf-8") + b"\n"
            if max_bytes is not None and len(result) + len(line) > max_bytes:
                return None
            result.extend(line)
    return bytes(result)
