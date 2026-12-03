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

### Step 6 选坏例与好例

先把样例选出来，再解释；顺序反过来就是先有结论再找例子。

- 坏例：错误分类、离群点、残差最大、假阴性/假阳性、空输出/超时、与预注册预测相反的 run；
- 好例：同 cell 同分布下的成功 run、与坏例最接近但正常的 run（匹配对照）、最强基线 run；
- 抽样规则必须可复现（阈值/排序/top-k/匹配键），写进 `selection_rule`；
- 每条案例能定位到 `run_id + cell_id + seed + record`，并附证据路径；
- 看到结果后才选的样例，`exploratory=true`；只有坏例的分析不合格。

### Step 7 归纳因子

```text
结果不支持 H1
├─ 实现问题？   → factor.level=code
├─ 数据问题？   → factor.level=data
├─ 统计问题？   → factor.level=analysis
├─ 条件不满足？ → factor.level=scientific（inconclusive）
└─ 假设真的错？ → factor.level=scientific（negative）
```

每个因子必须有：≥1 个坏例 `supports`、≥1 个好例 `controls`、可执行的 `falsification`、证据路径。
只在坏例上成立、无法排除混杂的，`confidence` 不得为 high。
看到结果后才提出的因子一律 `status=exploratory`；`confirmatory` 必须引用预注册假设 `hypothesis_ref`。

### Step 8 写反馈（只提议）

每个因子给一条 `feedback` 或明确 `no_action`：`action`（改什么）、`target`（改哪里）、
`verification`（怎么验证）、`scope`、`requires_plan_revision`。`status` 只能是 `proposed`/`no_action`。
`requires_plan_revision=true` 的必须走 `PLAN` 新 revision；人工确认记录在 `analysis/confirmations.md`。

### Step 9 生成 issues / cases / factors

问题写 `issues.jsonl`；案例写 `cases.jsonl`；因子与反馈写 `factors.jsonl`。三者不要混写：
issue 是「哪里有可判定的问题」，case 是「哪条样例能证明」，factor 是「为什么」。

`issues.jsonl` 字段：`issue_id / root_cause / retryable / learnable / scientific_outcome / severity /
evidence / impact / action / needs_rerun / rerun_cells`。

判定规则（与 `docs/03` §6 一致）：

- `retryable`：**同一协议、同一环境重跑**能否解决；修复、换方案不算；
- `learnable`：能指出改动目标、能在 `evals/tasks` 做 A/B、且不碰红线，三者全满足才为 true；
- `scientific_outcome`：仅 `root_cause=scientific` 时填写（negative / inconclusive）。

`issue.action` 必须指向文件/字段/参数，并说明如何验证已解决。反例：「再调调参」。

## 门禁

| ID | 检查 |
|---|---|
| `DIAG-COMPLETE` | 输入 run 与 manifest 对账一致 |
| `DIAG-DESCRIPTIVE` | 每 cell 有 n/均值/方差/分布检查 |
| `DIAG-ASSUMPTION` | 前提已检查，不满足有替代 |
| `DIAG-EFFECT` | 主结论有效应量 + CI |
| `DIAG-CORRECTION` | 多重比较已处理 |
| `DIAG-SENSITIVITY` | 至少 1 项 |
| `DIAG-CASES` | 至少 1 个坏例 + 1 个好例，均有可复现 selection_rule 与证据 |
| `DIAG-FACTORS` | 每个因子有 supports + controls + falsification + 证据 |
| `DIAG-FEEDBACK` | 每个因子有 proposed/no_action 反馈，含 target 与 verification |
| `DIAG-NO-HARK` | exploratory 不得写成 confirmatory；confirmatory 必须引用预注册 H |
| `DIAG-HUMAN-CONFIRM` | 只提议；未经 confirmations.md 确认不得改 plan/experiment/代码 |
| `DIAG-ATTRIBUTION` | 每条 issue 有分类字段与证据路径；scientific 带 scientific_outcome |
| `DIAG-ACTIONABLE` | 每条 action 可验证 |
| `DIAG-EXPLORATORY` | 探索性/确认性分开标注 |
| `DIAG-NEGATIVE` | 负结果如实保留 |

## 输出契约

```text
analysis/report.md
analysis/issues.jsonl     每行符合 schemas/issue.schema.json
analysis/cases.jsonl      每行符合 schemas/case.schema.json（坏例/好例）
analysis/factors.jsonl    每行符合 schemas/factor.schema.json（因子+反馈）
analysis/confirmations.md 人工确认记录（DIAG 不自填）
analysis/stats.json
analysis/figures/
```

`report.md` 的误差分析章节按固定顺序写：坏例/好例表 → 因子表 → 反馈表，
并分别标注 `exploratory` / `confirmatory`。

## 反模式

- 未校正的多重比较直接下结论；
- 把工程错误写成科学发现；
- 把 negative 改写成 positive；
- 只报均值不报方差/CI；
- 删掉不利 cell 而不写理由；
- 只看坏例、不设好例对照；
- 看到结果才编假设（HARKing）；
- DIAG 直接改协议/代码，绕过人工确认；
- 归因写"可能"，无法行动。

## 交接

`WRITE` 只能使用 `stats.json`、`issues.jsonl`、`cases.jsonl`、`factors.jsonl`、
`manifest.json` 与原始路径；`exploratory` 因子必须如实标注，`proposed` 反馈不得写成已实施。
`EVOLVE` 只把 `learnable=true` 的 issue 或人工确认过的因子作为候选。
缺证据时 WRITE 退回本技能，缺数据时本技能退回 `EXP`，协议有问题时回 `PLAN` 开新 revision。
