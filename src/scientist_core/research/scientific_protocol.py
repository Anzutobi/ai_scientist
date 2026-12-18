"""科学协议的引用完整性、版本绑定及当前 ML 执行器的无损映射检查。"""
from collections import Counter
from pathlib import Path
import re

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


ASSET_ROLES = ("auxiliary_dataset", "external_asset")
RULE_FIELDS = {"minimum_effect", "minimum_value", "statistical_requirement"}


def _text(value) -> bool:
    """判断模型给出的引用或说明是否含正文。"""
    return isinstance(value, str) and bool(value.strip())


def _source_problems(draft: dict, sources: dict, executor: str) -> list[str]:
    """按来源用途区分主队列、随清单交付的文件和仅供科学设计引用的资料。"""
    problems = []
    primary_count = 0
    assets = set()
    for row in draft["sources"]:
        key = row["id"]
        item = sources[key]
        if not isinstance(item, dict) or not _text(item.get("ref")) or not _text(item.get("role")):
            problems.append(f"sources.{key} 缺少角色或引用")
            continue
        role = item["role"]
        if role == "primary_dataset":
            primary_count += 1
        elif role in ASSET_ROLES:
            if executor != GENERATED or item["ref"] in assets:
                problems.append(f"sources.{key} 需要可单独挂载的辅助文件")
            assets.add(item["ref"])
        elif role != "reference_material":
            problems.append(f"sources.{key} 的角色无法映射")
        if row.get("role") in (*ASSET_ROLES, "primary_dataset", "reference_material") and row["role"] != role:
            problems.append(f"sources.{key} 改变了已声明的来源用途")
    if primary_count != 1:
        problems.append("当前适配器需要一个可独立核验的主数据源")
    return problems


def _group_problems(groups: dict, sources: dict, executor: str) -> list[str]:
    """核对原始组别到执行角色、处理方法、参数和来源的绑定。"""
    problems = []
    roles = []
    used_sources = set()
    primary = {key for key, item in sources.items() if isinstance(item, dict) and item.get("role") == "primary_dataset"}
    for key, group in groups.items():
        if not isinstance(group, dict) or not _text(group.get("role")) or not _text(group.get("method_ref")):
            problems.append(f"groups.{key} 缺少执行角色或实际方法")
            continue
        roles.append(group["role"])
        refs = group.get("source_refs")
        if (not isinstance(refs, list) or not all(_text(ref) for ref in refs)
                or not primary <= set(refs) <= sources.keys()):
            problems.append(f"groups.{key}.source_refs 须覆盖主数据源并引用草案已登记来源")
        else:
            used_sources.update(refs)
        config = group.get("configuration")
        if not isinstance(config, dict) or (executor == GENERATED and not all(isinstance(v, dict) for v in config.values())):
            problems.append(f"groups.{key}.configuration 无法映射到方法参数")
    allowed = [{"baseline", "candidate"}]
    if executor == GENERATED:
        allowed.append({"baseline", "candidate", "control"})
    if len(roles) != len(set(roles)) or set(roles) not in allowed:
        problems.append("实验组与登记执行器的比较结构不兼容")
    for key, item in sources.items():
        if isinstance(item, dict) and item.get("role") in ASSET_ROLES and key not in used_sources:
            problems.append(f"sources.{key} 的辅助文件没有对应的实验组")
    return problems


def _shared_measurement_rules(draft: dict, assessment: dict) -> tuple[dict, list[str]]:
    """复用评分结果时保留审稿理由，并为涉及的每条主张绑定独立判据。"""
    measurements = assessment["measurements"]
    shared = {metric for metric, count in Counter(measurements.values()).items() if count > 1}
    reasons = assessment.get("shared_measurement_reasons", {})
    rules = assessment.get("claim_rules", {})
    if not isinstance(reasons, dict) or not isinstance(rules, dict):
        return {}, ["共享测量理由和主张判据应按 ID 登记"]
    problems = [f"共享指标 {metric} 缺少科学理由" for metric in sorted(shared) if not _text(reasons.get(metric))]
    affected = {key for row in draft["measurements"] if measurements[row["id"]] in shared for key in row["claim_refs"]}
    claims = {row["id"]: row for row in draft["claims"]}
    resolved = {}
    for key in sorted(affected | rules.keys()):
        proposed = rules.get(key, {})
        if key not in claims or not isinstance(proposed, dict):
            problems.append(f"claim_rules.{key} 无法与科学主张对应")
            continue
        original = claims[key]
        frozen = original.get("decision_rule")
        if isinstance(frozen, dict):
            original = {**original, **frozen}
        inherited = {k: original[k] for k in RULE_FIELDS | {"direction", "required_stage"} if k in original}
        if any(proposed[k] != inherited[k] for k in proposed.keys() & inherited.keys()):
            problems.append(f"claim_rules.{key} 改变了科学协议已声明的判据")
        rule = {**inherited, **proposed}
        if not RULE_FIELDS.intersection(rule) or rule.get("direction") not in ("maximize", "minimize"):
            problems.append(f"claim_rules.{key} 缺少可执行的独立判据")
        resolved[key] = rule
    return resolved, problems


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
        if not isinstance(mapping, dict) or set(mapping) != {row["id"] for row in draft[field]}:
            problems.append(f"{field} 无法逐项映射")
        elif field in ("claims", "measurements") and not all(_text(v) for v in mapping.values()):
            problems.append(f"{field} 缺少执行 ID")
        elif field == "claims" and (len(set(mapping.values())) != len(mapping)
                                    or any(not re.fullmatch(r"C[1-9][0-9]*", v) for v in mapping.values())):
            problems.append("每条科学主张须保留独立的局部 Claim ID（C1 等）")
    if not problems:
        sources = assessment["sources"]
        groups = {}
        for row in draft["groups"]:
            key = row["id"]
            group = assessment["groups"][key]
            if isinstance(group, dict):
                group = group.copy()
                if "configuration" not in row:
                    group.setdefault("configuration", {})
                if len(sources) == 1:
                    group.setdefault("source_refs", list(sources))
            groups[key] = group
        assessment = {**assessment, "groups": groups}
        problems.extend(_source_problems(draft, sources, executor))
        problems.extend(_group_problems(groups, sources, executor))
        rules, findings = _shared_measurement_rules(draft, assessment)
        if rules:
            assessment["claim_rules"] = rules
        problems.extend(findings)
    if problems:
        return {**assessment, "status": "UNSUPPORTED", "reason": "。".join(problems)}
    return {**assessment, "mapping_version": 2}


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


def _material_mismatch(spec: dict, assessment: dict) -> list[str]:
    """冻结时把主数据、文件名及已登记的来源版本与真实资源清单逐项比对。"""
    problems = []
    plan = spec.get("generated_plan", {})
    assets = plan.get("assets", [])
    names = Counter(asset["name"] for asset in assets)
    files = {asset["name"]: asset for asset in assets}
    for key, item in assessment["sources"].items():
        role, ref = item["role"], item["ref"]
        if role == "reference_material":
            continue
        if role == "primary_dataset":
            actual = plan.get("dataset", {}) if spec["executor_id"] == GENERATED else {"ref": spec["dataset_ref"]}
            matched = ref == spec["dataset_ref"] == actual.get("ref")
        else:
            actual = files.get(ref, {})
            matched = names[ref] == 1
        if not matched or any(item[k] != actual.get(k) for k in ("source", "revision", "sha256") if k in item):
            problems.append(f"sources.{key}")
    return problems


def _treatment_mismatch(spec: dict, assessment: dict) -> list[str]:
    """比对每组方法、科学方案锁定的参数及该组步骤实际引用的辅助文件。"""
    from .worker_agent import check_registered_parameters

    problems = []
    fields = {"baseline": "baseline_ref", "candidate": "method_ref", "control": "control_ref"}
    sources = assessment["sources"]
    assets = {key: f"assets/{item['ref']}" for key, item in sources.items() if item["role"] in ASSET_ROLES}
    for key, group in assessment["groups"].items():
        role, method = group["role"], group["method_ref"]
        path = f"groups.{key}"
        if spec.get(fields[role]) != method:
            problems.append(path + ".method_ref")
            continue
        config = group["configuration"]
        if spec["executor_id"] == GENERATED:
            arm = spec.get("experimental_procedure", {}).get(role)
            steps = arm["steps"] if isinstance(arm, dict) else []
            by_output = {step["output"]: step.get("parameters", {}) for step in steps}
            for output, params in config.items():
                actual = by_output.get(output)
                if actual is None or any(k not in actual or actual[k] != v for k, v in params.items()):
                    problems.append(path + ".configuration")
                    break
            inputs = {name for step in steps for name in step["input"]}
            required = {assets[ref] for ref in group["source_refs"] if ref in assets}
            if inputs.intersection(assets.values()) != required:
                problems.append(path + ".source_refs")
        elif config:
            try:
                check_registered_parameters(spec, role, config)
            except ValueError:
                problems.append(path + ".configuration")
    return problems


def manifest_mismatch(spec: dict, hypothesis: dict, assessment: dict, design: dict) -> list[str]:
    """比对已批准的组别、测量、主张、数据和实际 ML 清单，语义由 Reviewer 复核。"""
    arms = {"baseline", "candidate"}
    if spec.get("control_ref"):
        arms.add("control")
    actual = {"measurements": {spec["primary_metric"], *spec["secondary_metrics"]},
              "claims": {row["claim_id"] for row in hypothesis.get("scientific_claims", [])}}
    # 旧版审核记录按当时的承诺核验，已有版本和摘要继续有效。
    if "mapping_version" not in assessment:
        actual.update(groups=arms, sources={spec["dataset_ref"]})
    problems = [field for field, values in actual.items() if values != set(assessment[field].values())]
    if assessment["executor_id"] != spec["executor_id"]:
        return [*problems, "executor_id"]
    if assessment.get("mapping_version") == 2:
        if {group["role"] for group in assessment["groups"].values()} != arms:
            problems.append("groups")
        problems.extend(_material_mismatch(spec, assessment))
        problems.extend(_treatment_mismatch(spec, assessment))
    elif "mapping_version" in assessment:
        problems.append("mapping_version")
    claims = {row["claim_id"]: row for row in hypothesis.get("scientific_claims", [])}
    for source, local_id in assessment["claims"].items():
        metrics = {assessment["measurements"][row["id"]] for row in design["measurements"]
                   if source in row["claim_refs"]}
        if local_id in claims and claims[local_id].get("metric") not in metrics:
            problems.append(f"claims.{local_id}.metric")
        if rule := assessment.get("claim_rules", {}).get(source):
            claim = claims.get(local_id, {})
            if (RULE_FIELDS.intersection(rule) != RULE_FIELDS.intersection(claim)
                    or any(claim.get(k) != v for k, v in rule.items())):
                problems.append(f"claims.{local_id}.decision_rule")
    return problems
