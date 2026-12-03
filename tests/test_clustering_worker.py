"""聚类数据契约、独立评价与通用 Worker 的回归测试。"""
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import os
import shutil
import time
import unittest
from unittest.mock import patch

from scientist_core.contracts.loader import ContractError, read_json, validate_artifact
from scientist_core.research.execution import ExecutionError, SupervisorAdapter
from scientist_core.research.generated_evaluator import score, validate_metrics
from scientist_core.research.generated_worker import GeneratedWorkerError, _validate_source, prepare_cells
from scientist_core.research.resources import GENERATED
from scientist_core.research.worker_container import WorkerContainer
from scientist_core.stages.registry import supervisor_root
from tests.test_research_manager import experiment


SILHOUETTE = {"recipe": "silhouette", "direction": "maximize"}
CLUSTER_CODE = """import numpy as np

def predict(train_rows, test_rows, seed, resources):
    assert all(set(row) == {"features"} for row in train_rows)
    train = np.array([list(row["features"].values()) for row in train_rows])
    test = np.array([list(row.values()) for row in test_rows])
    centers = train[[np.argmin(train[:, 0]), np.argmax(train[:, 0])]]
    for _ in range(6):
        groups = ((train[:, None] - centers) ** 2).sum(axis=2).argmin(axis=1)
        centers = np.array([train[groups == index].mean(axis=0) for index in range(2)])
    return ((test[:, None] - centers) ** 2).sum(axis=2).argmin(axis=1).tolist()
"""
BASELINE_CODE = """from statistics import mean

def predict(train_rows, test_rows, seed, resources):
    center = mean(row["features"]["y"] for row in train_rows)
    return [int(row["y"] >= center) for row in test_rows]
"""


def cluster_spec(target=None):
    dataset = {"ref": "fixture.clustering", "source": "local:clusters.csv", "format": "csv",
               "features": ["x", "y"]}
    if target:
        dataset["target"] = target
    config = {"task_type": "clustering", "dataset": dataset, "packages": ["numpy"],
              "clustering": {"feature_scaling": "standardize_train", "distance": "manhattan"},
              "metrics": {"silhouette": SILHOUETTE}}
    return {
        **experiment("PILOT", [42]),
        "research_question": "Compare two out-of-sample clustering methods on an unlabeled numeric dataset.",
        "task_type": "clustering", "executor_id": GENERATED, "dataset_ref": dataset["ref"],
        "split_ref": "generated-holdout-v1", "baseline_ref": "cluster.threshold",
        "method_ref": "cluster.numpy_two_means", "primary_metric": "silhouette",
        "secondary_metrics": [], "metric_directions": {"silhouette": "maximize"},
        "evaluator_ref": "generated.metrics.v1", "generated_plan": config,
    }


class ClusteringContractTests(unittest.TestCase):
    def test_metrics_match_inputs_and_are_label_permutation_invariant(self):
        config = cluster_spec()["generated_plan"]
        validate_artifact("generated_plan", config)
        with self.assertRaises(ContractError):
            validate_artifact("generated_plan", {**config, "task_type": "regression"})
        args = ([1, 1, 0, 0], [8, 8, 9, 9])
        for name in ("ari", "nmi"):
            self.assertEqual(score(name, *args), 1)
            with self.assertRaisesRegex(ValueError, "实验类型"):
                validate_metrics({name: {"recipe": name, "direction": "maximize"}},
                                 "clustering", has_targets=False)
        self.assertEqual(validate_metrics({"silhouette": SILHOUETTE}, "clustering", has_targets=False),
                         {"silhouette": [-1, 1]})
        self.assertLess(score("silhouette", None, [0, 1, 0, 1], features=[[0], [0.1], [10], [10.1]]), 0)
        with self.assertRaisesRegex(ValueError, "至少需要两个簇"):
            score("silhouette", None, [0, 0, 0], features=[[0], [1], [2]])

    def test_optional_reference_labels_are_held_out_of_worker_inputs(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            resources = root / "resources"
            resources.mkdir()
            (resources / "dataset").write_text(
                "x,y,label\n" + "".join(f"{index},{index % 3},private-{index % 2}\n" for index in range(30)),
                encoding="utf-8",
            )
            profile, references = prepare_cells(root, cluster_spec("label"), {"files": []})
            self.assertEqual(profile["class_ids"], [])
            for cell, reference in references.items():
                data = read_json(cell / "worker/training_data.json")
                self.assertTrue(all(set(row) == {"features"} for row in data["training_rows"]))
                self.assertNotIn("label", json.dumps(data))
                self.assertEqual(len(reference["targets"]), len(reference["features"]))
                self.assertEqual(reference["distance"], "manhattan")

    def test_imports_are_checked_against_the_declared_environment(self):
        _validate_source(CLUSTER_CODE, ["numpy"])
        for source in (CLUSTER_CODE, "import subprocess"):
            with self.assertRaises(GeneratedWorkerError):
                _validate_source(source, [])


@unittest.skipUnless((supervisor_root() / "registry/evaluators.yaml").is_file(), "需要本机 SupervisorSystem")
class ClusteringExecutionTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="science-cluster-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        source = self.root / "clusters.csv"
        source.write_text("x,y\n" + "".join(f"{(index % 2) * 20 + index % 7 / 10},{index % 11 / 10}\n"
                                            for index in range(80)), encoding="utf-8")
        self.spec = cluster_spec()

    def test_runs_numpy_clustering_without_registered_estimator(self):
        def chat(messages, *, timeout):
            payload = json.loads(messages[-1]["content"])
            self.assertEqual(payload["task_type"], "clustering")
            self.assertEqual(payload["data"]["clustering"]["distance"], "manhattan")
            return {"source": BASELINE_CODE if payload["arm"] == "baseline" else CLUSTER_CODE}

        adapter = SupervisorAdapter(supervisor_root(), generated_chat=chat, offline=True, trusted_generated=True)
        destination = self.root / "pilot"
        with patch.dict(os.environ, {"SCIENTIST_RESOURCE_ROOT": str(self.root)}):
            result = adapter.execute("clustering-study", self.spec, destination)
        self.assertEqual(result["verification_status"], "VERIFIED")
        self.assertGreater(result["metrics"]["delta_silhouette"], 0)
        implementation = read_json(destination / "worker_implementation.json")
        self.assertEqual(implementation["backend_id"], "python_generated")
        self.assertEqual(implementation["arms"]["candidate"]["method_id"], "cluster.numpy_two_means")
        self.assertEqual(implementation["arms"]["candidate"]["implementation_ref"],
                         implementation["source_hashes"]["candidate"])
        self.assertEqual(read_json(destination / "worker_progress.json")["candidate"]["execution"], "SUCCEEDED")
        self.assertIsNone(read_json(destination / "cell-01-candidate/evaluator_input.json")["targets"])

    def test_isolated_backend_fails_closed_without_image(self):
        adapter = SupervisorAdapter(supervisor_root(), offline=True)
        with patch.dict(os.environ, {"SCIENTIST_WORKER_IMAGE": ""}), \
             patch("scientist_core.research.execution.train") as train:
            with self.assertRaisesRegex(ExecutionError, "SCIENTIST_WORKER_IMAGE") as error:
                adapter.execute("clustering-study", self.spec, self.root / "pilot")
        self.assertEqual(error.exception.status, "FAILED_CONDITIONS")
        train.assert_not_called()


class ContainerCommandTests(unittest.TestCase):
    def test_binds_read_only_and_runs_without_network_or_host_credentials(self):
        container = WorkerContainer.__new__(WorkerContainer)
        container.docker, container.image_id = "docker", "sha256:" + "a" * 64
        with TemporaryDirectory() as temporary:
            folder = Path(temporary)
            command = container.command("test", ["-c", "pass"], [(folder, "/input")])
        for argument in ("--network=none", "--pull=never", "--read-only", "--user=65534:65534", "--cap-drop=ALL"):
            self.assertIn(argument, command)
        self.assertIn("target=/input,readonly,bind-recursive=disabled", command[command.index("--mount") + 1])
        self.assertNotIn("SCIENTIST_LLM_API_KEY", " ".join(command))

    @unittest.skipUnless(shutil.which("docker") and os.environ.get("SCIENTIST_WORKER_IMAGE"),
                         "需要 Docker 及本地训练镜像")
    def test_isolation_in_docker(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            folder = root / "input"
            folder.mkdir(mode=0o755)
            (root / "private.txt").write_text("fixture secret", encoding="utf-8")
            container = WorkerContainer(time.monotonic() + 60)
            script = """from pathlib import Path
import socket
assert {name for _, name in socket.if_nameindex()} == {"lo"}
assert not Path("/private.txt").exists()
try:
    Path("/input/unauthorized.txt").write_text("test", encoding="utf-8")
except OSError:
    pass
else:
    raise AssertionError("read-only input was writable")
"""
            log = root / "probe.log"
            result = container.run(["-c", script], log, time.monotonic() + 60, [(folder, "/input")])
            self.assertEqual(result, 0, log.read_text(encoding="utf-8"))
