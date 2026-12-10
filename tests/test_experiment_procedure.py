import unittest
from copy import deepcopy

from scientist_core.research.experiment_procedure import procedure_problems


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

    def test_fitted_group_model_cannot_be_discarded_at_prediction(self):
        steps = self.procedure["candidate"]["steps"]
        steps.insert(1, _step("fit_estimator", ["training_fold", "training_labels"], "group_models", "per_group"))
        self.assertTrue(any(field.endswith(".candidate") and "推理" in reason
                            for field, reason in procedure_problems(self.procedure)))
        steps[-1]["input"] = ["model", "group_models", "evaluation_fold"]
        self.assertEqual(procedure_problems(self.procedure), [])
