---
name: experiment-execution
description: >-
  严格按已冻结的实验协议执行矩阵，锁定环境与数据校验，逐 run 记录原始输出、
  统一失败分类与 manifest，供误差分析复核。当任务进入 EXP 阶段，或用户要求
  跑实验、批量执行配置、复现某组结果时使用。
stages: [EXP]
purposes: [execution]
triggers: [execute, run, worker, 执行, 运行]
---

# Experiment Execution（实验执行）

## 概览

你只执行协议，不改协议；只记录事实，不下科学结论。产出必须能让别人回答：
"跑了什么、在什么环境、数据是哪个版本、哪些失败、花了多少"。

规范文档：`../../docs/03-experiment.md`；产物字段见 `schemas/run.schema.json`。

## 何时使用

- 进入 `EXP` 阶段；
- 用户给定 `protocol.json`，要求按 cell × seed 跑完；
- 需要补跑被 `DIAG` 标记为 `needs_rerun` 的 cell。

## 何时不用

- 协议还没冻结：先回 `experiment-design`；
- 结果已有、要分析：`error-analysis`；
- 只是想调参看效果：那属于探索性工作，先改协议并预注册。

## 能力检查

- **执行**：能起子进程/容器，有超时与资源上限；没有沙箱时至少记录裸机环境并声明风险。
- **文件**：只写 `runs/<run_id>/experiment/`；不改 `plan/`、`task.yaml`。
- **模型**：只允许 `task.yaml` 白名单内的模型；请求前后都校验。
- **记忆**：可读 `memory/lessons.jsonl` 的环境坑，但不替代校验。

## 流程

### Step 0 核对协议

计算当前 `protocol.json` 的 sha1，与 `plan.sha1` 比对；不一致立即停止，
写 `blockers.md`，不要"按最新的跑"。

### Step 1 环境锁定

- 记录解释器、包版本、CUDA/驱动、硬件型号到 `env.lock`；
- 优先容器或 venv；无法容器化时至少生成可重建的依赖清单；
- 装包失败 → 记录 `root_cause=environment`，不要换版本硬跑。

### Step 2 数据校验

- 下载后计算 sha256，与协议 `checksum` 比对；
- 检查行数、类别分布、缺失率、标签范围；
- 校验失败 → 记录 `root_cause=data` 并停止，不许"先跑跑看"。

### Step 3 冒烟测试

1 个 cell × 1 个 seed × 最小配置；日志写 `logs/smoke.log`，产物不进 `raw/`。
冒烟失败按失败分类处理。

### Step 4 执行矩阵

- 严格按协议展开 `cells × seeds`；
- 并发不超过本机资源与模型服务槽位；
- 每个 cell 记录开始/结束时间、退出码、异常栈；
- 支持中断续跑：已完成 cell 跳过，manifest 标 `resumed`；
- 每次尝试单独记录，不合并重试。

### Step 5 逐 run 记录

每个 run 写一行 `raw/<cell_id>.jsonl`：参数、seed、原始输出、用时、退出码、失败分类。
禁止只存聚合指标。

### Step 6 汇总与自检

- `manifest.json`：身份、cell 状态、成本（tokens、wall time）；
- `checksums.sha256`：所有产物校验和；
- 对账：期望 run 数 vs 实际、空输出比例、seed 是否齐全。

### Step 7 偏离与阻塞

- 任何与协议的偏离写 `deviations.md`（改了什么、为什么、影响）；
- 不可执行的阻塞写 `blockers.md`，由编排层决定回 `PLAN` 还是终止。

## 失败分类（必须使用）

| root_cause | retryable | learnable | scientific_outcome | 处理 |
|---|---|---:|---:|---|---|
| `environment` | 是（≤2 次） | 否 | — | 修环境后重跑同 cell |
| `data` | 否 | 否 | — | 停止并回 PLAN |
| `code` | 是 | 否（除非同类 bug 反复出现且可模板化） | — | 修代码后重跑同 cell |
| `configuration` | 是 | 否 | — | 修配置后重跑同 cell |
| `service` | 是（退避） | 否 | — | 记录重试次数 |
| `analysis` | 是（仅修实现，不改口径） | 否（除非能写成可回归的检查规则） | — | 回 EXP 修实现或回 DIAG 重算 |
| `scientific` | 否 | 否 | negative / inconclusive | negative 进 WRITE；inconclusive 由 PLAN 新 revision 决定是否补跑 |

判定口径：

- `retryable`：**同一协议、同一环境重跑**能否解决；修复、换方案不算；
- `learnable`：需同时满足"能指出改动目标、能在 `evals/tasks` 做 A/B、不碰红线"；
- `scientific_outcome`：仅 `root_cause=scientific` 时填写。

## 门禁

| ID | 检查 |
|---|---|
| `EXP-HASH` | 执行前 `protocol_sha1` 一致 |
| `EXP-ENV` | `env.lock` 完整（解释器/包/硬件） |
| `EXP-DATA` | 数据校验和与协议一致 |
| `EXP-COMPLETE` | 实际 run 数 = 协议期望数（或已记录偏离） |
| `EXP-RAW` | 每个 run 都有原始输出 |
| `EXP-EMPTY` | 空输出比例 = 0 或已记录并排除 |
| `EXP-NO-SILENT-RETRY` | 每次重试都单独记录 |
| `EXP-MANIFEST` | manifest 字段齐全且可解析 |
| `EXP-COST` | 实际成本 ≤ 预算（超了要写原因） |

## 输出契约

```text
experiment/env.lock
experiment/manifest.json      符合 schemas/run.schema.json
experiment/raw/<cell_id>.jsonl
experiment/logs/
experiment/deviations.md
experiment/blockers.md        仅在阻塞时生成
experiment/checksums.sha256
```

## 反模式

- 静默换模型/换版本/少跑 seed；
- 只存聚合指标；
- 吞异常后重跑，隐藏失败率；
- 少跑 seed 凑数；
- 冒烟通过就直接全量跑；
- 把大文件塞进 run 目录（只存校验和与外部路径）；
- 把 `scientific/negative` 当工程问题重跑到显著。

## 交接

`DIAG` 只基于 `raw/`、`manifest.json`、`env.lock`、`checksums.sha256`、
`deviations.md`、`blockers.md` 做分析；缺数据回本技能补跑，协议本身有问题回
`experiment-design` 开新 revision。
