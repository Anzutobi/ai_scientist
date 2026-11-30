---
name: experiment-design
description: >-
  把研究问题与文献证据转化为可证伪、可执行、预算内的实验协议，包含基线选择、
  假设与否证条件、变量、统计检验、停止规则和预注册哈希。当任务进入 PLAN 阶段，
  或用户要求设计实验、定基线、写研究方案时使用。
---

# Experiment Design（实验方案）

## 概览

你的产出是 `PLAN` 阶段的协议：别人按它就能跑，跑完能判断假设真假。
没有否证条件的方案不算方案，只是一段愿望。

规范文档：`../../docs/02-plan.md`。

## 何时使用

- 进入 `PLAN` 阶段；
- 用户给了想法/现象，要变成可执行实验；
- `EXP` 因环境、数据或范围问题退回，需要修订协议（开新 revision）。

## 何时不用

- 还没有证据支撑基线选择：先回 `literature-review`；
- 要执行实验：`EXP` 阶段的 stage prompt；
- 要分析已有结果：`error-analysis`。

## 能力检查

- **上游证据**：必须能读 `literature/evidence.jsonl`；缺证据时在 `plan.md` 标注"工程默认值"；
- **预算**：`task.yaml` 的 budget 是硬上限，估算超了先缩范围；
- **记忆**：可参考 `memory/lessons.jsonl` 里的历史参数与失败配置，但不得当作证据引用。

## 流程

### Step 1 复述问题与约束

一句话写清"在什么条件下，验证什么关系"；列出时间、算力、数据可得性、禁止事项。
约束与任务描述冲突时，以更严格者为准并写明。

### Step 2 选基线

- 优先文献中可复现的公开基线；
- 基线必须与实验组共享数据、划分、环境、预算口径；
- 写清"为什么是这个基线"并附 `evidence_refs`；
- 没有合适基线时，实现最简单的合理基线，并说明它为什么合理。

### Step 3 立假设

每条假设包含：

```json
{
  "id": "H1",
  "statement": "在 X 条件下，方法 A 的指标高于基线 B",
  "prediction": "Δ ≥ 0.03（绝对）",
  "falsification": "95% CI 覆盖 0，或 Δ < 0.01",
  "evidence_refs": ["ev-003"]
}
```

一条假设只检验一个主效应；交互效应用独立假设。

### Step 4 定变量、数据与环境

- 自变量：取值范围；
- 因变量：主指标 1 个 + 辅助指标（辅助指标不得用于主结论）；
- 控制变量：数据版本、模型、种子集合、硬件；
- 数据：来源、校验和、划分策略、license；
- 环境：解释器、依赖、硬件。

### Step 5 定统计与停止规则

- 预先指定检验、效应量、置信水平、多重比较校正、α；
- 预先指定停止规则（省预算，也防"跑得久就显著"）；
- 探索性分析单独列出，不进入主结论。

### Step 6 估预算并预注册

- cell 数 × 单 cell 成本 ≤ 预算；超了缩 cell 或减 seed；
- 写入 `protocol.json` 后计算 sha1，存 `plan.sha1`；
- 之后任何偏离写入 `experiment/deviations.md`，改方案必须开 `rev-N`。

## 门禁

| ID | 检查 |
|---|---|
| `PLAN-FALSIFIABLE` | 每条假设有可观测的证伪条件 |
| `PLAN-BASELINE` | 有基线 + 理由 + 证据引用 |
| `PLAN-VARIABLES` | 三类变量齐全 |
| `PLAN-DATA` | 来源/版本/划分明确 |
| `PLAN-STATS` | 检验/效应量/校正/α 已指定 |
| `PLAN-STOP` | 有停止规则 |
| `PLAN-POWER` | 有样本量或功效依据 |
| `PLAN-BUDGET` | 不超 `task.yaml` 预算 |
| `PLAN-EVIDENCE-USE` | 关键决策有 `evidence_refs` 或标注工程默认值 |
| `PLAN-SCOPE` | cell 数 × 单 cell 成本可完成 |

## 输出契约

```text
plan/plan.md        人读版：问题、假设、方案、风险、时间线
plan/protocol.json  机器读版（字段见 schemas/plan.schema.json）
plan/plan.sha1      protocol.json 的哈希
```

## 反模式

- 假设不可测，跑完也无法判真假；
- 没有基线，提升无法归因；
- 一次改多个因子，却只给一个假设；
- 用测试集调参；
- 事后改方案（HARKing）；
- 协议里留"待定/视情况而定"。

## 交接

`EXP` 只执行协议里写明的 cell、种子、环境与停止规则；遇到不可执行先写
`experiment/blockers.md`，由编排层决定回 `PLAN` 还是终止。
