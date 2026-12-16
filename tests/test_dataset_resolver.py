
"""沿真实 Resolver 与原 PLAN 缓存验收身份、许可和来源锁。"""
from types import SimpleNamespace
import time
from urllib.error import HTTPError

from scientist_core.contracts.loader import now_iso, read_json
from scientist_core.research.dataset_constraints import task_dataset_digest
from scientist_core.research.dataset_resolver import builtin_equivalence, resolve_sources
from scientist_core.research.resources import GENERATED
from scientist_core.stages.research_plan import _verify_public_sources

WDBC = "https://archive.ics.uci.edu/static/public/17/data.csv"


def hypothesis(ref, *, target="Diagnosis", identifier="H1"):
    """提供与生成式实验相容的计划草案。"""
    return {"hypothesis_id": identifier, "related_evidence_ids": [], "dataset_candidates": [ref],
            "candidate_experiment_id": GENERATED, "generated_plan": {
                "task_type": "classification", "dataset": {
                    "ref": ref, "source": "discover:public", "format": "csv", "target": target,
                }, "metrics": {"accuracy": {"recipe": "accuracy", "direction": "maximize"}},
            }}


def official(url, deadline):
    """允许通过身份查到多个版本，返回独立文件和目标语义。"""
    if url.endswith("/api/datasets/list"):
        return {"data": [{"id": 15, "name": "Breast Cancer Wisconsin (Original)"},
                         {"id": 17, "name": "Breast Cancer Wisconsin (Diagnostic)"}]}
    if url.endswith("id=17"):
        identifier, name, target, doi = 17, "Diagnostic", "Diagnosis", "C5DW2B"
    elif url.endswith("id=15"):
        identifier, name, target, doi = 15, "Original", "Class", "C5HP4Z"
    else:
        raise HTTPError(url, 404, "", {}, None)
    return {"status": 200, "data": {"uci_id": identifier, "name": f"Breast Cancer Wisconsin ({name})",
            "dataset_doi": f"10.24432/{doi}", "data_url": f"https://archive.ics.uci.edu/static/public/{identifier}/data.csv",
            "variables": [{"name": target, "role": "Target"}]}}


def probe(row, kind, byte_limit, deadline):
    """模拟公共文件轻量核验通过。"""
    return {**row, "status": "AVAILABLE", "access_status": "AVAILABLE", "size_bytes": 113}


def find(idea, question, **kwargs):
    """走适用于 PLAN 和创新研究的统一解析。"""
    return resolve_sources(idea, [], {"question": question, **kwargs.pop("task", {})},
                           deadline=time.monotonic()+30, byte_limit=1000,
                           get_metadata=kwargs.pop("metadata", official), probe=probe)


def test_named_preference_with_target_selects_diagnostic_without_literature():
    """诊断字段能消歧，同时保留 Original 及原因。"""
    result = find(hypothesis("Wisconsin Breast Cancer"), "优先选择 Wisconsin Breast Cancer")
    available = [row for row in result["candidates"] if row["status"] == "AVAILABLE"]
    assert available[0]["canonical_dataset_id"] == "uci:17"
    assert available[0]["provider"] == "uci"
    assert any(row["canonical_dataset_id"] == "uci:15" for row in result["candidates"])
    assert any(row.get("selection_status") == "TARGET_MISMATCH" for row in result["candidates"])


def test_generic_name_is_ambiguous_and_pinned_file_never_substituted():
    """只锁定名字不自动任选版本，指定文件时检查源。"""
    result = find(hypothesis("Wisconsin Breast Cancer", target="target"), "优先选择 Wisconsin Breast Cancer")
    assert result["selected_source_id"] is None
    assert any(row.get("selection_status") == "AMBIGUOUS" for row in result["candidates"])
    result = find(hypothesis("uci:17"), f"必须使用 {WDBC}", task={"constraints": {"offline": True}})
    assert result["selected_source_id"] is None
    assert {row["url"] for row in result["candidates"]} == {WDBC}


def test_exact_identity_allows_verified_builtin_offline(tmp_path, monkeypatch):
    """离线误配也按硬身份校正，允许经逐行对照的 sklearn 表示。"""
    def no_network(*args, **kwargs):
        raise AssertionError("不得访问网络")
    monkeypatch.setattr("scientist_core.research.dataset_sources.get_dataset_metadata", no_network)
    ctx = SimpleNamespace(path=lambda name: tmp_path / name, state={"created_at": now_iso()},
                          task={"question": "必须使用 UCI Dataset ID 17", "budget": {"max_wall_minutes": 2},
                                "constraints": {"offline": True}})
    result, trace = _verify_public_sources(ctx, [hypothesis("uci:15")], [], {})
    dataset = result[0]["generated_plan"]["dataset"]
    assert dataset["source"] == "builtin:sklearn.breast_cancer"
    assert dataset["target"] == "target"
    assert dataset["source_metadata"]["equivalence"] == builtin_equivalence("sklearn.breast_cancer")
    second, saved = _verify_public_sources(ctx, [hypothesis("uci:15"), hypothesis("uci:15", identifier="H2")], [], {})
    assert second[0] == result[0]
    assert saved["H1"] == trace["H1"]
    assert set(read_json(tmp_path / "plan/dataset_sources.json")) == {"H1", "H2"}


def test_explicit_url_unknown_license_is_retained_but_known_restriction_blocks():
    """用户亲自提供 URL 时未知许可可继续，官方已知限制仍阻断。"""
    explicit = "https://zenodo.org/records/811/files/data.csv"

    def metadata(license_name):
        def get(url, deadline):
            return {"id": 811, "metadata": {"title": "Sensor table", "license": {"id": license_name}},
                    "files": [{"key": "data.csv", "links": {"self": explicit}}]}
        return get

    idea = hypothesis("zenodo:811", target="target")
    unknown = find(idea, f"指定文件 {explicit}", metadata=metadata(None))
    candidate, = unknown["candidates"]
    assert unknown["selected_source_id"] == candidate["source_id"]
    assert candidate["warnings"] == ["LICENSE_UNVERIFIED"]
    restricted = find(idea, f"指定文件 {explicit}", metadata=metadata("cc-by-nc-4.0"))
    assert restricted["selected_source_id"] is None
    assert restricted["candidates"][0]["selection_status"] == "LICENSE_RESTRICTED"
    automatic = find(idea, "必须使用 Zenodo:811", metadata=metadata(None))
    assert automatic["selected_source_id"] is None
    assert automatic["candidates"][0]["access_status"] == "AVAILABLE"


def test_ambiguous_constraint_continues_with_warning_and_parser_detail():
    """约束歧义不再直接终止；数据源可确认时继续并保留原因。"""
    question = "必须使用 UCI ID 17。"
    task = {"question": question}
    snapshot = {
        "version": 1, "task_sha256": task_dataset_digest(task),
        "rules": [{"kind": "ambiguity", "value": "无法可靠确定数据约束的作用域",
                   "evidence": question}],
        "parser": "DETERMINISTIC_FALLBACK",
        "parser_error": "ValueError: 模型漏掉复杂数据约束中的明确 ID",
        "offline": False, "no_paid_apis": False,
    }
    idea = hypothesis("sklearn.breast_cancer", target="target")
    idea["generated_plan"]["dataset"]["source"] = "builtin:sklearn.breast_cancer"
    result = resolve_sources(idea, [], task, deadline=time.monotonic() + 30,
                             byte_limit=1000,
                             get_metadata=lambda *_: (_ for _ in ()).throw(AssertionError("不得访问网络")),
                             probe=lambda *_: (_ for _ in ()).throw(AssertionError("不得探测外部文件")),
                             constraints_snapshot=snapshot)
    assert result["request"]["constraint_status"] == "AMBIGUOUS"
    assert result["selected_source_id"]
    assert "CONSTRAINT_AMBIGUOUS" in result["warnings"][0]
    assert "模型漏掉复杂数据约束中的明确 ID" in result["warnings"][0]
    assert any(row["status"] == "AVAILABLE" and row.get("warnings") for row in result["candidates"])


def test_explicit_identity_overrides_planner_source_under_ambiguity():
    """用户明确指定数据集时，即使存在歧义也强制沿用其身份。"""
    question = "必须使用 UCI ID 17。"
    task = {"question": question}
    snapshot = {
        "version": 1, "task_sha256": task_dataset_digest(task),
        "rules": [{"kind": "require_identity", "value": "uci:17", "evidence": question},
                  {"kind": "ambiguity", "value": "无法可靠确定数据约束的作用域", "evidence": question}],
        "parser": "DETERMINISTIC_FALLBACK", "offline": False, "no_paid_apis": False,
    }
    idea = hypothesis("sklearn.iris", target="target")
    idea["generated_plan"]["dataset"]["source"] = "builtin:sklearn.iris"
    result = resolve_sources(idea, [], task, deadline=time.monotonic() + 30, byte_limit=1000,
                             get_metadata=lambda *_: (_ for _ in ()).throw(AssertionError("不得访问网络")),
                             probe=lambda *_: (_ for _ in ()).throw(AssertionError("不得探测外部文件")),
                             constraints_snapshot=snapshot)
    assert result["request"]["identities"] == ["uci:17"]
    assert result["request"]["constraint_status"] == "AMBIGUOUS"
    selected = next(row for row in result["candidates"] if row["source_id"] == result["selected_source_id"])
    assert selected["canonical_dataset_id"] == "uci:17"


def test_source_warning_keeps_ambiguity_and_parser_detail(tmp_path):
    """歧义放行后，来源核验仍应保存歧义和解析失败警告。"""
    ctx = SimpleNamespace(
        path=lambda name: tmp_path / name,
        state={"created_at": now_iso()},
        task={
            "question": "必须使用 UCI ID 17；如果无法访问，则改用其他数据集。",
            "budget": {"max_wall_minutes": 2},
            "constraints": {"offline": True},
        },
    )
    result, _ = _verify_public_sources(ctx, [hypothesis("uci:15")], [], {})
    metadata = result[0]["generated_plan"]["dataset"]["source_metadata"]
    warnings = metadata.get("warnings", [])
    assert any("作用域不明确" in warning and "未提供模型约束解析器" in warning for warning in warnings)
