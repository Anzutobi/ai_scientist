# -*- coding: utf-8 -*-
"""YAML/JSON 读取、原子写入与 JSON Schema 校验。

Schema 的权威定义在项目根目录 ``schemas/``；本模块只负责加载与执行。
校验入口：

* ``validate_artifact(name, data)``：内存对象；
* ``validate_json(path, name)`` / ``validate_jsonl(path, name)``：文件；
* ``load_task(path)``：读 task.yaml 并校验。
"""

from __future__ import annotations

import functools
import hashlib
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable

import jsonschema
import yaml

SCHEMA_ENV = "SCIENTIST_SCHEMAS"
SCHEMA_FILES = {
    "task": "task.schema.json",
    "dataset_constraints": "dataset_constraints.schema.json",
    "evidence": "evidence.schema.json",
    "plan": "plan.schema.json",
    "run": "run.schema.json",
    "issue": "issue.schema.json",
    "case": "case.schema.json",
    "factor": "factor.schema.json",
    "proposal": "proposal.schema.json",
    "memory": "memory.schema.json",
    "research_plan": "research_plan.schema.json",
    "research_mode": "research_mode.schema.json",
    "user_experiment_spec": "user_experiment_spec.schema.json",
    "innovation_frame": "innovation_frame.schema.json",
    "innovation_discovery": "innovation_discovery.schema.json",
    "knowledge_report": "knowledge_report.schema.json",
    "idea_card": "idea_card.schema.json",
    "idea_review": "idea_review.schema.json",
    "experiment_idea_review": "experiment_idea_review.schema.json",
    "hypothesis": "hypothesis.schema.json",
    "metric_artifact_manifest": "metric_artifact_manifest.schema.json",
    "metric_need": "metric_need.schema.json",
    "metric_definition_proposal": "metric_definition_proposal.schema.json",
    "experiment": "experiment.schema.json",
    "scientific_protocol": "scientific_protocol.schema.json",
    "protocol_issue": "protocol_issue.schema.json",
    "generated_plan": "generated_plan.schema.json",
    "run_assessment": "run_assessment.schema.json",
    "research_tree": "research_tree.schema.json",
    "paper_evidence": "paper_evidence.schema.json",
    "analysis_task": "analysis_task.schema.json",
    "analysis_record": "analysis_record.schema.json",
    "analysis_report": "analysis_report.schema.json",
    "experiment_dossier": "experiment_dossier.schema.json",
    "failure_record": "failure_record.schema.json",
    "research_decision": "research_decision.schema.json",
    "exploration_plan": "exploration_plan.schema.json",
    "writer_input": "writer_input.schema.json",
    "writer_claim": "writer_claim.schema.json",
    "claim_plan": "claim_plan.schema.json",
    "claim_evidence": "claim_evidence.schema.json",
    "budget_amendment": "budget_amendment.schema.json",
}


class ContractError(ValueError):
    """输入文件或数据不符合契约。"""

    def __init__(self, message: str, *, field_path: str | None = None):
        """保留可供调用方定向修订的校验位置。"""
        super().__init__(message)
        self.field_path = field_path


def now_iso() -> str:
    """UTC 时间，秒级，``Z`` 结尾。"""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


@functools.lru_cache(maxsize=1)
def schemas_dir() -> Path:
    """定位 schemas 目录：环境变量 > 源码树根 > 包内（预留给未来打包）。"""
    candidates = []
    override = os.environ.get(SCHEMA_ENV)
    if override:
        candidates.append(Path(override))
    candidates.append(Path(__file__).resolve().parents[3] / "schemas")
    candidates.append(Path(__file__).resolve().parents[1] / "schemas")
    for candidate in candidates:
        if (candidate / "task.schema.json").is_file():
            return candidate
    tried = ", ".join(str(c) for c in candidates)
    raise ContractError(f"schemas directory not found; tried: {tried}")


@functools.lru_cache(maxsize=None)
def load_schema(artifact: str) -> Dict[str, Any]:
    filename = SCHEMA_FILES.get(artifact)
    if filename is None:
        raise ContractError(f"unknown artifact: {artifact}")
    path = schemas_dir() / filename
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError as exc:
        raise ContractError(f"schema not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise ContractError(f"invalid schema JSON: {path}: {exc}") from exc


def validate_artifact(artifact: str, data: Any, source: str = "<memory>") -> None:
    """按 schema 校验一个对象；失败时抛 ``ContractError``（含 JSON Pointer）。"""
    validator = jsonschema.Draft7Validator(load_schema(artifact))
    errors = sorted(validator.iter_errors(data), key=lambda e: list(e.absolute_path))
    if not errors:
        return
    first = errors[0]
    pointer = "/" + "/".join(str(p) for p in first.absolute_path) if first.absolute_path else "/"
    suffix = f"; {len(errors)} error(s) total" if len(errors) > 1 else ""
    field_path = ".".join(str(part) for part in first.absolute_path) or None
    raise ContractError(f"{source}: {first.message} (at {pointer}){suffix}", field_path=field_path)


def read_yaml(path: Path) -> Dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f)
    except FileNotFoundError as exc:
        raise ContractError(f"file not found: {path}") from exc
    except yaml.YAMLError as exc:
        raise ContractError(f"invalid YAML: {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ContractError(f"top-level mapping expected: {path}")
    return data


def read_json(path: Path) -> Dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError as exc:
        raise ContractError(f"file not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise ContractError(f"invalid JSON: {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ContractError(f"top-level object expected: {path}")
    return data


def _replace_with_retry(tmp: Path, path: Path) -> None:
    """Windows 上并发读取可能短暂阻止替换，重试有限次数后仍按原子语义完成。"""
    for attempt in range(20):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == 19:
                raise
            time.sleep(0.01)


def write_json_atomic(path: Path, data: Dict[str, Any]) -> None:
    """先写临时文件再 replace，避免留下半截 JSON。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    _replace_with_retry(tmp, path)


def write_jsonl_atomic(path: Path, rows: Iterable[Dict[str, Any]]) -> int:
    """原子写入 JSONL，返回行数。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    count = 0
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
            count += 1
    _replace_with_retry(tmp, path)
    return count


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_task(path: Path) -> Dict[str, Any]:
    """读取 task.yaml，并按 ``task.schema.json`` 校验。"""
    task = read_yaml(path)
    validate_artifact("task", task, source=str(path))
    for field in ("max_llm_calls", "max_tool_calls"):
        task["budget"].pop(field, None)
    return task


def validate_task(task: Dict[str, Any], source: str = "task") -> None:
    """校验已解析的 task 字典（保留给调用方直接用 dict 的场景）。"""
    validate_artifact("task", task, source=source)


def validate_json(path: Path, artifact: str) -> Dict[str, Any]:
    """读取并校验单个 JSON 对象。"""
    data = read_json(path)
    validate_artifact(artifact, data, source=str(path))
    return data


def validate_jsonl(path: Path, artifact: str) -> int:
    """逐行校验 JSONL，返回有效行数；错误信息带行号。"""
    count = 0
    with open(path, encoding="utf-8") as f:
        for lineno, line in enumerate(f, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                data = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ContractError(f"{path}:{lineno}: invalid JSON: {exc}") from exc
            validate_artifact(artifact, data, source=f"{path}:{lineno}")
            count += 1
    return count


def validate_file(path: Path, artifact: str) -> int:
    """按扩展名选择 JSON / JSONL 校验，返回行数或 1。"""
    if path.suffix == ".jsonl":
        return validate_jsonl(path, artifact)
    validate_json(path, artifact)
    return 1
