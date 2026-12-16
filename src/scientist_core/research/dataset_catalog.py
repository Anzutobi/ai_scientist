
"""研究数据集身份、来源和本机加载元数据，供 Planner 与 Resolver 查询。"""
from __future__ import annotations

from copy import deepcopy
from functools import lru_cache
from pathlib import Path
import re
import unicodedata

from .catalog import load_dataset_bundle

_UCI_ROOT = "https://archive.ics.uci.edu/dataset/"
_BREAST_ALIASES = ("Breast Cancer Wisconsin", "Wisconsin Breast Cancer")


def _entry(dataset_id: str, name: str, task_type: str, *, aliases=(), canonical_id: str | None = None,
           source_page: str | None = None, upstream_target: str | None = None, doi: str | None = None,
           license_name: str | None = None, rows: int | None = None, feature_count: int | None = None,
           id_columns=(), domains=(), upstream_target_classes=None) -> dict:
    """登记可验证的数据集身份和上游数据引用。"""
    provider, _, provider_id = dataset_id.partition(":")
    is_builtin = dataset_id.startswith("sklearn.")
    return {
        "dataset_id": dataset_id, "canonical_id": canonical_id or dataset_id,
        "name": name, "aliases": list(aliases), "provider": "sklearn" if is_builtin else provider,
        "provider_dataset_id": dataset_id if is_builtin else provider_id,
        "task_types": [task_type], "modality": "tabular", "domains": list(domains),
        "source_page": source_page, "doi": doi, "license": license_name,
        "license_status": "VERIFIED" if license_name else "LICENSE_UNVERIFIED",
        "rows": rows, "feature_count": feature_count,
        "target_name": "target" if is_builtin else upstream_target, "upstream_target": upstream_target,
        "id_columns": list(id_columns), "upstream_target_classes": upstream_target_classes,
        "builtin_source": f"builtin:{dataset_id}" if is_builtin else None,
    }


DATASETS = (
    _entry("sklearn.iris", "Iris", "classification", aliases=("Iris flowers",), domains=("botany",),
           source_page=_UCI_ROOT + "53/iris", license_name="CC BY 4.0"),
    _entry("sklearn.wine", "Wine Recognition", "classification", aliases=("Wine",), domains=("chemistry",),
           source_page=_UCI_ROOT + "109/wine", license_name="CC BY 4.0"),
    _entry("sklearn.breast_cancer", "Breast Cancer Wisconsin (Diagnostic)", "classification",
           aliases=(*_BREAST_ALIASES, "Wisconsin Breast Cancer Diagnostic", "WDBC"), canonical_id="uci:17",
           source_page=_UCI_ROOT + "17/breast+cancer+wisconsin+diagnostic",
           upstream_target="Diagnosis", doi="10.24432/C5DW2B", license_name="CC BY 4.0", domains=("medical",),
           upstream_target_classes={"M": "malignant", "B": "benign"}),
    _entry("sklearn.digits", "Optical Recognition of Handwritten Digits", "classification",
           aliases=("Digits", "Handwritten Digits"), domains=("image",),
           source_page=_UCI_ROOT + "80/optical+recognition+of+handwritten+digits", license_name="CC BY 4.0"),
    _entry("sklearn.diabetes", "Diabetes Progression", "regression",
           aliases=("Diabetes",), domains=("medical",)),
    _entry("uci:53", "Iris", "classification", aliases=("Iris flowers",), domains=("botany",),
           source_page=_UCI_ROOT + "53/iris", doi="10.24432/C56C76", license_name="CC BY 4.0"),
    _entry("uci:109", "Wine", "classification", aliases=("Wine Recognition",), domains=("chemistry",),
           source_page=_UCI_ROOT + "109/wine", doi="10.24432/C5PC7J", license_name="CC BY 4.0"),
    _entry("uci:15", "Breast Cancer Wisconsin (Original)", "classification",
           aliases=(*_BREAST_ALIASES, "Wisconsin Breast Cancer Original"),
           source_page=_UCI_ROOT + "15/breast+cancer+wisconsin+original",
           upstream_target="Class", doi="10.24432/C5HP4Z", license_name="CC BY 4.0",
           rows=699, feature_count=9, id_columns=("Sample_code_number",), domains=("medical",),
           upstream_target_classes={"2": "benign", "4": "malignant"}),
)


# 权威 CSV 按原始字节保存，供离线校验用。字段列表与目标编码出自两个数据发布方。
_WDBC_FIELDS = ("radius", "texture", "perimeter", "area", "smoothness", "compactness",
                "concavity", "concave_points", "symmetry", "fractal_dimension")
EQUIVALENCE_CONFIGS = {
    "sklearn.breast_cancer": {
        "config_version": "wdbc-uci-sklearn-v1",
        "canonical_dataset_id": "uci:17",
        "upstream": {"provider": "uci", "provider_dataset_id": "17", "version": "uci-17-pinned-3487b754",
                     "source": "https://archive.ics.uci.edu/static/public/17/data.csv"},
        "upstream_fixture": Path(__file__).with_name("data") / "uci-17.csv",
        "representation": {"provider": "sklearn", "provider_dataset_id": "sklearn.breast_cancer",
                           "version": "sklearn-wdbc-ordered"},
        "source_artifact_sha256": "3487b754ff02c93cdc8a18afafe223961d9cfbfdb932e57483e52581042767d7",
        "field_mapping": {
            **{f"{name}{group}": prefix + name.replace("_", " ")
               for group, prefix in enumerate(("mean ", "", "worst "), 1) for name in _WDBC_FIELDS},
            "Diagnosis": "target",
        },
        "target_column": "Diagnosis",
        "label_mapping": {"M": 0, "B": 1},
        "target_classes": {"0": "malignant", "1": "benign"},
        "omitted_columns": ["ID"],
        "alignment": {
            "method": "ordered",
            "evidence": "scikit-learn documents a copy of the UCI Diagnostic release, and declaration pins the official CSV order.",
        },
        "transformation_description": "删除 UCI ID，按原样本顺序重命名特征，M 映射到 0，B 映射到 1。",
    },
}
for _field in _WDBC_FIELDS:
    EQUIVALENCE_CONFIGS["sklearn.breast_cancer"]["field_mapping"][f"{_field}2"] = _field.replace("_", " ") + " error"


@lru_cache(maxsize=len(DATASETS))
def _builtin_fields(ref: str) -> dict:
    """仅缓存元数据，供 Planner 了解本机表示中的实际列与标签。"""
    bundle = load_dataset_bundle(ref)
    names = list(bundle.get("feature_names", ()))
    return {
        "rows": len(bundle.data), "feature_count": bundle.data.shape[1], "feature_names": names,
        "target_classes": {str(index): str(name) for index, name in enumerate(bundle.get("target_names", ()))},
    }


def dataset_catalog() -> list[dict]:
    """为主流程和创新 Planner 提供与实验执行器目录独立的数据目录。"""
    rows = deepcopy(list(DATASETS))
    for row in rows:
        if row["builtin_source"]:
            try:
                row.update(deepcopy(_builtin_fields(row["dataset_id"])))
            except ImportError:
                row["builtin_source"] = None
    return rows


def dataset_name_key(name: str) -> tuple[str, ...]:
    """正规化大小写、标点和词序以比较注册的别名。"""
    normalized = unicodedata.normalize("NFKC", name).casefold()
    return tuple(sorted(re.findall(r"[^\W_]+", normalized)))


def find_datasets(query: str) -> list[dict]:
    """解析精确 ID 或名称别名，同时返回共享短名称的所有身份。"""
    rows = dataset_catalog()
    exact = [row for row in rows if query.strip().casefold() in (row["dataset_id"], row["canonical_id"])]
    if exact:
        return exact
    key = dataset_name_key(query)
    return [row for row in rows if key and any(
        dataset_name_key(name) == key for name in (row["name"], *row["aliases"])
    )]
