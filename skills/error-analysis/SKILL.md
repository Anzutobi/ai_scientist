---
name: error-analysis
description: >-
  对 Supervisor 已核验的 Research Pilot 或 Confirmation 结果做确定性配对统计、
  留出预测案例分析与可追溯报告。统计计算由 ErrorAnalysisService 执行，
  补充探索在 ErrorAnalysis 提出具体问题并由 Planner 批准之后执行。
---

# ErrorAnalysis

## 适用输入

- Supervisor 已批准的实验运行清单、评价报告、预测、真实目标和对应哈希；
- 或 `DataAnalysisService` 按任务协议准备的只读数据副本；
- 当前任务允许访问的 Skill 清单和已批准输出目录。

未通过 Supervisor 核验的实验结果不得做误差诊断。缺少配对指标或批准回执时停止分析。样本级产物缺失时，保留核验好的聚合诊断并说明限制。

## 职责边界

- 统计核心结果由确定性 `ErrorAnalysisService` 计算，不能使用生成代码替代；
- `da-worker` 可以补充数据审计和探索分析，不得改变监督端核验结果；
- 任务需引用对应的 `AnalysisTaskSpec` 和已批准的数据 SHA-256；
- 只分析冻结输入，不重跑训练，不改实验协议，不直接采用反馈建议；
- Pilot 只提供单种子可行性信号。Confirmation 在样本证据齐备时提供事后案例并标记为探索性；
- 缺少已核验特征时不得推断特征因果作用。

## 输出

```text
analysis/<analysis_type>/<task_id>/
├── analysis_task.json
├── analysis_record.json
├── answer.md
├── run.json
├── history.jsonl
├── executions/
├── output/
└── supervisor/artifact_receipt.json

analysis/error_analysis/
├── stats.json
├── issues.jsonl
├── cases.jsonl
├── factors.jsonl
├── confirmations.md
└── report.md
```

Supervisor ArtifactGate 核对来源、输出清单和哈希、任务预算及动作审计日志。只有带有 `APPROVED` 回执的产物可以被 ResearchManager、Planner 和下游报告引用。
