import unittest
from copy import deepcopy

from scientist_core.research.experiment_procedure import procedure_problems
from scientist_core.research.data_intervention import apply_interventions, experiment_pairs


def _step(operation, input_names, output, method):
    return {"operation": operation, "method": method, "input": input_names, "output": output}


class ProcedureTests(unittest.TestCase):
    """用协议步骤复现泄漏与训练推理不一致。"""

    def setUp(self):
        arm = {"description": "Paired classifier", "steps": [
            _step("fit_estimator", ["training_fold", "training_labels"], "model", "logistic"),
            _step("predict", ["model", "evaluation_fold"], "predictions", "classification"),
        ]}
        self.procedure = {"baseline": arm, "candidate": deepcopy(arm)}

    def test_evaluation_labels_cannot_drive_imputation(self):
        steps = self.procedure["candidate"]["steps"]
        steps.insert(0, _step("impute", ["evaluation_fold", "reference_labels"], "imputed", "class_mean"))
        self.assertTrue(any(field.endswith(".candidate.steps.0") and "标签" in reason
                            for field, reason in procedure_problems(self.procedure)))

    def test_label_noise_requires_shared_controlled_inputs(self):
        """单臂自选噪声掩码在生成代码前拦截。"""
        steps = self.procedure["candidate"]["steps"]
        steps.insert(0, _step("inject_label_noise", ["training_labels"], "noisy_targets", "symmetric"))
        self.assertTrue(any("统一执行" in reason for _, reason in procedure_problems(self.procedure)))

    def test_uniform_weights_do_not_change_ensemble(self):
        """重加权候选必须改变集成成员的相对权重。"""
        predict = self.procedure["candidate"]["steps"][-1]
        predict.update(method="weighted_ensemble", parameters={"ensemble_weights": [2, 2, 2]})
        self.assertTrue(any("相对贡献" in reason for _, reason in procedure_problems(self.procedure)))
        predict["parameters"]["ensemble_weights"] = [1, 2, 3]
        self.assertEqual(procedure_problems(self.procedure), [])

    def test_common_conditions_use_independent_paired_inputs(self):
        """不同机制各自从相同完整输入开始，重复使用种子可复算掩码。"""
        train = [{"features": {"x": i, "y": i * 2}, "target": i % 2} for i in range(60)]
        holdout = [{"x": i, "y": i * 2} for i in range(100, 130)]
        interventions = [
            {"type": "missingness", "mechanism": mechanism, "rate": .4, "scope": "both_folds",
             "columns": ["y"], **({"driver_column": "x"} if mechanism == "MAR" else {})}
            for mechanism in ("MCAR", "MAR", "MNAR")
        ]
        spec = {"seeds": [10, 11], "generated_plan": {
            "data_interventions": interventions, "data_intervention_mode": "separate",
        }}
        pairs = list(experiment_pairs(spec))
        self.assertEqual(len(pairs), 6)
        for _, seed, group in pairs:
            first = apply_interventions(group, train, holdout, seed, [0, 1])
            self.assertEqual(first, apply_interventions(group, train, holdout, seed, [0, 1]))
            masked_train, masked_holdout, records = first
            self.assertEqual([i for i, row in enumerate(masked_train) if row["features"]["y"] is None],
                             records[0]["training_mask"]["y"])
            self.assertEqual([i for i, row in enumerate(masked_holdout) if row["y"] is None],
                             records[0]["evaluation_mask"]["y"])
            self.assertTrue(all(row["x"] is not None for row in masked_holdout))
        self.assertTrue(all(row["y"] is not None for row in holdout))

    def test_fitted_group_model_cannot_be_discarded_at_prediction(self):
        steps = self.procedure["candidate"]["steps"]
        steps.insert(1, _step("fit_estimator", ["training_fold", "training_labels"], "group_models", "per_group"))
        self.assertTrue(any(field.endswith(".candidate") and "推理" in reason
                            for field, reason in procedure_problems(self.procedure)))
        steps[-1]["input"] = ["model", "group_models", "evaluation_fold"]
        self.assertEqual(procedure_problems(self.procedure), [])
