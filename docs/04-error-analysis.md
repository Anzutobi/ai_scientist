# ErrorAnalysis 与 DataAnalysis

本页说明集成后的确定性误差分析和 `da-worker` 探索分析。两者共用 `AnalysisTaskSpec`、研究运行目录、Supervisor 动作审计和 ArtifactGate 产物回执，执行职责相互独立。

## 文件组织

```text
src/scientist_core/analysis/
├── models.py
├── service.py
├── supervisor_gateway.py
├── research_result_adapter.py
└── error_analysis/
    ├── service.py
    └── statistics.py

src/da_worker/                         上游 da-worker 包及其 Skills
schemas/analysis_task.schema.json
schemas/analysis_record.schema.json
schemas/case.schema.json
schemas/factor.schema.json
```

`research/` 保存实验设计和执行。`analysis/` 接收已经冻结的数据或经过 Supervisor 核验的结果，并将记录写回对应 run。

## 分析任务契约

`AnalysisTaskSpec` 使用 `task_id`、`research_id`、`hypothesis_id`、`analysis_type`、`parameters` 和 `dataset_ref` 标识一次任务。`analysis_type` 支持 `dataset_audit`、`error_diagnostic` 和 `exploratory`。

数据审计和探索任务需要经 ProtocolManagement 审核的任务草案与数据 SHA-256。误差诊断需要 `parameters.experiment_run_id`，并且输入只能由 `ResearchResultAdapter` 从 Supervisor 核验产物导出。

## da-worker 与 Supervisor

`DataAnalysisService` 通过上游 `da_worker.DataAnalysisWorker` 运行生成器、Executor、Reviewer 和 SkillRegistry。动作先经过 Supervisor 分析 Gateway 的策略检查，再由科研 Worker 的 `WorkerContainer` 执行。容器禁用网络、以只读根文件系统运行，并仅开放大小受限的临时输出目录。每个动作都写入追加式 Supervisor 审计日志。

数据审计在正式资源快照完成后、Pilot Worker 启动前运行。Manager 为同一假设的后续阶段复用已审计资源。探索分析由调用者提交 `exploratory` 任务，任务同样须经 ProtocolManagement 审核。

任务工作区位于所属实验 run 的 `analysis/<analysis_type>/<task_id>/`。其中保存 `analysis_task.json`、`analysis_record.json`、`answer.md`、`run.json`、`history.jsonl`、执行日志和任务产物。Supervisor ArtifactGate 核对任务、来源哈希、输出清单、文件哈希、大小限制和审计完整性。

当前 SupervisorSystem 通过 `ToolGateway.for_analysis` 开放这个独立工具入口。原有 `evaluate_model`、协议变更和实验报告 ArtifactGate 路径保持原接口。

## ErrorAnalysis 输入与时机

ResearchManager 在 Pilot 或 Confirmation 获得 `VERIFIED` 结果后调用 `ErrorAnalysisService`。`ResearchResultAdapter` 重新读取运行目录，核对 ResearchTree 节点、实验规格、运行清单、协议哈希、配对种子、Supervisor 批准回执、评价报告及预测和标签文件的 SHA-256。

不完整、被篡改或缺少批准回执的结果会被拒绝。Worker 自报指标和未经 Supervisor 核验的预测不会进入统计分析。候选预测和 Supervisor 核验目标被转换成只读 JSONL，作为可选的后续 DataAnalysis 输入。

## 统计输出

ErrorAnalysis 不调用 `da-worker` 计算核心统计量。它使用标准库统计函数生成配对差值的描述统计、配对 t 检验、退化情况下的符号检验、Holm 多重比较校正、效应量、区间估计和逐种子留一敏感性检查。分类任务和回归任务都可使用验证过的样本预测生成案例。

```text
<run>/analysis/error_analysis/
├── analysis_task.json
├── analysis_record.json
├── stats.json
├── issues.jsonl
├── cases.jsonl
├── factors.jsonl
├── confirmations.md
├── report.md
└── supervisor/artifact_receipt.json
```

事后挑选的错误案例和正确案例标记为探索性。未观察到特征级验证元数据时不推断因果因子。统计检验没有登记进当前实验协议时，报告将结果标记为诊断用途。单个配对种子不产生统计显著性或置信区间结论，并记录分析限制。

`issues.jsonl`、`cases.jsonl` 和 `factors.jsonl` 按对应 Schema 校验。人工确认表由服务首次创建，后续运行不会覆盖已有内容。ErrorAnalysis 不重跑实验、不修改实验协议，也不自动执行反馈建议。

## 本地配置

探索型分析使用现有 `ResearchChat` 和研究任务的 API 费用、调用次数及时限预算。代码和 Skills 在 `SCIENTIST_WORKER_IMAGE` 指定的本地 Docker 镜像中运行。镜像应安装任务获批使用的分析依赖。API 密钥由模型调用器管理，不传递给分析容器。

测试包括 `tests/test_da_worker_*.py`、`tests/test_analysis_service.py`、`tests/test_error_analysis.py`、`tests/test_research_execution.py`，以及 SupervisorSystem 的 `tests/unit/test_analysis_gateway.py`。需要同级 SupervisorSystem 和 Docker 镜像的容器执行尚未由纯 Python 单元测试覆盖。
