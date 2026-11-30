# 04 · 误差分析模块（DIAG）

## 1. 目标与边界

**目标**：在写任何结论之前，回答四个问题：

1. 数据/执行是否有问题？（工程）
2. 观察到的是真实效应还是噪声？（统计）
3. 如果不成立，是因为假设错、实现错，还是条件不满足？（归因）
4. 下一步能做什么具体动作？（可执行反馈）

**不做什么**：

- 不重跑实验（重跑由编排层决定，`DIAG` 只指出「哪个 cell 需要重跑」）；
- 不改协议（协议问题回 `PLAN`）；
- 不写论文叙事（`05` 的事）；
- 不因为结果不符合预期就判定「实验失败」。

---

## 2. 输入

| 来源 | 内容 |
|---|---|
| `experiment/raw/*.jsonl` | 逐 run 原始输出 |
| `memory/lessons.jsonl` | 历史失败信号与排查顺序（仅参考，不替代本次统计） |
| `experiment/manifest.json` | 执行身份、cell 与 seed、成本 |
| `experiment/env.lock`、`checksums.sha256` | 环境与完整性 |
| `plan/protocol.json` | 预注册的指标、检验、停止规则 |
| `experiment/deviations.md` | 已知偏离 |

---

## 3. 输出

```text
analysis/
├── report.md        人读版：数据质量 → 描述统计 → 检验 → 敏感性 → 归因 → 建议
├── issues.jsonl     一条问题一行（见下），供 WRITE 与 EVOLVE 引用
├── stats.json       所有统计量的机器可读汇总
└── figures/         图（只存可再生的脚本引用）
```

`issues.jsonl` 字段：

```json
{
  "issue_id": "iss-003",
  "root_cause": "code",
  "retryable": true,
  "learnable": false,
  "severity": "major",
  "evidence": ["experiment/raw/c03.jsonl:12", "analysis/stats.json#/H1"],
  "impact": "H1 的效应量被一个离群 cell 拉动",
  "action": "重跑 c03（seed 1-3），并在 stats 中排除该 cell 后复算",
  "needs_rerun": true,
  "rerun_cells": ["c03"]
}
```

`scientific_outcome` 仅在 `root_cause=scientific` 时出现（`negative` / `inconclusive`），其他根因禁止填写。
字段语义与 `learnable` 判定规则见 `03-experiment.md` §6；机器校验见 `schemas/issue.schema.json`。

`stats.json` 至少包含：每个假设的检验名、样本量、效应量、置信区间、p 值、校正后 p 值，
以及「探索性 / 确认性」标记。

---

## 4. 流程

```text
完整性 → 描述统计 → 前提检查 → 主检验 → 效应量与CI
   → 多重比较校正 → 敏感性分析 → 归因 → 生成可执行反馈 → 门禁
```

**4.1 完整性**

- 期望/实际 run 数、缺失字段、空输出；
- 每个 cell 的 seed 是否齐全；
- 参数是否与协议一致（用 manifest 对账）。

**4.2 描述统计**

- 每个 cell：n、均值、标准差、中位数、IQR、缺失率；
- 分布图与离群点检查（IQR 或 MAD 规则，写清阈值）；
- 明确「聚合前先看图」，不允许只报均值。

**4.3 前提检查**

| 检验 | 前提 | 不满足时 |
|---|---|---|
| t 检验 | 近似正态或大样本、方差齐性 | Welch 校正 / 非参数检验 |
| 方差分析 | 正态、方差齐、独立 | Kruskal-Wallis |
| 比例检验 | 独立、期望频数 ≥5 | 精确检验 |
| 回归 | 线性、残差独立同分布 | 稳健回归 / 变换 |

前提不满足时**换检验并记录**，不得硬跑。

**4.4 主检验**

- 严格按协议的检验与 α；
- 报效应量与 95% CI（p 值单独没有意义）；
- 多重比较按协议校正（Holm / BH），并在 `stats.json` 同时给原始与校正值。

**4.5 敏感性分析**

- 去掉最大/最小的 1 个 cell 后结论是否稳定；
- 换 seed 集合、换聚合方式（均值 vs 中位数）；
- 若结论只在某种处理下成立，必须在报告中写明。

**4.6 归因**

把「假设不成立」拆成可检查的分支：

```text
结果不支持 H1
├─ 实现问题？   → 代码审查/单元测试/小样本复算（root_cause=code）
├─ 数据问题？   → 校验和/分布/泄漏检查（root_cause=data）
├─ 统计问题？   → 前提/校正/样本量（root_cause=analysis）
├─ 条件不满足？ → 协议中的适用条件是否成立（scientific + inconclusive）
└─ 假设真的错？ → 记录为负结果（scientific + negative），进入 WRITE
```

归因结论必须附证据路径；不能只写「可能是实现问题」。

**4.7 可执行反馈**

每条 issue 的 `action` 必须满足：

- 指向具体文件/字段/参数；
- 说明改什么、怎么验证；
- 能判断做完之后是否解决。

反例：「再调调参」「重新想想」「多跑几次」。

---

## 5. 门禁

| ID | 检查 | 失败级别 |
|---|---|---|
| `DIAG-COMPLETE` | 输入 run 与 manifest 对账一致 | fail |
| `DIAG-DESCRIPTIVE` | 每个 cell 有 n/均值/方差/分布检查 | fail |
| `DIAG-ASSUMPTION` | 检验前提已检查，不满足时有替代方案 | fail |
| `DIAG-EFFECT` | 主结论都有效应量与 CI | fail |
| `DIAG-CORRECTION` | 多重比较已校正或说明为何不需要 | fail |
| `DIAG-SENSITIVITY` | 至少 1 项敏感性分析 | warn |
| `DIAG-ATTRIBUTION` | 每条 issue 有 `root_cause + retryable + learnable` 与 evidence 路径；`scientific` 必须带 `scientific_outcome` | fail |
| `DIAG-ACTIONABLE` | 每条 issue 的 action 可验证 | fail |
| `DIAG-EXPLORATORY` | 探索性分析与确认性分析分开标注 | fail |
| `DIAG-NEGATIVE` | 负结果未被改写为正结果 | fail |

---

## 6. 反模式

| 反模式 | 后果 | 对策 |
|---|---|---|
| p-hacking | 假阳性 | 预注册 + 校正 + 探索性标注 |
| 把 bug 当发现 | 结论错误且可复现地错 | 归因分支 + 代码复算 |
| 只报均值 | 方差与离群点被掩盖 | 描述统计 + 分布图 |
| 删掉不利的 cell | 选择性报告 | 排除必须写理由并做敏感性分析 |
| 「不显著 = 无效应」 | 误读统计 | 报 CI，讨论功效 |
| 归因写「可能」 | 无法行动 | `action` 必须可验证 |

---

## 7. 交给 WRITE 的契约

`WRITE` 只能使用：

- `analysis/stats.json` 的数值（不得手抄）；
- `analysis/issues.jsonl` 的问题与影响；
- `experiment/manifest.json` 的执行身份；
- 原始 run 的引用路径（用于附录与逐条复核表）。

`WRITE` 若发现某个 claim 缺少统计支撑 → 回 `DIAG`；`DIAG` 若发现缺数据 → 回 `EXP`。

---

## 8. 指标

| 指标 | 定义 | 用途 |
|---|---|---|
| 归因覆盖率 | 有 `root_cause + retryable + learnable` 且（`scientific` 时有 `scientific_outcome`）的 issue / 总 issue | 应 = 100% |
| 可执行率 | 有可验证 action 的 issue 占比 | 应 = 100% |
| 敏感性稳定率 | 敏感性分析后结论不变的假设占比 | 衡量结论稳健性 |
| 重跑触发率 | `needs_rerun=true` 的 issue 占比 | 过高说明上游质量差 |
| 探索性占比 | 探索性结论 / 全部结论 | 过高说明预注册不足 |
