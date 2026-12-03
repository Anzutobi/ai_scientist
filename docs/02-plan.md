# 02 · Plan 模块（PLAN）

## 1. 目标与边界

**目标**：把研究问题 + 文献证据，变成一个**可证伪、可执行、预算内**的实验方案，并在执行前冻结。

**不做什么**：

- 不写代码（代码在 `EXP`）；
- 不预测结果（只写预期方向与判读阈值）；
- 不修改 `LIT` 的证据（发现证据不足就退回 `LIT`）；
- 不做「跑通即成功」的方案——没有证伪条件的方案一律打回。

**当前实现（第 4 步）**：只做证据充分性评估、限轮次的定向阅读请求、风险/工程默认值；
方案生成本身是 `noop` 占位，不写 `protocol.json` / `plan.sha1`。完整的方案门禁等生成实现后再启用。

> **临时适配器（非正式实现）**：`SCIENTIST_PLAN_BACKEND=llm` 时，`LLMPlanStage` 会在
> `decision_ready` 且没有待处理阅读请求后，让 LLM 生成 `protocol.json`；协议必须过 schema，
> `baseline.evidence_refs` 不能为空且所有引用必须真实存在。失败只加 `PLAN-LLM` warn，
> 保留占位产物，不进入 EXP。正式实现到位后删除 `stages/temp_llm_plan.py` 即可。
> 协议生成需要完整 JSON，输出预算由 `SCIENTIST_LLM_PLAN_MAX_TOKENS`（默认 4096）控制；
> 太小会被截断成非法 JSON。

---

## 2. 输入

| 来源 | 内容 |
|---|---|
| `task.yaml` | 问题、约束、预算、交付物 |
| `memory/lessons.jsonl` | 历史参数、失败配置、成本（仅作参考，不作证据） |
| `literature/evidence.jsonl` | 候选基线、方法、失败模式、冲突 |
| `literature/gap.md` | 切入点与风险 |
| 人工备注（可选） | 导师/作者对范围的限制 |

---

## 3. 输出

```text
plan/
├── evaluation.json              充分性评估（数量/覆盖/质量）
├── plan.md                      占位方案（当前为 TODO）
├── action.json                  空动作 noop
├── decision.json                sufficient / engineering_defaults
├── reading_request.json         证据不足时提交的定向阅读请求
├── reading_request.round-N.json 已消费的请求
└── risks.md                     采用默认值时的风险
```

`protocol.json` / `plan.sha1` 要等方案生成实现后才会出现；当前阶段刻意不伪造预注册。

`protocol.json` 的核心结构：

```json
{
  "protocol_version": "rev-1",
  "question": "……",
  "hypotheses": [
    {
      "id": "H1",
      "statement": "在 X 条件下，方法 A 的指标显著高于基线 B",
      "prediction": "Δ ≥ 0.03（绝对）",
      "falsification": "若 95% CI 覆盖 0 或 Δ < 0.01，则 H1 不成立",
      "evidence_refs": ["ev-003", "ev-011"]
    }
  ],
  "variables": {
    "independent": ["learning_rate", "batch_size"],
    "dependent": ["accuracy", "wall_time"],
    "controlled": ["dataset_version", "model", "seed_set"]
  },
  "baseline": {
    "name": "……",
    "why": "……",
    "evidence_refs": ["ev-007"]
  },
  "data": {"source": "……", "checksum": "……", "split_policy": "……"},
  "environment": {"python": "3.13", "packages": ["…"], "hardware": "…"},
  "execution": {
    "cells": 12,
    "seeds": [0, 1, 2],
    "stop_rule": "前 8 个 cell 效应量均 < 0.01 则提前停止"
  },
  "statistics": {
    "test": "Welch t-test",
    "correction": "Holm",
    "effect_size": "Cohen's d",
    "alpha": 0.05
  },
  "budget": {"llm_calls": 40, "wall_minutes": 90, "cost_usd": 2},
  "risks": ["数据下载失败", "显存不足"],
  "exploratory": ["额外记录 per-class 指标，但不用于主结论"]
}
```

---

## 4. 流程

```text
LIT 初筛：检索元数据与摘要
        ↓
PLAN 评估证据充分性（数量 / 关键词覆盖 / high+medium 质量）
   ├─ 不足：写 reading_request(mode=search, ≤ max_reading_rounds)
   │            ↓
   │       LIT 定向检索 → PLAN 重新评估
   └─ 足够：写 reading_request(mode=deep_read, ≤ max_deep_reads)
                ↓
           LIT 深度阅读（方法/基线/实验对比设计/局限）
                ↓
           PLAN 形成占位方案（noop）
   （补充/深读仍不足：标注风险、采用工程默认值；完全无证据才 FAIL）
```

**4.1 检索充分 vs 决策就绪**

`search_sufficient`（只说明文献够搜）：

- evidence 数量 ≥ 5；
- `query_plan.keywords` token 覆盖率 ≥ 0.5；
- `quality=high/medium` 至少占 40%。

`decision_ready`（说明能支撑方案决策）：

- `search_sufficient` 为真；
- 至少存在一条 `supports` 或 `refutes` 的证据；
- `baseline / method / data / metric` 四个维度全部覆盖。

“文献多”不等于“证据够”。

**4.2 定向阅读请求**

- 只允许 `max_reading_rounds` 轮（默认 1），轮次记录在 `state.supplement_round`；
- `max_new_papers` ≤ 剩余预算（`max_papers - 已用`），且不超过 5；
- LIT 只检索请求里的 `openalex_queries` / `arxiv_queries`，追加新证据，不重复已有 DOI/标题；
- 请求消费后改名为 `reading_request.round-N.json`，避免重复触发。

**4.3 深度阅读**

证据检索足够、但 `decision_ready` 不满足时，PLAN 请求对 `max_deep_reads` 篇候选做方法级阅读。
LIT 抓取 arXiv HTML / PDF 或 OA PDF，抽取 `methods / baselines / datasets / metrics /
experimental_design / useful_methods / limitations`，写入
`literature/deep_read_index.json` 与 `literature/deep_reads/`。

- 只有 `status=ok`（LLM 成功且至少提取到 methods 或 experimental_design）才算完成；
- 全文不可用 / LLM 失败 → `unavailable` / `partial`，显式保留；
- 目标论文失败时，LIT 会继续尝试其他有全文的候选（受尝试次数与轮次限制）；
- 请求轮次由 `max_deep_read_rounds` 控制，默认 1。

**4.4 方案生成（占位）**

当前是空动作：写 `plan/plan.md`（TODO）、`action.json`（`noop`）、`decision.json`。
证据仍不足时额外写 `risks.md`，并在 `decision.json` 标记 `engineering_defaults`。
完全没有 evidence 时返回 FAIL，编排层会进入 `WAITING_HUMAN`。

**4.5 假设、基线、统计（待实现）**

**4.5.1 假设**

- 每条假设必须写成「在什么条件下、预期什么方向、多大幅度」。
- 必须给出**证伪条件**（什么结果会让你承认假设错了）。
- 一条假设只检验一个主效应；交互效应用单独假设，避免一锅炖。

**4.5.2 基线**

- 优先用文献里可复现的公开基线；没有就自己实现最简单的合理基线。
- 基线必须和实验组共享数据、划分、环境，否则结论不可比。
- 写清「为什么是这个基线」，并引用 `evidence_refs`。

**4.5.3 变量与指标**

- 自变量：真正要操作的因子，列出取值范围；
- 因变量：主指标 1 个 + 辅助指标若干（辅助指标不得用于主结论）；
- 控制变量：模型、数据版本、随机种子集合、硬件。

**4.5.4 统计与停止**

- 预先指定检验方法、效应量、置信水平、多重比较校正；
- 预先指定停止规则（节省预算，同时避免「跑得久就显著」）；
- 探索性分析必须单独标注，不得混入确认性结论。

**4.5.5 预注册**

`protocol.json` 写入后计算 sha1，写入 `plan.sha1` 与 `gates/PLAN.json` 的 `frozen` 字段。
执行阶段的任何偏离都要在 `experiment/deviations.md` 记录原因与影响。

---

## 5. 门禁

| ID | 检查 | 失败级别 |
|---|---|---|
| `PLAN-FALSIFIABLE` | 每条假设都有可观测的证伪条件 | fail |
| `PLAN-BASELINE` | 有基线，且说明理由并引用证据 | fail |
| `PLAN-VARIABLES` | 自变量/因变量/控制变量齐全 | fail |
| `PLAN-DATA` | 数据来源、版本、划分策略明确 | fail |
| `PLAN-STATS` | 检验方法、效应量、校正方式已指定 | fail |
| `PLAN-STOP` | 有停止规则 | warn |
| `PLAN-POWER` | 有样本量/功效依据 | warn |
| `PLAN-BUDGET` | 预算不超过 `task.yaml` | fail |
| `PLAN-EVIDENCE-USE` | 关键决策有 `evidence_refs`，或标注为工程默认值 | warn |
| `PLAN-SCOPE` | 方案可在预算内完成（cell 数 × 单 cell 成本估算） | fail |
| `PLAN-SUFFICIENCY` | 证据数量/关键词覆盖/质量达到阈值 | warn |
| `PLAN-REQUEST` | 证据不足时提交了定向阅读请求 | — |
| `PLAN-DEEP-READ` | 证据足够后发起/完成方法级深度阅读（仅 status=ok 算成功） | warn |
| `PLAN-DECISION-READY` | 有支持/反驳且 baseline/method/data/metric 全覆盖 | warn |
| `PLAN-NO-SUPPORT` | 没有任何支持/反驳证据，也没有成功深读 | fail |
| `PLAN-RISK` | 补充后仍不足，已标注风险并采用默认值 | warn |
| `PLAN-NO-EVIDENCE` | 完全没有证据，无法形成方案 | fail |

当前已实现：`PLAN-SUFFICIENCY / PLAN-DECISION-READY / PLAN-REQUEST / PLAN-DEEP-READ / PLAN-RISK / PLAN-NO-EVIDENCE / PLAN-NO-SUPPORT / PLAN-FORMATION`；
其余方案门禁等 `protocol.json` 生成后再启用。

---

## 6. 反模式

| 反模式 | 后果 | 对策 |
|---|---|---|
| 假设不可测 | 跑完也无法判断真假 | 强制 `falsification` 字段 |
| 没有基线 | 提升无法归因 | `PLAN-BASELINE` 门禁 |
| 同时改多个因子 | 无法归因 | 一次一个主效应，交互单列 |
| 事后改方案 | 变成 HARKing | sha1 冻结 + revision 记录 |
| 只报主指标 | 掩盖副作用 | 辅助指标 + 成本/时间 |
| 用测试集调参 | 指标虚高 | 划分策略写进协议并锁定 |

---

## 7. 交给 EXP 的契约

`EXP` 只执行 `protocol.json` 里写明的 cell、种子、环境与停止规则：

- 不得自行增删实验组；
- 不得改统计口径；
- 遇到不可执行（缺数据/缺依赖）先写 `experiment/blockers.md`，由编排层决定回退到 `PLAN` 还是 `ABORTED`；
- 任何偏离写 `experiment/deviations.md`，并附原因。

---

## 8. 指标

| 指标 | 定义 | 用途 |
|---|---|---|
| 可证伪率 | 有证伪条件的假设数 / 总假设数 | 应 = 100% |
| 预算命中率 | 实际消耗 / 计划预算 | 偏离过大说明估算能力差 |
| 回退次数 | `PLAN` 被退回的次数 | 衡量方案可执行性 |
| 偏离数 | `deviations.md` 条目数 | 越少越好，且每条都要有理由 |
| 证据支撑率 | 有 `evidence_refs` 的关键决策占比 | 衡量文献有没有真正被用上 |
| 决策维度覆盖 | baseline/method/data/metric 覆盖数 | <3 说明不能支撑方案 |
| 深读成功率 | `status=ok` / 尝试深读篇数 | 衡量全文与抽取可用性 |
| 充分性分数 | `plan/evaluation.json` 的 score | 判断是否需要补证据 |
| 补充轮次 | `state.supplement_round` | 衡量初筛质量 |
