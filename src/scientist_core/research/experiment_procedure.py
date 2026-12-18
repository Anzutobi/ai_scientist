"""在实验审稿前核对结构化步骤的输入来源和训练、推理关系。"""
from __future__ import annotations

from copy import deepcopy
import re

from ..contracts.loader import load_schema

ARMS = ("baseline", "candidate")
INPUT_ROLES = {
    "training_fold": {"training"}, "training_labels": {"training"},
    "evaluation_fold": {"evaluation"}, "reference_labels": {"reference"},
    "evaluation_labels": {"reference"},
}
TRAINING_OPERATIONS = {"downsample_classes", "inject_label_noise", "sample_training", "fit_estimator"}
EVALUATOR_OPERATIONS = {"score", "aggregate"}
EVALUATION_SOURCE = re.compile(
    r"\b(?:evaluation[_ -]fold|evaluation[_ -]set|held[- ]out(?:\s+(?:fold|set|samples?))?|test[_ -]set|test[_ -]fold)\b",
    re.IGNORECASE,
)
TRAINING_USE = re.compile(r"\b(?:train(?:ing)?|fit(?:ting)?|pseudo[- ]label(?:ing)?|self[- ]train(?:ing)?|"
                          r"add(?:ed|ing)?\s+(?:samples?|rows?)|training\s+pool)\b", re.IGNORECASE)
EXPLICIT_EXCLUSION = re.compile(
    r"\b(?:never|do not|don't|must not|exclude|excluded|without using|not use)\b"
    r"[^.!?;]{0,100}\b(?:evaluation[_ -]fold|evaluation[_ -]set|held[- ]out|test[_ -]fold|test[_ -]set)\b|"
    r"\b(?:evaluation[_ -]fold|evaluation[_ -]set|held[- ]out|test[_ -]fold|test[_ -]set)\b"
    r"[^.!?;]{0,100}\b(?:never|do not|don't|must not|exclude|excluded|not used|not use)\b",
    re.IGNORECASE,
)


def experiment_arms(spec: dict) -> dict[str, str]:
    """按固定顺序列出共享数据的实验组及各组登记方法。"""
    methods = {"baseline": spec["baseline_ref"], "candidate": spec["method_ref"]}
    if spec.get("control_ref"):
        methods["control"] = spec["control_ref"]
    return methods


def indicator_control_problem(method: str, procedure: dict) -> str | None:
    """冻结对照时核对登记名称和方案标题里明确相反的缺失指示设置。"""
    def indicator_setting(title: str) -> bool | None:
        # 只核对方法标题，后文可能在解释它与其他组的区别。
        title = re.split(r"[:：。;；]", title.casefold(), maxsplit=1)[0]
        indicator = r"(?:binary\s+)?(?:missing(?:ness)?\s+indicators?|缺失指示(?:变量)?)"
        if re.search(r"(?:\bwithout\s+|不(?:带|含|使用|添加)|无)" + indicator, title):
            return False
        if re.search(r"(?:\bwith\s+|加上?|带(?:有)?|添加|含有?|\+)\s*" + indicator, title):
            return True
        return None

    required = indicator_setting(method)
    described = indicator_setting(procedure.get("description", ""))
    if required is not None and described is not None and required != described:
        return f"对照步骤与登记方法 {method} 的缺失指示设置相反，请按登记方法修订对照描述和训练、推理步骤"
    return None


def bind_imputation_inputs(procedure: dict) -> dict:
    """把明确声明了训练折拟合的插补步骤绑定到唯一的训练产物。"""
    procedure = deepcopy(procedure)
    for arm in (*ARMS, "control"):
        plan = procedure.get(arm)
        if not isinstance(plan, dict):
            continue
        fitted = []
        for step in plan["steps"]:
            parameters = step.get("parameters", {})
            if step["operation"] != "impute":
                continue
            fit_on = {parameters[key] for key in ("fit_on", "imputer_fitted_on")
                      if isinstance(parameters.get(key), str)}
            if (step["input"] == ["training_fold"] and step.get("phase") in (None, "training")
                    and fit_on in (set(), {"training_fold"})):
                fitted.append(step)
            elif (step["input"] == ["evaluation_fold"] and step.get("phase") in (None, "inference")
                  and fit_on == {"training_fold"}):
                ignored = {"fit_on", "imputer_fitted_on", "apply_to", "use_fitted"}
                settings = {key: value for key, value in parameters.items() if key not in ignored}
                matching = [
                    fit for fit in fitted if fit["method"] == step["method"] and settings == {
                        key: value for key, value in fit.get("parameters", {}).items() if key not in ignored
                    }
                ]
                if len(matching) == 1:
                    fit = matching[0]
                    fitted_output = f"{fit['output']}_fitted_imputer"
                    outputs = fit.setdefault("additional_outputs", [])
                    if fitted_output not in outputs:
                        outputs.append(fitted_output)
                    step["input"].append(fitted_output)
                    parameters["use_fitted"] = True
                    parameters["fit_on"] = "training_fold"
    return procedure


def procedure_findings(procedure: dict, *, registered_inputs: dict[str, set[str]] | None = None) -> list[dict]:
    """编译步骤时逐条区分数据泄漏、执行错误和需由审稿人判断的科学问题。"""
    findings = []
    operations = load_schema("experiment")["definitions"]["procedure_step"]["properties"]["operation"]["enum"]

    def report(field, reason, category="execution_finding"):
        findings.append({"field": field, "reason": reason, "category": category})

    registered_inputs = registered_inputs or {}
    for arm in (*ARMS, *(("control",) if "control" in procedure else ())):
        path = f"experimental_procedure.{arm}"
        plan = procedure.get(arm)
        if not isinstance(plan, dict):
            if any(isinstance(procedure.get(name), dict) for name in ARMS):
                report(path, "请提供结构化的步骤及其输入输出")
            continue
        artifacts = dict(INPUT_ROLES)
        artifacts.update({name: set(roles) for name, roles in registered_inputs.items()})
        dependencies = {name: set() for name in artifacts}
        models = set()
        used_models = set()
        diagnostic_models = set()
        custom_training_outputs = set()
        for index, step in enumerate(plan["steps"]):
            field = f"{path}.steps.{index}"
            op, inputs, output = step["operation"], step["input"], step["output"]
            if op not in operations:
                report(field + ".operation", f"执行器未登记操作 {op}，请映射到受支持的步骤或报告能力不足")
            outputs = [output, *step.get("additional_outputs", [])]
            weights = step.get("parameters", {}).get("ensemble_weights")
            if isinstance(weights, list) and len(weights) > 1 and all(weight == weights[0] for weight in weights):
                if arm == "candidate" and step["method"] == "weighted_ensemble":
                    report(field, "所有成员使用相同权重，归一化后无法改变相对贡献", "scientific_finding")
            if op in {"inject_label_noise", "inject_missingness", "downsample_classes"}:
                report(field, "配对数据干预必须由控制器在两臂之前统一执行")
            unknown = [name for name in inputs if name not in artifacts]
            known = [name for name in inputs if name in artifacts]
            roles = set().union(*(artifacts[name] for name in known))
            phase = step.get("phase")
            definition = step.get("definition", "")
            if (phase == "training" and isinstance(definition, str)
                    and EVALUATION_SOURCE.search(definition) and TRAINING_USE.search(definition)
                    and not EXPLICIT_EXCLUSION.search(definition)):
                report(field + ".definition",
                       "训练机制的文字定义涉及评估折或测试集；训练、伪标签与阈值选择只能使用当前训练折数据", "integrity")
            if "reference" in roles and op not in EVALUATOR_OPERATIONS:
                report(field, "留出集标签只供独立评分，不能供模型或预处理使用", "integrity")
            if (op in TRAINING_OPERATIONS or phase == "training") and roles & {"evaluation", "reference"}:
                report(field, "训练步骤只能访问训练折及由训练折得到的产物", "integrity")
            if op in {"impute", "select_features"} and "evaluation" in roles:
                fitted_on_training = any(
                    "training" in artifacts[name] and "evaluation" not in artifacts[name] for name in known
                )
                if not fitted_on_training and not unknown:
                    report(field, "留出折只能应用训练折已拟合的插补器或选择器", "integrity")
            if unknown:
                report(field, f"输入 {', '.join(unknown)} 未由控制器或此前步骤提供")
            repeated = bool(set(outputs) & artifacts.keys() or len(outputs) != len(set(outputs)))
            if repeated:
                report(field, "输出名称重复或覆盖已有产物，请为每个产物使用新名称")
            if unknown or repeated:
                continue
            upstream = set(inputs).union(*(dependencies[name] for name in inputs))
            if op == "fit_estimator":
                models.add(output)
            if op == "predict" or (op == "custom" and phase == "inference"
                                   and step.get("parameters", {}).get("produces_predictions") is True):
                prediction_models = upstream & models
                if not prediction_models:
                    undeclared = sorted(upstream & custom_training_outputs)
                    detail = ("若这些自定义训练产物确为模型，在生产步骤设置 parameters.produces_model=true："
                              + "、".join(undeclared)) if undeclared else "引用 fit_estimator 或自定义模型训练步骤的输出"
                    report(field + ".input", f"预测必须使用此前步骤拟合的模型。{detail}")
                if "evaluation" in roles:
                    used_models.update(prediction_models)
            if op in EVALUATOR_OPERATIONS and roles == {"training"}:
                diagnostic_models.update(upstream & models)
            if op == "custom" and phase == "training":
                if step.get("parameters", {}).get("produces_model") is True:
                    models.add(output)
                else:
                    custom_training_outputs.add(output)
            for name in outputs:
                artifacts[name] = roles
                dependencies[name] = upstream
        unused = sorted(models - used_models - diagnostic_models)
        if not used_models or unused:
            detail = ("未使用的模型产物：" + "、".join(unused)) if used_models else (
                "留出折输出预测应使用 predict，或在 custom 推理步骤设置 parameters.produces_predictions=true"
            )
            report(path, f"训练的模型须用于留出折推理或训练折诊断。{detail}")
    return findings


def procedure_problems(procedure: dict, *, registered_inputs: dict[str, set[str]] | None = None,
                       integrity_fields: set[str] | None = None) -> list[tuple[str, str]]:
    """为只读取字段和原因的调用者保留原接口。"""
    findings = procedure_findings(procedure, registered_inputs=registered_inputs)
    if integrity_fields is not None:
        integrity_fields.update(item["field"] for item in findings if item["category"] == "integrity")
    return [(item["field"], item["reason"]) for item in findings]
