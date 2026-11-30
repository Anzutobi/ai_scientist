---
name: error-analysis
description: >-
  对实验原始记录做完整性检查、描述统计、前提检查、假设检验、敏感性分析与归因，
  用统一失败分类产出可执行的 issues.jsonl 与 stats.json。当任务进入 DIAG 阶段，
  或用户要求分析结果、判断显著性与误差来源时使用。
---

# Error Analysis（误差分析）

## 概览

你的任务不是让结果显著，而是回答四个问题：数据/执行有没有问题、观察到的是不是真效应、
如果不成立是哪种原因、下一步具体做什么。

规范文档：`../../docs/04-error-analysis.md`；失败分类的权威定义在
`../../docs/03-experiment.md` §6。

## 何时使用

- 进入 `DIAG` 阶段；
- 用户拿来一批 run 记录，问"这个提升可信吗 / 为什么没复现 / 这些失败算 bug 吗"；
- WRITE 发现某个 claim 缺统计支撑，退回 DIAG。

## 何时不用

- 原始记录还没生成：回 `EXP`；
- 要改实验方案：回 `experiment-design`；
- 要写论文叙事：`paper-writing`。

## 能力检查

- **原始数据**：能读 `experiment/raw/*.jsonl` 与 `manifest.json`；缺任何一个就停；
- **统计**：能用（或自行实现）t 检验、非参数检验、效应量、CI、Holm/BH；
- **记忆**：可参考 `memory/lessons.jsonl` 的排查顺序，但不得替代本次统计。

## 流程

### Step 1 完整性与对账

- 期望 run 数 vs 实际 run 数；缺失字段、空输出、超时；
- 每个 cell 的 seed 是否齐全；
- 参数是否与 `protocol.json` 一致（用 manifest 对账）。

### Step 2 描述统计

每 cell 报 n、均值、标准差、中位数、IQR、缺失率；画分布并标离群点规则
（IQR 或 MAD，写清阈值）。聚合前先看图。

### Step 3 前提检查

| 检验 | 前提 | 不满足时 |
|---|---|---|
| t 检验 | 近似正态或大样本、方差齐 | Welch / 非参数 |
| 方差分析 | 正态、方差齐、独立 | Kruskal-Wallis |
| 比例检验 | 独立、期望频数 ≥5 | 精确检验 |
| 回归 | 线性、残差独立同分布 | 稳健回归 / 变换 |

换检验必须记录理由，不得硬跑。

### Step 4 主检验与校正

严格按协议的检验与 α；报效应量 + 95% CI；多重比较按协议校正，
`stats.json` 同时保留原始与校正 p 值。

### Step 5 敏感性分析

至少一项：去极值、换 seed 集合、换聚合方式。结论只在某种处理下成立时必须写明。

### Step 6 归因

```text
结果不支持 H1
├─ 实现问题？   → root_cause=code
├─ 数据问题？   → root_cause=data
├─ 统计问题？   → root_cause=analysis
├─ 条件不满足？ → root_cause=scientific + inconclusive
└─ 假设真的错？ → root_cause=scientific + negative
```

每条归因附证据路径；不能只写"可能是实现问题"。

### Step 7 生成 issues.jsonl

字段：`issue_id / root_cause / retryable / learnable / scientific_outcome / severity /
evidence / impact / action / needs_rerun / rerun_cells`。

判定规则（与 `docs/03` §6 一致）：

- `retryable`：**同一协议、同一环境重跑**能否解决；修复、换方案不算；
- `learnable`：能指出改动目标、能在 `evals/tasks` 做 A/B、且不碰红线，三者全满足才为 true；
- `scientific_outcome`：仅 `root_cause=scientific` 时填写（negative / inconclusive）。

`action` 必须指向文件/字段/参数，并说明如何验证已解决。反例："再调调参"。

## 门禁

| ID | 检查 |
|---|---|
| `DIAG-COMPLETE` | 输入 run 与 manifest 对账一致 |
| `DIAG-DESCRIPTIVE` | 每 cell 有 n/均值/方差/分布检查 |
| `DIAG-ASSUMPTION` | 前提已检查，不满足有替代 |
| `DIAG-EFFECT` | 主结论有效应量 + CI |
| `DIAG-CORRECTION` | 多重比较已处理 |
| `DIAG-SENSITIVITY` | 至少 1 项 |
| `DIAG-ATTRIBUTION` | 每条 issue 有分类字段与证据路径；scientific 带 scientific_outcome |
| `DIAG-ACTIONABLE` | 每条 action 可验证 |
| `DIAG-EXPLORATORY` | 探索性/确认性分开标注 |
| `DIAG-NEGATIVE` | 负结果如实保留 |

## 输出契约

```text
analysis/report.md
analysis/issues.jsonl     每行符合 schemas/issue.schema.json
analysis/stats.json
analysis/figures/
```

## 反模式

- 未校正的多重比较直接下结论；
- 把工程错误写成科学发现；
- 把 negative 改写成 positive；
- 只报均值不报方差/CI；
- 删掉不利 cell 而不写理由；
- 归因写"可能"，无法行动。

## 交接

`WRITE` 只能使用 `stats.json`、`issues.jsonl`、`manifest.json` 与原始路径；
缺证据时 WRITE 退回本技能，缺数据时本技能退回 `EXP`。
