---
name: self-iteration
description: >-
  复盘一次运行的门禁与问题记录，提出单点、可回滚的流程改进，并在固定回归集上
  做 A/B 验证后决定采纳或回滚。当任务进入 EVOLVE 阶段，或用户要求复盘、
  优化提示词与配置、总结这次为什么慢/为什么返工时使用。
---

# Self Iteration（自迭代）

## 概览

只做"复盘 → 提案 → A/B → 采纳/回滚"的工程闭环，不做"自我进化"的叙事。
一次只改一处；没有回归验证就不设默认。

规范文档：`../../docs/06-self-iteration.md`。

## 何时使用

- 进入 `EVOLVE` 阶段；
- 用户要求复盘一次运行、减少返工、优化流程；
- 同一类问题反复出现，需要一个可验证的改动。

## 何时不用

- 问题是一次性环境故障：修完即可，不必立项；
- 要改评估口径、门禁阈值、数据划分：走人工评审，不属于本技能；
- 要做新的实验设计：`experiment-design`。

## 能力检查

- **输入**：`gates/`、`analysis/issues.jsonl`、`analysis/cases.jsonl`、`analysis/factors.jsonl`、`analysis/confirmations.md`、`state.json`、`manifest.json` 可读；
- **回归集**：`evals/tasks/` 至少 3 个任务；不足时先建，不得用"单次跑通"替代；
- **记忆**：必须能读 `memory/lessons.jsonl`，避免重复提案。

## 流程

### Step 1 复盘

按"阶段 × 失败类型"统计：

| 维度 | 看什么 |
|---|---|
| 失败位置 | 哪个阶段 FAIL/WARN 最多 |
| 失败类型 | `root_cause / retryable / learnable / scientific_outcome` 分布 |
| 因子结构 | `factor.level` 分布、confirmatory/exploratory 比例、对照覆盖率 |
| 成本结构 | LLM / 计算 / 人工 |
| 返工 | 回退次数、重跑 cell 数 |
| 交付质量 | claim 支撑率、数字可追溯率、人工复核耗时 |

只把 `learnable=true` 的 issue 列为提案候选；其余只做修复/重跑。
因子只有在 `analysis/confirmations.md` 被人工确认后才可作为提案依据；`exploratory` 因子可写进
`retro.md`，但不得直接变成默认做法。提案应引用 `factor_id` / `issue_id`。

### Step 2 查记忆

先在 `memory/lessons.jsonl` 查同类问题是否提过：
已试过且失败的不原样重提；条件变化时可以重提，并写明差异。

### Step 3 写提案

```json
{
  "proposal_id": "p-001",
  "class": "skill | prompt | retrieval | code_template | config | workflow",
  "target": "skills/literature-review/SKILL.md#Step 2",
  "problem": "LIT 40 篇只有 6 篇进入 synthesis，证据利用率 0.15",
  "change": "筛选步骤加入 3 个子问题的匹配度打分，低于 2 分丢弃",
  "expected_effect": "证据利用率 ≥ 0.3，单源数不增加",
  "eval": {"tasks": ["evals/tasks/toy-mlp-lr.yaml"], "metric": "evidence_utilization", "n": 3},
  "risk": "可能漏掉跨领域关键证据",
  "rollback": "还原目标文件到改动前 sha1",
  "status": "proposed"
}
```

五件事缺一不可：问题、改动、预期效果、怎么测、怎么回滚。

### Step 4 A/B 回归

- 先跑改动前基线，存 `evolution/experiments/baseline-<date>/`；
- 同一批任务、同一预算、同一模型跑改动后；
- 至少 3 次重复，报中位数与范围，不报单次最好成绩；
- 有留出集时，用 1–2 个未参与调参的任务验证。

### Step 5 采纳或回滚

| 结果 | 处置 |
|---|---|
| 主指标提升且成本不显著变差 | 采纳，更新默认，写 `applied.md` |
| 主指标不变、成本下降 | 采纳（效率改进） |
| 主指标下降 | 拒绝，保留数据 |
| 3 次方向不一致 | 不采纳，标注证据不足 |

`applied.md` 记录：文件、前后 sha1、生效日期、回滚命令。

## 红线

| 对象 | 原因 |
|---|---|
| `evals/` 任务与判分 | 运动员不能改裁判 |
| 门禁检查项与阈值 | 否则可以把 FAIL 改没 |
| 数据划分与校验和 | 否则等于换题 |
| 统计检验与 α | 否则等于 p-hacking |
| `paper/`、`analysis/`、`experiment/raw/` | 结论必须来自当次运行 |

## 门禁

| ID | 检查 |
|---|---|
| `EVO-ONE-CHANGE` | 每个提案只改一处 |
| `EVO-HYPOTHESIS` | 有预期效果与可测指标 |
| `EVO-ROLLBACK` | 有明确回滚方法 |
| `EVO-BASELINE` | 有改动前基线 |
| `EVO-REPEAT` | ≥3 次重复 |
| `EVO-HELDOUT` | 有留出集或说明为何没有 |
| `EVO-NO-JUDGE-EDIT` | 未修改评估口径/门禁/划分 |
| `EVO-RECORD` | `applied.md` 记录完整 |

## 输出契约

```text
evolution/retro.md
evolution/proposals.jsonl      每行符合 schemas/proposal.schema.json
evolution/experiments/
evolution/applied.md
```

## 反模式

- 一次改五处，无法归因；
- 只跑一次就采纳；
- 用回归集单点成绩当唯一证据；
- 改门禁让结果通过；
- 改完不记录，无法回滚；
- 重复提案（不查记忆）。

## 交接

采纳/拒绝后**不直接写记忆**：把结论留在 `applied.md`，由编排层触发
`memory-curation` 落成 lesson/pitfall。
