"""以真实 PLAN 来源筛选、资源冻结及 Supervisor 配对执行验收数据接入。"""
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from scientist_core.contracts.loader import now_iso, read_json, sha256_file
from scientist_core.research.execution import SupervisorAdapter
from scientist_core.research.resources import GENERATED
from scientist_core.stages.research_plan import _verify_public_sources
from scientist_core.supervisor.registry import BUNDLED_SUPERVISOR
from tests.test_dataset_resolver import hypothesis
from tests.test_research_manager import experiment


KNN = """from sklearn.neighbors import KNeighborsClassifier
from sklearn.preprocessing import StandardScaler
def predict(train_rows, test_rows, seed, resources):
    names = sorted(train_rows[0]["features"])
    train = [[row["features"][key] for key in names] for row in train_rows]
    test = [[row[key] for key in names] for row in test_rows]
    labels = [row["target"] for row in train_rows]
    if SCALED:
        transform = StandardScaler().fit(train)
        train = transform.transform(train)
        test = transform.transform(test)
    return KNeighborsClassifier(n_neighbors=5).fit(train, labels).predict(test).tolist()
"""


def _study(root, question, background, ref, target):
    """沿用 PLAN 的实际解析入口，接收可复现的 Planner 草案。"""
    task = {"task_id": "dataset-integration", "question": question, "domain": "machine-learning",
            "background": background, "deliverables": ["raw_runs"],
            "budget": {"max_wall_minutes": 5, "max_cost_usd": 0}, "constraints": {"no_paid_apis": True}}
    (root / "task.yaml").write_text(yaml.safe_dump(task, allow_unicode=True), encoding="utf-8")
    ctx = SimpleNamespace(path=lambda *names: root.joinpath(*names), task=task, state={"created_at": now_iso()})
    proposed = hypothesis(ref, target=target)
    resolved, trace = _verify_public_sources(ctx, [proposed], [], {})
    selected, = resolved
    assert selected["candidate_experiment_id"] == GENERATED, trace["H1"]["reason"]
    config = selected["generated_plan"]
    config["packages"] = ["sklearn"]
    common = {"generated_plan": config, "executor_id": GENERATED, "task_type": "classification",
              "dataset_ref": config["dataset"]["ref"], "evaluator_ref": "generated.metrics.v1",
              "split_ref": "generated-holdout-v1", "secondary_metrics": [],
              "metric_directions": {"accuracy": "maximize"},
              "resource_budget": {"max_wall_seconds": 60, "max_evaluator_calls": 6}}

    def worker(messages, *, timeout):
        payload = json.loads(messages[-1]["content"])
        return {"source": KNN.replace("SCALED", str(payload["arm"] != "baseline"))}

    return task, common, worker


def test_plan_constraints_bind_offline_mirror_and_confirmation(tmp_path, monkeypatch):
    """冻结镜像后证明两轮实际训练使用同一文件，并阻止用户约束变动。"""
    def network(*args, **kwargs):
        raise TimeoutError("offline fixture")

    monkeypatch.setattr("scientist_core.research.dataset_sources.get_dataset_metadata", network)
    task, common, worker = _study(tmp_path, "必须使用 UCI ID 17，禁止使用 UCI ID 15。",
                                  "目标列为 Diagnosis。", "uci:15", "Diagnosis")
    pilot = tmp_path / "pilot"
    adapter = SupervisorAdapter(BUNDLED_SUPERVISOR, generated_chat=worker, trusted_generated=True,
                                input_run=tmp_path, offline=True)
    pilot_result = adapter.execute("dataset-mirror-study", {**experiment("PILOT", [42]), **common}, pilot)
    confirm = tmp_path / "confirmation"
    confirmed = adapter.execute("dataset-mirror-study", {**experiment("CONFIRMATION", [42, 43]), **common},
                                confirm, pilot)
    assert pilot_result["verification_status"] == confirmed["verification_status"] == "VERIFIED"
    snapshot = read_json(pilot / "resources/manifest.json")
    data = snapshot["dataset"]
    assert data["canonical_dataset_id"] == "uci:17" and data["target_column"] == "target"
    assert data["equivalence"]["verification_status"] == "VERIFIED"
    digest = sha256_file(pilot / "resources/dataset")
    assert sha256_file(confirm / "resources/dataset") == digest == data["representation_artifact_sha256"]
    assert read_json(confirm / "resources/manifest.json") == snapshot


@pytest.mark.skipif(os.environ.get("SCIENTIST_DATASET_SMOKE") != "1", reason="真实平台数据接入需显式启用")
@pytest.mark.parametrize("slug,question,background,ref,target,expected", [
    ("exact", "必须使用 UCI ID 17，不能使用 UCI ID 15。", "目标列为 Diagnosis。", "uci:15", "Diagnosis", "uci:17"),
    ("flexible", "希望选用有开放许可且带品种标签的葡萄酒化学测量表格数据集。", "", "Wine", "class", "uci:109"),
])
def test_downloaded_dataset_runs_both_experiment_stages(tmp_path, slug, question, background, ref, target, expected):
    """用真实公开文件训练 Pilot 和离线 Confirmation，固定模型答复便于复现。"""
    output = os.environ.get("SCIENTIST_DATASET_SMOKE_OUTPUT")
    root = Path(output) / slug if output else tmp_path
    root.mkdir(parents=True, exist_ok=True)
    _, common, worker = _study(root, question, background, ref, target)
    pilot = root / "pilot"
    adapter = SupervisorAdapter(BUNDLED_SUPERVISOR, generated_chat=worker, trusted_generated=True, input_run=root)
    result = adapter.execute("dataset-source-study", {**experiment("PILOT", [42]), **common}, pilot)
    data = read_json(pilot / "resources/manifest.json")["dataset"]
    assert data["canonical_dataset_id"] == expected
    assert data["provenance"] == "AUTOMATIC_PROVIDER"
    assert data["license_status"] == "VERIFIED"
    assert data["downloaded_artifact_sha256"] == sha256_file(pilot / "resources/dataset")
    adapter.offline = True
    confirm = root / "confirmation"
    confirmed = adapter.execute("dataset-source-study", {**experiment("CONFIRMATION", [42, 43]), **common}, confirm, pilot)
    assert sha256_file(confirm / "resources/dataset") == data["downloaded_artifact_sha256"]
    assert result["verification_status"] == confirmed["verification_status"] == "VERIFIED"
    print(slug, expected, data["rows"], data["downloaded_artifact_sha256"], result["metrics"], confirmed["metrics"])
