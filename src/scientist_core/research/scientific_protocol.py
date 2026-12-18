"""科学协议的引用完整性、版本绑定及当前 ML 执行器的无损映射检查。"""
from pathlib import Path

from ..contracts.loader import ContractError, read_json, validate_artifact, write_json_atomic
from .backends import GENERATED
from .catalog import CATALOG
from .claims import digest
from .layout import hypothesis_directory


class DesignPending(RuntimeError):
    """PLAN 保留科学审查或执行能力尚未满足的候选。"""

    def __init__(self, code: str, reason: str, path: str):
        self.code = code
        self.path = path
        super().__init__(reason)


def validate_design(draft: dict, research_id: str, hypothesis_id: str) -> None:
    """保存草案和读取冻结版本时核对身份、局部 ID 与主张引用。"""
    validate_artifact("scientific_protocol", draft)
    if (draft["research_id"], draft["hypothesis_id"]) != (research_id, hypothesis_id):
        raise ContractError("科学协议与研究或候选身份不一致")
    for field in ("claims", "measurements", "groups", "sources"):
        ids = [item["id"] for item in draft[field]]
        if len(ids) != len(set(ids)):
            raise ContractError(f"科学协议 {field} 包含重复 ID")
    claims = {item["id"] for item in draft["claims"]}
    refs = {ref for item in draft["measurements"] for ref in item["claim_refs"]}
    if refs != claims:
        raise ContractError("测量须覆盖已声明的主张，且只能引用本协议的主张")


def ml_capabilities(entries=None) -> dict:
    """向审稿人描述已登记执行器的限制，作为能力判别的上下文。"""
    from .resources import GENERATED_CAPABILITY

    return {"registered": list(CATALOG if entries is None else entries), "generated": GENERATED_CAPABILITY,
            "comparison": "同一训练和评估划分、配对种子。登记执行器双组，generated 可增加一个 control。",
            "sampling": "Pilot 一个种子，Confirmation 默认三至五个，共用独立确认集。",
            "analysis": "当前确认引擎支持配对检验。各指标必须能由独立评分器或已审核的指标实现计算。",
            "sources": "一个主数据集，可以有辅助资源。多个独立研究队列尚无通用适配器。"}


def assess_mapping(draft: dict, assessment: dict, executors: set[str]) -> dict:
    """检查审稿人的能力判断和逐项映射，遇到无法表达的实验保留原稿。"""
    if not isinstance(assessment, dict) or not isinstance(assessment.get("reason"), str) or not assessment["reason"].strip():
        raise ContractError("执行能力评估缺少判断理由")
    if assessment.get("status") == "UNSUPPORTED":
        return assessment
    if assessment.get("status") != "SUPPORTED":
        raise ContractError("执行能力评估缺少 SUPPORTED 或 UNSUPPORTED 状态")
    executor = assessment.get("executor_id")
    problems = []
    if not isinstance(executor, str) or executor not in executors:
        problems.append("所选执行器未登记")
    for field in ("groups", "measurements", "sources", "claims"):
        mapping = assessment.get(field)
        if (not isinstance(mapping, dict) or set(mapping) != {row["id"] for row in draft[field]}
                or any(not isinstance(value, str) or not value.strip() for value in mapping.values())
                or len(set(mapping.values())) != len(mapping)):
            problems.append(f"{field} 无法逐项映射")
    if not problems:
        arms = set(assessment["groups"].values())
        allowed = [{"baseline", "candidate"}]
        if executor == GENERATED:
            allowed.append({"baseline", "candidate", "control"})
        if arms not in allowed:
            problems.append("实验组与登记执行器的比较结构不兼容")
        if len(assessment["sources"]) != 1:
            problems.append("当前适配器需要一个可独立核验的主数据源")
    if problems:
        return {**assessment, "status": "UNSUPPORTED", "reason": "。".join(problems)}
    return assessment


def science_reference(record: dict) -> dict:
    """生成执行清单中不可变的科学审核记录引用。"""
    return {"path": record["path"], "version": record["version"],
            "record_sha256": digest(record), "draft_sha256": record["draft_sha256"]}


def verify_scientific_record(record: dict, research_id: str, hypothesis_id: str) -> None:
    """同时校验开放草案、审核记录与观测注册表，适用于已通过和待修订版本。"""
    from .claims import validate_registry

    validate_design(record["draft"], research_id, hypothesis_id)
    if (record.get("record_sha256") != digest({k: v for k, v in record.items() if k != "record_sha256"})
            or record["draft_sha256"] != digest(record["draft"])
            or record["version"] != record["draft"]["version"]):
        raise ContractError("科学审查记录或草案摘要不匹配")
    validate_registry(record["claim_registry"])


def submit_scientific_feedback(root: Path, answer: dict) -> None:
    """在 PLAN 恢复前把人工修订意见绑定到确切的科学协议版本。"""
    from .human_review import review_form_session

    if not isinstance(answer, dict) or not isinstance(answer.get("feedback"), str) or not answer["feedback"].strip():
        raise ContractError("科学协议答复需要非空 feedback")
    directory = hypothesis_directory(root, answer.get("hypothesis_id") or "") / "protocols"
    with review_form_session(root, lock_path=directory / "scientific.lock"):
        paths = sorted(directory.glob("scientific-v*.json"))
        if not paths or (root / "plan" / "research_plan.v1.json").exists():
            raise ContractError("只能答复尚未冻结执行计划的科学草案")
        record = read_json(paths[-1])
        if (answer.get("record_sha256") != record.get("record_sha256") or
                digest({k: v for k, v in record.items() if k != "record_sha256"}) != answer["record_sha256"]):
            raise ContractError("人工意见指向的科学审核版本已改变")
        path = directory / f"scientific-feedback-v{record['version']:03d}.json"
        if path.exists() and read_json(path) != answer:
            raise ContractError("此版科学协议已收到另一份人工答复")
        write_json_atomic(path, answer)


def load_review(root: Path, hypothesis_id: str, reference: dict, research_id: str) -> dict:
    """执行前重读独立科学审核记录，禁止更换版本、候选或记录路径。"""
    version = reference.get("version")
    if type(version) is not int or version < 1:
        raise ContractError("科学协议版本无效")
    path = hypothesis_directory(root, hypothesis_id) / "protocols" / f"scientific-v{version:03d}.json"
    if reference.get("path") != path.relative_to(root).as_posix():
        raise ContractError("科学协议引用路径不匹配")
    record = read_json(path)
    if (science_reference(record) != reference or record["draft"]["version"] != version
            or digest(record["draft"]) != reference["draft_sha256"]
            or record["verdict"] != "APPROVED" or record["execution_status"] != "SUPPORTED"):
        raise ContractError("科学协议未获批准、无法执行或审核摘要已改变")
    verify_scientific_record(record, research_id, hypothesis_id)
    return record


def manifest_mismatch(spec: dict, hypothesis: dict, assessment: dict, design: dict) -> list[str]:
    """比对已批准的组别、测量、主张、数据和实际 ML 清单，语义由 Reviewer 复核。"""
    arms = {"baseline", "candidate"}
    if spec.get("control_ref"):
        arms.add("control")
    actual = {"groups": arms, "measurements": {spec["primary_metric"], *spec["secondary_metrics"]},
              "sources": {spec["dataset_ref"]},
              "claims": {row["claim_id"] for row in hypothesis.get("scientific_claims", [])}}
    problems = [field for field, values in actual.items() if values != set(assessment[field].values())]
    if assessment["executor_id"] != spec["executor_id"]:
        problems.append("executor_id")
    claims = {row["claim_id"]: row for row in hypothesis.get("scientific_claims", [])}
    for source, local_id in assessment["claims"].items():
        metrics = {assessment["measurements"][row["id"]] for row in design["measurements"]
                   if source in row["claim_refs"]}
        if local_id in claims and claims[local_id].get("metric") not in metrics:
            problems.append(f"claims.{local_id}.metric")
    return problems
