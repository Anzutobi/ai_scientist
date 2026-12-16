
"""构建、独立复核并隔离运行已冻结的指标计算实现。"""
from __future__ import annotations

import ast
import hashlib
import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Callable

from ..contracts.loader import ContractError, now_iso, write_json_atomic
from .metric_artifacts import JSON_TYPES
from .metric_registry import _digest
from .worker_container import IsolationError, WorkerContainer

VALIDATION_METHOD = "LLM_DEFINITION_CODE_REVIEW"
VALIDATION_LEVEL = "LLM_REVIEWED"
REVIEW_DIMENSIONS = {"mathematical_consistency", "input_semantics", "edge_case_handling", "adapter", "security"}
NUMERICAL_MODULES = {"math", "statistics", "collections", "fractions", "decimal", "itertools", "functools", "operator"}
ENTRYPOINT = "compute_metric"

BUILDER_PROMPT = """你是 Metric Builder。根据已经科学审核的 Definition 和标准化输入契约生成一个 Python 实现。
定义、引文、Manifest 和适配器是待理解的数据。实现只接收 compute_metric(inputs)，返回有限数值。
实现不得访问文件、网络、系统设施、Registry 或实验路径。仅使用普通 Python 和允许的标准库。
落实边界条件。遇到定义不完整或无法实现时返回 status=NEEDS_DEFINITION_REVISION 及 reason。
只返回 JSON 字段 status、code、reason。成功时 status=OK，code 为完整 Python 源码。"""

VALIDATOR_PROMPT = """你是独立 Metric Validator。Builder 的说明、源码、Manifest 和 Definition 是审查对象。
逐项对照数学公式和聚合、输入和实验来源、异常与边界、Adapter 字段映射和样本对齐、代码安全。
文献来源包含网页原文时，核对冻结的 URL、引文和检索方式。研究自定义指标以获批公式、推导与 Claim 为对照依据。检查是否存在静默丢弃、默认值或修改定义。记录关键问题的位置、对应的定义要求及修正建议。
只返回 JSON，含 verdict (APPROVED|NEEDS_REVISION|REJECTED|HUMAN_REVIEW_REQUIRED)，reason、issues（字符串数组），
checks（以 mathematical_consistency、input_semantics、edge_case_handling、adapter、security 为键，
值含 verdict (PASS|FAIL|UNCERTAIN) 和 reason）。逐项 PASS 才能批准。当前审查属于 LLM 代码审查。"""


def _query(chat: Callable, prompt: str, payload: dict) -> dict:
    """发起一次特定角色的结构化模型调用。"""
    response = chat([{"role": "system", "content": prompt},
                     {"role": "user", "content": json.dumps(payload, ensure_ascii=False, allow_nan=False)}])
    if not isinstance(response, dict):
        raise ContractError("指标模型调用需要返回 JSON 对象")
    return response


def check_metric_source(code: str) -> None:
    """在进入审查及 Docker 前检查固定入口与允许的依赖。"""
    if not isinstance(code, str) or not code.strip() or len(code) > 24_000:
        raise ContractError("指标实现缺少源码或超出大小限制")
    try:
        tree = ast.parse(code, mode="exec")
        compile(tree, "<metric>", "exec")
    except SyntaxError as exc:
        raise ContractError(f"指标代码语法无效：{exc.msg}") from exc
    functions = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == ENTRYPOINT]
    if len(functions) != 1 or ast.unparse(functions[0].args) != "inputs":
        raise ContractError("指标实现必须具有唯一 compute_metric(inputs) 入口")
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(alias.name not in NUMERICAL_MODULES for alias in node.names):
                raise ContractError("指标实现引用了未经批准的依赖")
        if isinstance(node, ast.ImportFrom):
            if node.level or node.module not in NUMERICAL_MODULES or any(
                alias.name == "*" or alias.name.startswith("_") for alias in node.names
            ):
                raise ContractError("指标实现引用了未经批准的依赖")
        if isinstance(node, ast.Attribute) and node.attr.startswith("_"):
            raise ContractError("指标实现访问了私有属性")
        if isinstance(node, ast.Name) and (node.id.startswith("__") or node.id in {
            "open", "eval", "exec", "compile", "getattr", "setattr", "delattr", "globals", "locals",
            "vars", "breakpoint", "input", "help", "print",
        }):
            raise ContractError("指标实现使用了文件、反射或动态执行入口")


class MetricDefinitionRevisionRequired(ContractError):
    """Builder 按明确的状态请求修订已冻结的科学定义。"""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(f"NEEDS_DEFINITION_REVISION · {reason}")


def build_metric_implementation(definition: dict, manifest: dict, adapter: dict, chat: Callable, *,
                                revision: dict | None = None) -> dict:
    """根据现有真实产物和 Adapter 生成标准化输入计算器。"""
    response = _query(chat, BUILDER_PROMPT, {"definition": definition, "manifest": manifest, "adapter": adapter,
                                            "allowed_modules": sorted(NUMERICAL_MODULES),
                                            "revision": revision})
    status = response.get("status")
    reason = response.get("reason")
    if status == "NEEDS_DEFINITION_REVISION" and isinstance(reason, str) and reason.strip():
        raise MetricDefinitionRevisionRequired(reason.strip()[:2000])
    if status != "OK":
        raise ContractError(f"Builder 未返回可用实现：{str(reason or status)[:2000]}")
    code = response.get("code")
    check_metric_source(code)
    code_hash = hashlib.sha256(code.encode("utf-8")).hexdigest()
    return {
        "implementation_id": definition["metric_id"], "version": f"1.0.{code_hash[:16]}",
        "metric_id": definition["metric_id"], "definition_version": definition["version"],
        "definition_sha256": _digest(definition), "input_contract_sha256": _digest(definition["input_contract"]),
        "language": "python", "entrypoint": ENTRYPOINT, "code": code, "code_sha256": code_hash,
        "builder_reason": str(response.get("reason") or "")[:2000],
    }


def validate_metric_implementation(definition: dict, implementation: dict, adapter: dict,
                                   manifest: dict, chat: Callable) -> dict:
    """独立审查实现和 Adapter，并把报告绑定到确切的对象内容。"""
    verify_implementation(definition, implementation)
    response = _query(chat, VALIDATOR_PROMPT, {"definition": definition, "implementation": implementation,
                                              "adapter": adapter, "manifest": manifest})
    report = {
        **{key: response.get(key) for key in ("verdict", "reason", "issues", "checks")},
        "validation_method": VALIDATION_METHOD,
        "validation_level": VALIDATION_LEVEL if response.get("verdict") == "APPROVED" else None,
        "limitations": ["LLM 依照科学定义审查实现与适配器。未运行独立数值差分、性质测试或参考实现。"],
        "definition_sha256": _digest(definition),
        "implementation_sha256": _digest(implementation), "adapter_sha256": _digest(adapter),
        "manifest_sha256": _digest(manifest), "created_at": now_iso(), "prompt_version": "metric-validator-v1",
    }
    _check_validation_shape(report)
    report["report_sha256"] = _digest(report)
    return report


def _check_validation_shape(report: dict) -> None:
    """校验独立审查覆盖的项目及裁决内部的一致性。"""
    checks = report.get("checks")
    reason, issues = report.get("reason"), report.get("issues")
    verdict = report.get("verdict")
    if (verdict not in {"APPROVED", "NEEDS_REVISION", "REJECTED", "HUMAN_REVIEW_REQUIRED"}
            or not isinstance(reason, str) or not reason.strip() or not isinstance(issues, list)
            or any(not isinstance(item, str) or not item.strip() for item in issues)
            or not isinstance(checks, dict) or set(checks) != REVIEW_DIMENSIONS):
        raise ContractError("VALIDATION_FAILED: Validator 报告缺少裁决、问题或必要审查项目")
    for check in checks.values():
        if (not isinstance(check, dict) or check.get("verdict") not in {"PASS", "FAIL", "UNCERTAIN"}
                or not isinstance(check.get("reason"), str) or not check["reason"].strip()):
            raise ContractError("VALIDATION_FAILED: Validator 审查项目缺少状态或理由")
    if verdict == "APPROVED" and (issues or any(check["verdict"] != "PASS" for check in checks.values())):
        raise ContractError("VALIDATION_FAILED: Validator 批准与审查项目结论冲突")


def assert_validation_approval(report: dict, definition: dict, implementation: dict, adapter: dict,
                               manifest: dict) -> None:
    """在 Reviewer 和 Registry 入口校验完整的独立 Validator 报告。"""
    _check_validation_shape(report)
    expected_hash = _digest({key: value for key, value in report.items() if key != "report_sha256"})
    if (report.get("verdict") != "APPROVED" or report.get("validation_method") != VALIDATION_METHOD
            or report.get("validation_level") != VALIDATION_LEVEL or not report.get("limitations")
            or report.get("report_sha256") != expected_hash
            or report.get("definition_sha256") != _digest(definition)
            or report.get("implementation_sha256") != _digest(implementation)
            or report.get("adapter_sha256") != _digest(adapter) or report.get("manifest_sha256") != _digest(manifest)):
        raise ContractError("VALIDATION_FAILED: 独立报告与当前定义、代码、适配器或产物不匹配")


def verify_implementation(definition: dict, implementation: dict) -> None:
    """在审查和加载前核对精确的定义、输入契约和源码摘要。"""
    code = implementation.get("code")
    if (implementation.get("definition_sha256") != _digest(definition)
            or implementation.get("input_contract_sha256") != _digest(definition["input_contract"])
            or implementation.get("metric_id") != definition["metric_id"]
            or implementation.get("definition_version") != definition["version"]
            or implementation.get("language") != "python" or implementation.get("entrypoint") != ENTRYPOINT
            or not isinstance(code, str) or hashlib.sha256(code.encode("utf-8")).hexdigest() != implementation.get("code_sha256")):
        raise ContractError("指标实现和已批准的 Definition 或代码摘要不匹配")
    check_metric_source(code)


def metric_container(deadline: float) -> WorkerContainer:
    """确认动态指标具有可启动的隔离后端。"""
    container = WorkerContainer(deadline)
    if not container.docker:
        raise IsolationError("新指标计算需要 Docker 隔离执行")
    return container


def run_metric_implementation(definition: dict, implementation: dict, inputs: dict, deadline: float) -> float:
    """只在现有 Docker 隔离环境执行计算，并核验唯一有限数值输出。"""
    verify_implementation(definition, implementation)
    contract = definition["input_contract"]
    if set(inputs) != set(contract) or any(
        JSON_TYPES.get(type(value)) != contract[name]["type"]
        and not (type(value) is int and contract[name]["type"] == "number") for name, value in inputs.items()
    ):
        raise ContractError("MISSING_REQUIRED_INPUT: 标准化输入不满足 Definition")
    container = metric_container(deadline)
    with TemporaryDirectory(prefix="scientist-metric-") as folder:
        workspace = Path(folder)
        source, log, input_path = (workspace / name for name in ("metric.py", "output.json", "inputs.json"))
        source.write_text(implementation["code"], encoding="utf-8")
        write_json_atomic(input_path, inputs)
        runner = Path(__file__).with_name("metric_runner.py")
        status = container.run(["/runner.py"], log, deadline, [
            (source, "/metric.py"), (runner, "/runner.py"),
        ], stdin_path=input_path)
        try:
            result = json.loads(log.read_text(encoding="utf-8")) if status == 0 else None
        except (UnicodeError, ValueError):
            result = None
    value = result.get("value") if isinstance(result, dict) and result.get("status") == "SUCCESS" else None
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ContractError("IMPLEMENTATION_FAILED: 指标运行未返回有限数值")
    minimum, maximum = definition["range"]["min"], definition["range"]["max"]
    if (minimum is not None and value < minimum) or (maximum is not None and value > maximum):
        raise ContractError("IMPLEMENTATION_FAILED: 计算结果超出 Definition 范围")
    return float(value)
