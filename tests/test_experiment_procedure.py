import unittest
from copy import deepcopy

from scientist_core.contracts.loader import ContractError, validate_artifact
from scientist_core.research.experiment_procedure import (bind_imputation_inputs, ensure_experiment_aliases,
                                                          experiment_arms, experiment_comparisons,
                                                          experiment_groups, indicator_control_problem,
                                                          primary_comparison, procedure_problems)
from tests.test_research_manager import experiment
from scientist_core.research.data_intervention import (
    apply_interventions, experiment_pairs, normalize_interventions, task_interventions,
)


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
        steps.insert(0, _step("impute", ["evaluation_fold", "evaluation_labels"], "imputed", "class_mean"))
        self.assertTrue(any(field.endswith(".candidate.steps.0") and "标签" in reason
                            for field, reason in procedure_problems(self.procedure)))
        steps.pop(0)
        steps.append(_step("score", ["predictions", "evaluation_labels"], "scores", "accuracy"))
        self.assertEqual(procedure_problems(self.procedure), [])

    def test_registered_indicator_control_cannot_describe_an_opposite_arm(self):
        method = "Mean imputation with missingness indicators"
        bad = {"description": "MICE imputation without missingness indicators: perform MICE imputation"}
        self.assertIn("设置相反", indicator_control_problem(method, bad))
        self.assertIn("设置相反", indicator_control_problem("均值填补加缺失指示变量", {"description": "均值填补不带缺失指示变量"}))
        self.assertIsNone(indicator_control_problem(method, {"description": method + ": compare against MICE without missingness indicators"}))
        self.assertIsNone(indicator_control_problem(method, {"description": "Fit the registered pipeline"}))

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

    def test_wisconsin_columns_resolve_before_mar_validation(self):
        """公开字段名绑定实际快照列，MAR 驱动不能同时被掩盖。"""
        plan = {"dataset": {"source": "builtin:sklearn.breast_cancer"}, "data_interventions": [
            {"type": "missingness", "mechanism": "MAR", "rate": .2, "scope": "both_folds",
             "columns": ["mean texture"], "driver_column": "mean radius"},
        ]}
        condition = normalize_interventions(plan)["data_interventions"][0]
        self.assertEqual(condition["columns"], ["feature_1"])
        self.assertEqual(condition["driver_column"], "feature_0")
        plan["data_interventions"][0]["columns"].append("feature_0")
        with self.assertRaisesRegex(ValueError, "必须保持可见"):
            normalize_interventions(plan)

    def test_explicit_three_mechanisms_share_prespecified_rates(self):
        """候选之间复用任务条件，不各自改变机制、比例或评价范围。"""
        config = task_interventions("设计 MCAR、MAR 和 MNAR 缺失注入，比较不同缺失比例")
        self.assertEqual(config["data_intervention_mode"], "separate")
        self.assertEqual(len(config["data_interventions"]), 6)
        self.assertEqual({row["rate"] for row in config["data_interventions"]}, {.15, .30})
        self.assertEqual(task_interventions("综述 MCAR、MAR 和 MNAR"), {})

    def test_default_missingness_targets_match_and_mask_diagnostics_are_recorded(self):
        """三个机制比较相同列，审计保留实际比例和条件频数。"""
        config = task_interventions("设计 MCAR、MAR、MNAR 缺失注入")
        features = [{"driver": i, "target": 2 * i} for i in range(200)]
        training = [{"features": row} for row in features]
        for condition in config["data_interventions"]:
            _, _, receipts = apply_interventions([condition], training, features, 14, [])
            receipt = receipts[0]
            self.assertEqual(set(receipt["training_mask"]), {"target"})
            stats = receipt["training_diagnostics"]["target"]
            self.assertEqual(stats["observed_rate"], len(receipt["training_mask"]["target"]) / 200)
            if condition["mechanism"] != "MCAR":
                self.assertEqual(stats["above_threshold"] + stats["at_or_below_threshold"], 200)
                self.assertEqual(stats["masked_above_threshold"] + stats["masked_at_or_below_threshold"], stats["masked"])

    def test_default_dependency_columns_skip_constant_and_sparse_digits_pixels(self):
        """训练折确定驱动及同一组目标列，留出折的分布不参与选择。"""
        rows = [{"corner": 0, "sparse": int(i == 1), "middle": i, "other": 2 * i} for i in range(40)]
        train = [{"features": row} for row in rows]
        holdout = [dict(row, corner=i) for i, row in enumerate(rows)]
        config = task_interventions("设计 MCAR、MAR、MNAR 缺失注入")
        targets = []
        for item in config["data_interventions"]:
            _, _, receipts = apply_interventions([item], train, holdout, 14, [])
            receipt = receipts[0]
            targets.append(list(receipt["training_mask"]))
            if item["mechanism"] == "MAR":
                self.assertEqual(receipt["driver_column"], "middle")
                self.assertEqual(receipt["training_diagnostics"]["other"]["above_threshold"], 20)
                with self.assertRaisesRegex(ValueError, "不能产生依赖"):
                    apply_interventions([{**item, "driver_column": "corner", "columns": ["other"]}],
                                        train, holdout, 14, [])
        self.assertTrue(all(cols == targets[0] for cols in targets))
        self.assertNotIn("corner", targets[0])

    def test_explicit_noise_and_downsampling_are_training_only(self):
        """任务指定的比例与类别写入公共干预，留出输入保持不变。"""
        training = [{"features": {"x": i}, "target": i % 2} for i in range(20)]
        evaluation = [{"x": 100}]
        noise = task_interventions("比较不同方法在 40% 对称标签噪声下的效果。")
        self.assertEqual(noise["data_interventions"], [
            {"type": "label_noise", "mechanism": "symmetric", "rate": .4, "scope": "training_fold"},
        ])
        noisy, held_out, _ = apply_interventions(noise["data_interventions"], training, evaluation, 42, [0, 1])
        self.assertEqual(sum(a["target"] != b["target"] for a, b in zip(training, noisy)), 8)
        self.assertEqual(held_out, evaluation)
        undersampling = task_interventions("对类别 1 下采样 40%，再比较少数类召回率。")
        reduced, held_out, _ = apply_interventions(undersampling["data_interventions"], training, evaluation, 42, [0, 1])
        self.assertEqual(sum(row["target"] == 1 for row in reduced), 6)
        self.assertEqual(held_out, evaluation)

    def test_fitted_group_model_cannot_be_discarded_at_prediction(self):
        steps = self.procedure["candidate"]["steps"]
        steps.insert(1, _step("fit_estimator", ["training_fold", "training_labels"], "group_models", "per_group"))
        self.assertTrue(any(field.endswith(".candidate") and "推理" in reason
                            for field, reason in procedure_problems(self.procedure)))
        steps[-1]["input"] = ["model", "group_models", "evaluation_fold"]
        self.assertEqual(procedure_problems(self.procedure), [])

    def test_custom_model_feedback_names_the_missing_output_declaration(self):
        """生成器遗漏自定义训练产物类型时，退修意见给出要补的字段。"""
        steps = self.procedure["candidate"]["steps"]
        steps[0].update(operation="custom", phase="training")
        self.assertIn("parameters.produces_model=true", procedure_problems(self.procedure)[0][1])
        steps[0]["parameters"] = {"produces_model": True}
        steps[1].update(operation="custom", phase="inference")
        self.assertIn("parameters.produces_predictions=true", procedure_problems(self.procedure)[0][1])
        steps[1]["parameters"] = {"produces_predictions": True}
        self.assertEqual(procedure_problems(self.procedure), [])

    def test_fitted_imputer_is_used_indirectly_by_prediction(self):
        """预测通过转换好的特征使用插补器，不必直接接收插补器。"""
        steps = self.procedure["candidate"]["steps"]
        steps.insert(0, _step("fit_estimator", ["training_fold"], "imputer", "missforest"))
        steps.insert(1, _step("impute", ["training_fold", "imputer"], "complete_train", "transform"))
        steps.insert(2, _step("impute", ["evaluation_fold", "imputer"], "complete_evaluation", "transform"))
        steps[-2]["input"] = ["complete_train", "training_labels"]
        steps[-1]["input"] = ["model", "complete_evaluation"]
        self.assertEqual(procedure_problems(self.procedure), [])

    def test_fitted_selector_can_be_used_only_for_training_diagnostics(self):
        """评分可使用训练折子采样拟合的选择器，分类器仍必须提供留出预测。"""
        steps = self.procedure["candidate"]["steps"]
        steps.insert(0, _step("fit_estimator", ["training_fold"], "selectors", "lasso_feature_selection"))
        steps.insert(1, _step("aggregate", ["selectors"], "training_stability", "jaccard_stability"))
        self.assertEqual(procedure_problems(self.procedure), [])
        steps.pop()
        self.assertTrue(any("留出折推理" in reason for _, reason in procedure_problems(self.procedure)))

    def test_training_fitted_imputer_can_transform_evaluation_fold(self):
        """明确标记仅使用训练折拟合统计量时不误判为留出泄漏。"""
        steps = self.procedure["candidate"]["steps"]
        steps.insert(0, _step("impute", ["training_fold"], "imputation_means", "fit_mean"))
        steps.insert(2, {**_step("impute", ["evaluation_fold", "imputation_means"], "imputed_evaluation",
                                 "transform_mean"),
                         "parameters": {"fit_on": "training_fold", "use_fitted": True}})
        steps[-1]["input"] = ["model", "imputed_evaluation"]
        self.assertEqual(procedure_problems(self.procedure), [])

    def test_imputation_binding_requires_matching_training_step(self):
        """复测中的成对均值插补步骤可自动关联，单独的留出折声明仍被拒绝。"""
        steps = self.procedure["candidate"]["steps"]
        steps.insert(0, {**_step("impute", ["training_fold"], "imputed_training", "mean_imputation"),
                         "parameters": {"fit_on": "training_fold", "strategy": "mean"}})
        steps.insert(2, {**_step("impute", ["evaluation_fold"], "imputed_evaluation", "mean_imputation"),
                         "parameters": {"fit_on": "training_fold", "strategy": "mean"}})
        steps[-1]["input"] = ["model", "imputed_evaluation"]
        bound = bind_imputation_inputs(self.procedure)
        fixed = bound["candidate"]["steps"]
        self.assertEqual(fixed[2]["input"], ["evaluation_fold", "imputed_training_fitted_imputer"])
        self.assertEqual(procedure_problems(bound), [])
        self.assertEqual(steps[2]["input"], ["evaluation_fold"])
        steps[0]["parameters"].pop("fit_on")
        steps[2]["parameters"]["imputer_fitted_on"] = steps[2]["parameters"].pop("fit_on")
        self.assertEqual(procedure_problems(bind_imputation_inputs(self.procedure)), [])
        steps[2]["parameters"]["fit_on"] = "evaluation_fold"
        self.assertTrue(any("插补器" in reason
                            for _, reason in procedure_problems(bind_imputation_inputs(self.procedure))))
        steps[2]["parameters"].pop("fit_on")
        steps[0]["parameters"]["strategy"] = "median"
        steps[2]["parameters"]["use_fitted"] = True
        self.assertTrue(any("插补器" in reason
                            for _, reason in procedure_problems(bind_imputation_inputs(self.procedure))))

    def test_training_pool_predictions_can_feed_final_fit(self):
        """训练池预测允许供采样或伪标签使用，最终模型仍须在留出折评分。"""
        steps = self.procedure["candidate"]["steps"]
        steps.insert(0, _step("fit_estimator", ["training_fold"], "initial_model", "logistic"))
        steps.insert(1, _step("predict", ["initial_model", "training_fold"], "pool_scores", "predict_proba"))
        steps[2]["input"].append("pool_scores")
        self.assertEqual(procedure_problems(self.procedure), [])
        steps[1]["input"] = ["initial_model", "evaluation_fold"]
        self.assertTrue(any("训练步骤只能" in reason for _, reason in procedure_problems(self.procedure)))

    def test_training_definition_cannot_silently_use_evaluation_fold_as_unlabeled_pool(self):
        """即使输入列表未列出评估折，训练机制正文也不能暗中把它当伪标签池。"""
        steps = self.procedure["candidate"]["steps"]
        steps.insert(0, {
            **_step("custom", ["training_fold", "training_labels"], "model", "self_training"),
            "phase": "training", "definition": (
                "Train on labeled rows and pseudo-label the unlabeled pool "
                "(evaluation_fold features without labels)."
            ), "parameters": {"produces_model": True}, "diagnostics": ["Record pseudo-label count."],
        })
        problems = procedure_problems(self.procedure)
        self.assertTrue(any(field.endswith("definition") and "评估折" in reason
                            for field, reason in problems))

        steps[0]["definition"] = (
            "Train with an unlabeled pool created inside the training_fold. "
            "Never use evaluation_fold samples for training."
        )
        self.assertFalse(any(field.endswith("definition") for field, _ in procedure_problems(self.procedure)))

    def test_selector_can_emit_features_and_resample_sets(self):
        """复现医学候选同时产出最终特征和稳定性评分输入的步骤。"""
        steps = self.procedure["candidate"]["steps"]
        steps.insert(0, {**_step("select_features", ["training_fold"], "selected", "stability"),
                         "additional_outputs": ["resample_sets"]})
        steps[1]["input"].append("selected")
        steps.append(_step("score", ["resample_sets"], "stability", "selection_stability_jaccard"))
        self.assertEqual(procedure_problems(self.procedure), [])
        steps[0]["additional_outputs"].append("evaluation_fold")
        self.assertTrue(any("覆盖已有产物" in reason for _, reason in procedure_problems(self.procedure)))

    def test_schema_reports_the_invalid_step_instead_of_the_whole_arm(self):
        """保留坏步骤的位置，供 Planner 定向修订。"""
        spec = {**experiment("PILOT", [42]), "experimental_procedure": self.procedure}
        self.procedure["candidate"]["steps"][1]["operation"] = "predict_output"
        with self.assertRaises(ContractError) as raised:
            validate_artifact("experiment", spec)
        self.assertEqual(raised.exception.field_path, "experimental_procedure.candidate.steps.1.operation")


def test_dynamic_groups_and_comparisons_round_trip():
    """动态清单保留任意组数，并能为旧报告补齐主比较别名。"""
    spec = {
        "groups": [
            {"group_id": "G0", "description": "原始方法", "method": "baseline"},
            {"group_id": "G1", "description": "增强 A", "method": "augmentation_A"},
            {"group_id": "G2", "description": "增强 B", "method": "augmentation_B"},
            {"group_id": "G3", "description": "组合增强", "method": "combined_augmentation"},
        ],
        "comparisons": [
            {"comparison_id": "C1", "reference_group": "G0", "target_group": "G1", "role": "primary"},
            {"comparison_id": "C2", "reference_group": "G0", "target_group": "G2", "role": "secondary"},
            {"comparison_id": "C3", "reference_group": "G0", "target_group": "G3", "role": "secondary"},
        ],
    }
    groups = experiment_groups(spec)
    assert [row["group_id"] for row in groups] == ["G0", "G1", "G2", "G3"]
    assert experiment_arms(spec) == {
        "G0": "baseline", "G1": "augmentation_A",
        "G2": "augmentation_B", "G3": "combined_augmentation",
    }
    assert primary_comparison(spec)["comparison_id"] == "C1"
    ensure_experiment_aliases(spec)
    assert spec["baseline_ref"] == "baseline"
    assert spec["method_ref"] == "augmentation_A"


def test_legacy_specs_convert_to_dynamic_groups():
    """旧 baseline/candidate/control 清单恢复时仍得到相同组语义。"""
    spec = {"baseline_ref": "knn.raw", "method_ref": "knn.standardized", "control_ref": "knn.distance"}
    assert list(experiment_arms(spec)) == ["baseline", "candidate", "control"]
    comparisons = experiment_comparisons(spec)
    assert [(row["comparison_id"], row["reference_group"], row["target_group"]) for row in comparisons] == [
        ("C1", "baseline", "candidate"), ("C2", "control", "candidate")]
