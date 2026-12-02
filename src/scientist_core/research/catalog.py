"""V1 可执行实验清单，供 Planner 选择和 Manager 核对。"""

DATASET = "sklearn.iris"
BASELINE = "knn.raw"
EVALUATOR = "builtin.classification.v1"
METRICS = ("accuracy", "macro_f1")
METHODS = ("knn.standardized", "knn.distance_weighted", "knn.standardized_distance")
CATALOG = ({
    "executor_id": "iris_knn",
    "dataset_ref": DATASET,
    "split_ref": "stratified-holdout-v1",
    "baseline_ref": BASELINE,
    "method_refs": list(METHODS),
    "evaluator_ref": EVALUATOR,
    "metrics": list(METRICS),
    "scope": "Iris 表格三分类，评估特征标准化及 KNN 距离加权",
    "minimum_wall_seconds": 5,
    "dataset_bytes": 6000,
},)
