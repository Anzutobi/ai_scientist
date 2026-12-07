# Research 工作流中的分析组件

**当前单 run 权威入口**：只有 Supervisor VERIFIED 后 `ErrorAnalysisService` 才能生成 `analysis.json`。它复用现有 `stats.json` 统计结构，并将受限 findings、exploration candidates、Supervisor manifest/result/protocol hash 与限制聚合。旧的 `stats.json`、`issues.jsonl`、`cases.jsonl`、`factors.jsonl` 暂时作为 ArtifactGate 的迁移兼容输出，阅读及下游决策优先使用已封存 `analysis.json`。Pilot 明确 `descriptive_only`。Supervisor analysis artifact receipt 同时核验 `analysis.json` 与迁移文件 hash。

| 时机 | 调用 | 用途 |
| --- | --- | --- |
| 正式数据下载或任务数据快照写入后，Pilot 训练前 | DataAnalysisWorker | 审计字段类型、缺失、异常值、分布和潜在泄漏 |
| Pilot 获得 Supervisor 核验后 | ErrorAnalysis | 报告单次配对变化和可行性信号 |
| Confirmation 获得 Supervisor 核验后 | ErrorAnalysis | 检查配对差异、效应量、种子一致性、适用的区间和错误案例 |
| ErrorAnalysis 提出具体问题，且 Planner 批准后 | DataAnalysisWorker | 用核验过的样本补充探索 |
| 上述结果形成后 | Planner | 结合假设、文献、协议、诊断和预算决定推进、修订、切换或结束 |

数据审计针对冻结的正式资源。Confirmation 复用 Pilot 的冻结数据与审计回执，已登记的内置数据直接由其加载器提供。审计与探索各自经 ProtocolManagement 审核，运行时策略绑定任务与数据 SHA-256。未通过审计的正式数据无法进入 Pilot 训练。

### 监督层和输入

实验 Gateway、Evaluator 注册表、ArtifactGate、分析 Gateway 与审计日志位于 `src/scientist_core/supervisor/`。Research CLI 默认使用仓库内置实现。`SCIENTIST_SUPERVISOR_ROOT` 仍可指定自有评价器登记目录。

`ResearchResultAdapter` 将批准的实验产物转换为统一 `AnalysisInput`。配对指标来自已核验的分数及评价记录。样本级分析需要 Supervisor 回执绑定的预测、独立评价端目标值和一致的留出样本 ID。文件缺失或没有被回执绑定时，相应种子只参与聚合诊断。已有文件哈希不一致会中止核验。具有同样哈希绑定和样本顺序的留出特征可用于探索。

### 分析深度和推进

ErrorAnalysis 只提供事实；Planner 写单次 `RunAssessment`；Manager 另写树级 `ResearchDecision` 并记录是否被接受、延后、拒绝或等待用户。`analysis/dossier.json` 引用 analysis hash、核验结果、数据审核、Assessment 和实际 Manager 决策，`analysis/report.md` 是单次实验唯一人工优先入口。探索候选标记 `EXPLORATORY_ONLY`。

Pilot 的单种子结果只报告原始指标、改善方向和局限，不输出显著性、置信区间或标准化效应量。Confirmation 通常有 3–5 个配对种子。诊断记录每组配对差异、整体效应和留一敏感性；方差退化时使用适用的回退检验并标明不可估计的量。当前实验协议未登记统计检验计划。诊断性区间只描述当前设置下的种子差异，少量种子和共用留出集限制可推广范围。

样本证据齐备时，Confirmation 输出可追溯的错误与对照案例。观察到的类别错误率差异可以记录为候选因素，证据仅支持探索性解释。ErrorAnalysis 提出具体问题后，Planner 可批准其中一个，也可跳过。补充探索的回答单独写入日志和产物，Planner 查看经 ArtifactGate 批准的摘要后完成评估。实验分数、预登记判据和证据 ID 来自 Supervisor 核验结果。

### 产物和运行条件

- 数据审计保存在实验 run 的 `analysis/dataset_audit/<task_id>/`。补充探索保存在 `analysis/exploratory/<task_id>/`。
- ErrorAnalysis 在 `analysis/error_analysis/` 保存 `stats.json`、`cases.jsonl`、`factors.jsonl`、`issues.jsonl` 和人工确认表。当有可审查的探索问题时，目录还包含获准交接的样本快照。
- 同目录保存 `analysis.json`，并在实验 run 的 `analysis/` 保存 `dossier.json` 与统一的 `report.md`。旧审计文件在当前兼容期仍保留，不作为第二条科学事实流。
- 各任务保存 `analysis_record.json` 和 `supervisor/artifact_receipt.json`。研究树记录 Planner 的探索审核及执行状态。
- DataAnalysisWorker 生成的代码和登记 Skill 通过本地 Docker 镜像执行。将 `SCIENTIST_WORKER_IMAGE` 指向已准备的镜像。内置评价器和确定性 ErrorAnalysis 可以在 CPU 上执行。
