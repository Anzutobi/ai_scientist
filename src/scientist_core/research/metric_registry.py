"""保存历史评分配方与独立审核的版本化指标定义。"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

from ..contracts.loader import now_iso, read_json
from .metric_definition import METRIC_DEFINITION_REVIEW, definition_origin_supported
from .generated_evaluator import AUDIT_METRICS, DIRECTIONS, PROBABILITY_METRICS, validate_metrics

METRIC_CONSTRUCTS = {
    "accuracy": ("classification_performance",),
    "macro_f1": ("balanced_classification", "classification_performance"),
    "balanced_accuracy": ("balanced_classification", "classification_performance"),
    "class_precision": ("class_precision",),
    "class_recall": ("class_recall",),
    "ece": ("probability_calibration",),
    "brier_score": ("probability_quality", "probability_calibration"),
    "selection_stability_jaccard": ("feature_selection_stability",),
    "pseudo_label_accuracy": ("pseudo_label_accuracy",),
    "pseudo_label_coverage": ("pseudo_label_coverage",),
    "mae": ("regression_error",),
    "rmse": ("regression_error",),
    "ari": ("clustering_quality",),
    "nmi": ("clustering_quality",),
    "silhouette": ("clustering_quality",),
    "exact_match": ("exact_match", "classification_performance"),
}

# Metric Raw Inputs 与 Metric Result/Statistical Aggregation 分开登记。
# 当前执行器只支持这些真实存在的输入来源；未知指标不使用隐式默认契约。
PREDICTION_RECIPES = (set(DIRECTIONS) - PROBABILITY_METRICS - AUDIT_METRICS
                      - {"silhouette", "selection_stability_jaccard"}) | {
                          "mean_formula", "confusion_formula"}


def _contract(input_source: str, *, operation: str, scope: str, outputs: list[str],
              raw_inputs: list[str], provenance: str, aggregation: str = "paired_improvement",
              limitation: str | None = None, formal_claim_allowed: bool = True) -> dict:
    producer = {"operation": operation, "scope": scope, "required_outputs": list(outputs)}
    if input_source == "selection_sets":
        producer["minimum_resamples"] = 2
    contract = {
        "input_source": input_source, "input_producer": producer,
        "raw_inputs": list(raw_inputs), "metric_result": "scalar_metric_value",
        "statistical_aggregation": aggregation, "analysis_unit": "paired_seed",
        "provenance": provenance, "formal_claim_allowed": formal_claim_allowed,
    }
    if limitation:
        contract["limitation"] = limitation
    return contract


def measurement_contract(metric_name: str, definition: dict | None = None) -> dict | None:
    """返回指标原始输入、Producer 与统计聚合的分层契约；未知指标返回 None。"""
    recipe = _metric_recipe(metric_name, definition)
    if recipe is None:
        return None
    if recipe == "lifecycle":
        return _contract("metric_artifact", operation="metric_only", scope="feature_matrix_only",
                         outputs=["metric_artifact"], raw_inputs=[], provenance="execution_bound")
    if recipe in PROBABILITY_METRICS:
        return _contract(
            "probabilities", operation="probability_predictions", scope="feature_matrix_only",
            outputs=["predictions", "probabilities"],
            raw_inputs=["predictions", "probabilities", "reference_labels"],
            provenance="execution_bound",
        )
    if recipe == "silhouette":
        return _contract(
            "features", operation="training_fold_split", scope="feature_matrix_only",
            outputs=["features", "predictions"], raw_inputs=["features", "cluster_assignments"],
            provenance="execution_bound",
        )
    if recipe in AUDIT_METRICS:
        return _contract(
            "pseudo_label_audit", operation="pseudo_label_pool", scope="training_fold_only",
            outputs=["pseudo_label_audit"], raw_inputs=["pseudo_label_audit"],
            provenance="executor_audited",
        )
    if recipe == "selection_stability_jaccard":
        return _contract(
            "selection_sets", operation="repeated_subsampling", scope="training_fold_only",
            outputs=["selection_sets"], raw_inputs=["selection_sets"],
            provenance="worker_reported_only", aggregation="paired_improvement",
            limitation=("当前 Executor 只核验 Worker 返回的多个特征集合，未独立验证其来自重复子采样；"
                        "缺少可核验的 resample_id、训练折哈希或选择器哈希，不能据此宣称完整过程溯源。"),
            formal_claim_allowed=False,
        )
    if recipe in PREDICTION_RECIPES:
        return _contract(
            "predictions", operation="metric_only", scope="feature_matrix_only",
            outputs=["predictions"], raw_inputs=["predictions", "reference_labels"],
            provenance="execution_bound",
        )
    return None


def _metric_recipe(metric_name: str, definition: dict | None) -> str | None:
    if isinstance(definition, dict) and definition.get("recipe"):
        recipe = str(definition["recipe"])
        if recipe != "registered":
            return recipe
        return _registered_recipe(metric_name)
    if metric_name in DIRECTIONS:
        return metric_name
    return _registered_recipe(metric_name)


def _registered_recipe(metric_name: str) -> str | None:
    try:
        path = _file(metric_name)
    except ValueError:
        return None
    if not path.is_file():
        return None
    return str(_read(metric_name)["snapshot"]["definition"].get("recipe"))


def endpoint_problem(hypothesis: dict, directions: dict) -> str | None:
    """在评价或调度时校验主终点与登记配方、方向和构念一致。"""
    endpoint = hypothesis.get("primary_endpoint")
    if endpoint is None:
        return None
    metric, construct = endpoint["metric"], endpoint["construct"]
    if directions.get(metric) != endpoint["direction"] or metric not in hypothesis["metric_candidates"]:
        return "主要终点必须使用候选登记且方向一致的可计算指标"
    config = hypothesis.get("generated_plan", {})
    definition = config.get("metrics", {}).get(metric, {})
    recipe = definition.get("recipe", metric)
    known = ((definition.get("construct"),) if recipe == "lifecycle" else METRIC_CONSTRUCTS.get(recipe, ()))
    if construct not in known and not (construct == "research_specific" and recipe not in DIRECTIONS and recipe != "lifecycle"):
        return f"指标 {metric} 的配方 {recipe} 不能测量所选构念 {construct}"
    secondary = hypothesis.get("secondary_endpoints", [])
    if metric in secondary or set(secondary) - (set(directions) & set(hypothesis["metric_candidates"])):
        return "辅助终点必须使用不同于主终点的登记指标"
    return None


def _directory() -> Path:
    """允许部署指定持久卷，默认由项目内各运行共享。"""
    return Path(os.environ.get("SCIENTIST_METRIC_REGISTRY") or
                Path(__file__).resolve().parents[3] / "runs/.metric-registry")


def metric_storage_key(name: str) -> str:
    """为登记和审查文件派生短路径名，并保留历史指标的文件名。"""
    if not re.fullmatch(r"[a-z][a-z0-9_]*", name):
        raise ValueError("指标名不符合注册表约束")
    if len(name) <= 36:
        return name
    # 连字符在逻辑指标 ID 中不可用，因此短路径键与历史名称不重叠。
    return "long-" + hashlib.sha256(name.encode("ascii")).hexdigest()[:32]


def _file(name: str) -> Path:
    """定位历史配方登记文件。"""
    return _directory() / f"metric-{metric_storage_key(name)}.json"


def _digest(value: dict) -> str:
    """对定义与引用按稳定的 JSON 表示计算身份。"""
    data = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


def _read(name: str) -> dict:
    """核对磁盘定义与其注册摘要，拒绝不完整记录。"""
    record = read_json(_file(name))
    snapshot = record["snapshot"]
    if (snapshot.get("name") != name or _digest(snapshot) != record.get("registration_sha256")
            or not re.fullmatch(r"[0-9a-f]{64}", record.get("first_review_sha256", ""))):
        raise ValueError(f"登记指标 {name} 的内容与摘要不符")
    if "measurement_contract" in snapshot:
        expected = measurement_contract(name, snapshot.get("definition"))
        if expected != snapshot["measurement_contract"]:
            raise ValueError(f"登记指标 {name} 的测量输入契约与定义不一致")
    return record


def registered_metrics() -> dict:
    """向 Planner 提供可复用的指标名和所需的不可变引用。"""
    refs = {}
    for path in sorted(_directory().glob("metric-*.json")):
        key = path.stem.removeprefix("metric-")
        name = read_json(path)["snapshot"]["name"] if key.startswith("long-") else key
        if _file(name) != path:
            raise ValueError(f"登记指标 {name} 与存储路径不符")
        record = _read(name)
        refs[name] = {"recipe": "registered", "registration_sha256": record["registration_sha256"]}
    return refs


def is_registered(name: str) -> bool:
    """在协议审查前确认当前名称是否已被现有定义占用。"""
    return _file(name).is_file()


def expand_registered_metrics(config: dict) -> dict:
    """在写入计划前将引用解析为完整评分定义，后续执行沿用快照。"""
    if not isinstance(config.get("metrics"), dict):
        raise ValueError("生成式评价方案须提供指标名到定义的映射")
    definitions = config["metrics"].copy()
    for name, definition in definitions.items():
        if not isinstance(definition, dict):
            raise ValueError(f"指标 {name} 的定义必须是对象")
        if definition.get("recipe") in DIRECTIONS:
            definitions[name] = {key: value for key, value in definition.items() if key != "checks"}
        if definition.get("recipe") != "registered":
            continue
        if set(definition) != {"recipe", "registration_sha256"}:
            raise ValueError(f"登记引用 {name} 不能覆盖已核验的定义")
        record = _read(name)
        snapshot = record["snapshot"]
        if record["registration_sha256"] != definition["registration_sha256"] or snapshot["task_type"] != config["task_type"]:
            raise ValueError(f"登记指标 {name} 的版本或任务类型不匹配")
        definitions[name] = dict(snapshot["definition"])
    return {**config, "metrics": definitions}


def verified_metric_source(name: str, definition: dict, task_type: str, evidence: list[dict]) -> dict:
    """新定义须绑定可核对的原文，复用时沿用上一次冻结的证据。"""
    if _file(name).exists():
        snapshot = _read(name)["snapshot"]
        if snapshot["definition"] != definition or snapshot["task_type"] != task_type:
            raise ValueError(f"指标 {name} 已登记另一份定义，请复用原定义或给新定义使用不同名称")
        return snapshot["source"]
    quote = definition.get("source_quote", "")
    for row in evidence:
        if row.get("paper_id") != definition.get("paper_id") or len(quote.strip()) < 12:
            continue
        for field in row.get("fields", {}).get("metrics", []):
            if quote in field.get("quote", "") and field.get("locator") and row.get("source_url"):
                return {"paper_id": row["paper_id"], "source_url": row["source_url"],
                        "quote": quote, "locator": field["locator"]}
    raise ValueError(f"指标 {name} 需要已读论文的 paper_id 和 metrics 原文引句 source_quote")


def publish_metric(name: str, definition: dict, task_type: str, source: dict, review_sha: str) -> str:
    """在独立审核通过后完整发布；并发发布不能覆盖另一实验的定义。"""
    validate_metrics({name: definition}, task_type)
    if not re.fullmatch(r"[0-9a-f]{64}", review_sha):
        raise ValueError("项目登记需要已批准审核记录的 SHA-256")
    contract = measurement_contract(name, definition)
    if contract is None:
        raise ValueError(f"指标 {name} 的配方没有可核验的测量输入契约")
    snapshot = {"name": name, "definition": definition, "task_type": task_type, "source": source,
                "measurement_contract": contract}
    identity = _digest(snapshot)
    path = _file(name)
    record = {"snapshot": snapshot, "registration_sha256": identity, "first_review_sha256": review_sha}
    _publish_immutable(path, record, "registration_sha256")
    return identity


def _publish_immutable(path: Path, record: dict, hash_key: str) -> None:
    """以原子方式登记同一内容，并拒绝覆盖同一版本的不同内容。"""
    path.parent.mkdir(exist_ok=True, parents=True)
    with NamedTemporaryFile(dir=path.parent, suffix=".tmp", mode="w", encoding="utf-8", delete=False) as tmp:
        temporary = Path(tmp.name)
        json.dump(record, tmp, ensure_ascii=False, indent=2, allow_nan=False)
    try:
        try:
            os.link(temporary, path)
        except FileExistsError:
            saved = read_json(path)
            if (saved.get(hash_key) != record[hash_key]
                    or _digest(saved.get("snapshot")) != record[hash_key]):
                raise ValueError(f"并发登记冲突：{path.name} 的版本内容不同")
    finally:
        temporary.unlink(missing_ok=True)


def _definition_file(metric_id: str, version: str) -> Path:
    """将版本化 Definition 与历史公式文件放在同一共享目录的不同位置。"""
    if not re.fullmatch(r"[0-9]{1,5}\.[0-9]{1,5}(\.[0-9]{1,5})?", version):
        raise ValueError("指标定义版本无效")
    return _directory() / "definitions" / metric_storage_key(metric_id) / f"{version}.json"


def get_metric_definition(metric_id: str, version: str) -> dict | None:
    """按精确版本从 Registry 查找科学定义，并核验其来源和定义审核。"""
    path = _definition_file(metric_id, version)
    if not path.is_file():
        return None
    record = read_json(path)
    snapshot = record["snapshot"]
    review = record["definition_review"]
    if (not definition_origin_supported(snapshot)
            or snapshot.get("metric_id") != metric_id or snapshot.get("version") != version
            or record.get("definition_status") != "APPROVED"
            or _digest(snapshot) != record.get("definition_sha256")
            or _digest(review) != record.get("definition_review_sha256")
            or review.get("kind") != METRIC_DEFINITION_REVIEW or review.get("verdict") != "APPROVED"
            or review.get("agent_reviewed") is not True
            or review.get("draft", {}).get("definition") != snapshot
            or review.get("record_sha256") != _digest({k: v for k, v in review.items() if k != "record_sha256"})):
        raise ValueError(f"指标定义 {metric_id} {version} 与定义审核记录不一致")
    return record


def approved_metric_definitions() -> list[dict]:
    """向 Planner 提供已审核定义的内容，供判断构念、原始输入及适用条件。"""
    definitions = []
    for path in sorted((_directory() / "definitions").glob("*/*.json")):
        key = path.parent.name
        metric_id = read_json(path)["snapshot"]["metric_id"] if key.startswith("long-") else key
        if _definition_file(metric_id, path.stem) != path:
            raise ValueError(f"指标定义 {metric_id} 与存储路径不符")
        definitions.append(get_metric_definition(metric_id, path.stem)["snapshot"])
    return definitions


def publish_metric_definition(review: dict) -> dict:
    """仅登记独立审核通过的定义，按版本返回供实验协议冻结的引用。"""
    draft = review.get("draft") or {}
    definition = draft.get("definition")
    if (review.get("kind") != METRIC_DEFINITION_REVIEW or review.get("verdict") != "APPROVED"
            or review.get("agent_reviewed") is not True or not definition or not definition_origin_supported(definition)
            or review.get("record_sha256") != _digest({k: v for k, v in review.items() if k != "record_sha256"})
            or _digest(draft) != review.get("draft_sha256") or _digest(definition) != draft.get("definition_sha256")):
        raise ValueError("只接受可追溯的 APPROVED 指标定义审核")
    metric_id, version = definition["metric_id"], definition["version"]
    if metric_id in DIRECTIONS:
        raise ValueError(f"指标 {metric_id} 已绑定平台内置定义")
    parent = definition.get("parent_version")
    if parent and (parent == version or get_metric_definition(metric_id, parent) is None):
        raise ValueError(f"指标定义 {metric_id} 的父版本不存在")
    reference = {"metric_id": metric_id, "version": version, "definition_sha256": _digest(definition)}
    record = {
        "snapshot": definition,
        "definition_status": "APPROVED",
        "executable_status": "NOT_IMPLEMENTED",
        "definition_sha256": reference["definition_sha256"],
        "created_at": now_iso(),
        "definition_review": review,
        "definition_review_sha256": _digest(review),
    }
    _publish_immutable(_definition_file(metric_id, version), record, "definition_sha256")
    get_metric_definition(metric_id, version)
    return reference

def publish_executable_metric(review: dict) -> dict:
    """在实现审核通过后先存两个不可变对象，最后发布可执行绑定。"""
    from .metric_adapter import adapter_is_compatible
    from .metric_definition import METRIC_IMPLEMENTATION_REVIEW
    from .metric_implementation import VALIDATION_LEVEL, assert_validation_approval, verify_implementation

    if (review.get("kind") != METRIC_IMPLEMENTATION_REVIEW or review.get("verdict") != "APPROVED"
            or review.get("agent_reviewed") is not True
            or review.get("record_sha256") != _digest({k: v for k, v in review.items() if k != "record_sha256"})):
        raise ValueError("只接受批准的 Implementation Review 记录")
    draft = review["draft"]
    definition, implementation, adapter, manifest, report = (
        draft[key] for key in ("definition", "implementation", "adapter", "manifest", "validation")
    )
    if _digest(draft) != review.get("draft_sha256"):
        raise ValueError("Implementation Review 草案摘要不一致")
    approved = get_metric_definition(definition["metric_id"], definition["version"])
    if (approved is None or approved["snapshot"] != definition
            or approved["definition_review_sha256"] != draft["definition_review_sha256"]):
        raise ValueError("未绑定独立审核的定义版本")
    verify_implementation(definition, implementation)
    assert_validation_approval(report, definition, implementation, adapter, manifest)
    if not adapter_is_compatible(adapter, definition, manifest):
        raise ValueError("适配器与已审核的产物结构不兼容")
    directory = _definition_file(definition["metric_id"], definition["version"]).with_suffix("")
    bindings = {}
    for kind, snapshot in (("implementation", implementation), ("adapter", adapter)):
        identity = snapshot[f"{kind}_id"]
        version = snapshot["version"]
        content_hash = _digest(snapshot)
        if not re.fullmatch(r"[0-9a-f.]{1,40}", version):
            raise ValueError("指标实现或适配器的版本引用无效")
        bindings[kind] = {"id": identity, "version": version, "sha256": content_hash}
        object_path = directory / kind / metric_storage_key(identity) / f"{version}.json"
        _publish_immutable(object_path, {
            "snapshot": snapshot, "sha256": content_hash, "created_at": now_iso(),
            "initial_implementation_review_sha256": review["record_sha256"],
        }, "sha256")
    binding = {
        **bindings, "definition": {"metric_id": definition["metric_id"], "version": definition["version"],
                                   "sha256": approved["definition_sha256"]},
        "artifact_schema_id": manifest["artifact_schema_id"], "validation_level": VALIDATION_LEVEL,
        "validation_report_sha256": report["report_sha256"],
        "definition_review_sha256": approved["definition_review_sha256"],
        "implementation_review_sha256": review["record_sha256"], "status": "READY",
    }
    binding_hash = _digest(binding)
    _publish_immutable(directory / "ready" / f"{binding_hash}.json", {
        "snapshot": binding, "sha256": binding_hash, "review": review, "created_at": now_iso(),
    }, "sha256")
    return {**binding, "binding_sha256": binding_hash}


def load_executable_metric(binding: dict) -> dict:
    """按协议冻结的引用读取 READY 指标并检查全部依赖与审查摘要。"""
    from .metric_definition import METRIC_IMPLEMENTATION_REVIEW
    from .metric_implementation import assert_validation_approval, verify_implementation

    reference = binding["definition"]
    directory = _definition_file(reference["metric_id"], reference["version"]).with_suffix("")
    binding_hash = binding["binding_sha256"]
    if not re.fullmatch(r"[0-9a-f]{64}", binding_hash):
        raise ValueError("可执行绑定摘要无效")
    record = read_json(directory / "ready" / f"{binding_hash}.json")
    if (_digest(record["snapshot"]) != binding_hash or record.get("sha256") != binding_hash
            or {**record["snapshot"], "binding_sha256": binding_hash} != binding or binding["status"] != "READY"):
        raise ValueError("可执行绑定摘要不匹配")
    definition_record = get_metric_definition(reference["metric_id"], reference["version"])
    if (not definition_record or definition_record["definition_sha256"] != reference["sha256"]
            or definition_record["definition_review_sha256"] != binding["definition_review_sha256"]):
        raise ValueError("可执行绑定与已批准的指标定义不匹配")
    loaded = {"definition": definition_record["snapshot"]}
    for kind in ("implementation", "adapter"):
        ref = binding[kind]
        if not re.fullmatch(r"[0-9a-f.]{1,40}", ref["version"]):
            raise ValueError("指标实现或适配器引用无效")
        item = read_json(directory / kind / metric_storage_key(ref["id"]) / f"{ref['version']}.json")
        if item["sha256"] != ref["sha256"] or _digest(item["snapshot"]) != ref["sha256"]:
            raise ValueError(f"指标 {kind} 对象摘要不匹配")
        loaded[kind] = item["snapshot"]
    review = record["review"]
    draft = review["draft"]
    if (review["kind"] != METRIC_IMPLEMENTATION_REVIEW or review["verdict"] != "APPROVED"
            or review.get("agent_reviewed") is not True
            or review["record_sha256"] != binding["implementation_review_sha256"]
            or _digest({k: v for k, v in review.items() if k != "record_sha256"}) != review["record_sha256"]
            or any(draft[key] != value for key, value in loaded.items())
            or draft["validation"]["report_sha256"] != binding["validation_report_sha256"]):
        raise ValueError("已注册的实现审核记录发生变化")
    assert_validation_approval(draft["validation"], loaded["definition"], loaded["implementation"],
                               loaded["adapter"], draft["manifest"])
    verify_implementation(loaded["definition"], loaded["implementation"])
    return loaded


def executable_metric_bindings(metric_id: str, version: str) -> list[dict]:
    """列出精确 Definition 版本已发布的兼容组合。"""
    directory = _definition_file(metric_id, version).with_suffix("")
    bindings = []
    for path in sorted((directory / "ready").glob("*.json")):
        record = read_json(path)
        binding = {**record["snapshot"], "binding_sha256": path.stem}
        if binding["definition"]["metric_id"] != metric_id or binding["definition"]["version"] != version:
            raise ValueError("可执行绑定的版本路径不匹配")
        load_executable_metric(binding)
        bindings.append(binding)
    return bindings


def resolve_executable_metric(metric_id: str, version: str, artifact_manifest: dict) -> dict | None:
    """按真实 Artifact Schema 解析已完整审核的可执行实现。"""
    from .metric_adapter import adapter_is_compatible

    for binding in executable_metric_bindings(metric_id, version):
        if binding["artifact_schema_id"] == artifact_manifest["artifact_schema_id"]:
            loaded = load_executable_metric(binding)
            if adapter_is_compatible(loaded["adapter"], loaded["definition"], artifact_manifest):
                return binding
    return None
