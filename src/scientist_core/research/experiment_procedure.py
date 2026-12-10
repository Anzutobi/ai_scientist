"""在实验审稿前核对结构化步骤的输入来源和训练、推理关系。"""
from __future__ import annotations

ARMS = ("baseline", "candidate")
INPUT_ROLES = {
    "training_fold": {"training"}, "training_labels": {"training"},
    "evaluation_fold": {"evaluation"}, "reference_labels": {"reference"},
    "evaluation_labels": {"reference"},
}
TRAINING_OPERATIONS = {"downsample_classes", "inject_label_noise", "sample_training", "fit_estimator"}
EVALUATOR_OPERATIONS = {"score", "aggregate"}


def procedure_problems(procedure: dict) -> list[tuple[str, str]]:
    """核对两臂的操作流，将具体问题交回实验协议审核。"""
    problems = []
    for arm in ARMS:
        path = f"experimental_procedure.{arm}"
        plan = procedure.get(arm)
        if not isinstance(plan, dict):
            if any(isinstance(procedure.get(name), dict) for name in ARMS):
                problems.append((path, "请提供结构化的步骤及其输入输出"))
            continue
        artifacts = dict(INPUT_ROLES)
        dependencies = {name: set() for name in artifacts}
        models = set()
        used_models = set()
        for index, step in enumerate(plan["steps"]):
            field = f"{path}.steps.{index}"
            op, inputs, output = step["operation"], step["input"], step["output"]
            outputs = [output, *step.get("additional_outputs", [])]
            weights = step.get("parameters", {}).get("ensemble_weights")
            if isinstance(weights, list) and len(weights) > 1 and all(weight == weights[0] for weight in weights):
                if arm == "candidate" and step["method"] == "weighted_ensemble":
                    problems.append((field, "所有成员使用相同权重，归一化后无法改变相对贡献"))
            if op in {"inject_label_noise", "inject_missingness", "downsample_classes"}:
                problems.append((field, "配对数据干预必须由控制器在两臂之前统一执行"))
            unknown = [name for name in inputs if name not in artifacts]
            if unknown:
                problems.append((field, f"输入 {', '.join(unknown)} 未由控制器或此前步骤提供"))
                continue
            if set(outputs) & artifacts.keys() or len(outputs) != len(set(outputs)):
                problems.append((field, "输出名称重复或覆盖已有产物，请为每个产物使用新名称"))
                continue
            roles = set().union(*(artifacts[name] for name in inputs))
            upstream = set(inputs).union(*(dependencies[name] for name in inputs))
            phase = step.get("phase")
            if "reference" in roles and op not in EVALUATOR_OPERATIONS:
                problems.append((field, "留出集标签只供独立评分，不能供模型或预处理使用"))
            if (op in TRAINING_OPERATIONS or phase == "training") and roles & {"evaluation", "reference"}:
                problems.append((field, "训练步骤只能访问训练折及由训练折得到的产物"))
            if op in {"impute", "select_features"} and "evaluation" in roles:
                fitted_on_training = any(
                    "training" in artifacts[name] and "evaluation" not in artifacts[name] for name in inputs
                )
                controller_fit = (
                    op == "impute"
                    and step.get("parameters", {}).get("fit_on") == "training_fold"
                    and step.get("parameters", {}).get("use_fitted") is True
                )
                if not fitted_on_training and not controller_fit:
                    problems.append((field, "留出折只能应用训练折已拟合的插补器或选择器"))
            if op == "fit_estimator":
                models.add(output)
            if op == "predict" or (op == "custom" and phase == "inference"
                                   and step.get("parameters", {}).get("produces_predictions") is True):
                prediction_models = upstream & models
                if not prediction_models:
                    problems.append((field, "预测必须使用此前步骤拟合的模型"))
                if "evaluation" in roles:
                    used_models.update(prediction_models)
            if op == "custom" and phase == "training" and step.get("parameters", {}).get("produces_model") is True:
                models.add(output)
            for name in outputs:
                artifacts[name] = roles
                dependencies[name] = upstream
        if not used_models or models - used_models:
            problems.append((path, "训练的模型须绑定到留出折推理，避免训练分组模型却用全局模型评分"))
    return problems
