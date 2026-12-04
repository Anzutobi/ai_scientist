"""为生成式实验提供可复核的数据质量审核输入。"""
from __future__ import annotations

import json

import da_worker

from ..analysis.service import DataAnalysisError


class DatasetAuditGenerator:
    """驱动 DA Worker 运行一个登记的统计 Skill，并交付机器可读结果。"""

    def __init__(self, dataset: dict, task_type: str) -> None:
        """从冻结实验配置选择统计所需的字段。"""
        self.arguments = {name: dataset[name] for name in ("format", "target", "features", "delimiter")
                          if name in dataset}
        self.arguments["task_type"] = task_type

    def next_action(self, *, request, prepared, skills, history):
        """发出一次统计调用，随后只接受此次成功调用的 JSON。"""
        if not history:
            path = prepared.dataset_path.relative_to(prepared.workspace).as_posix()
            return da_worker.RunSkillAction("统计冻结数据质量", "audit_dataset_quality",
                                           {**self.arguments, "path": path})
        result = history[-1].get("result", {})
        if result.get("ok") is not True:
            raise DataAnalysisError("DA Worker 数据质量统计未成功")
        try:
            stats = json.loads(result["stdout"])
        except (KeyError, TypeError, ValueError) as exc:
            raise DataAnalysisError("DA Worker 数据质量报告不是有效 JSON") from exc
        if not isinstance(stats, dict) or not {"rows_checked", "sample_truncated", "blockers"} <= stats.keys():
            raise DataAnalysisError("DA Worker 数据质量报告缺少必需字段")
        return da_worker.AnswerAction("提交数据质量统计供 Supervisor 审核",
                                      json.dumps(stats, ensure_ascii=False, sort_keys=True))
