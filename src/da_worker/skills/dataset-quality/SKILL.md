---
name: dataset-quality
description: Inspect a structured dataset for quality and experiment suitability.
tools:
  - name: audit_dataset_quality
    description: Check supported structured table formats, field roles, missingness, targets, duplicates and leakage signals.
    script: scripts/audit_dataset.py
---
# 数据集质量审计

正式生成式 Pilot 前由 DA Worker 调用。读取参数 path、format、task_type 及可选 target、features、delimiter、dataset_manifest，按冻结的字段角色检查 ID、目标和实际列。返回质量统计与阻断原因。最多分析前 10,000 行，报告是否截断。不输出原始样本值。
