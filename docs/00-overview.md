# 00 · 总体架构

本文定义系统的分层、数据流、状态机、门禁与预算。各模块细节见 `01`–`11`，结构化产物契约见 `schemas/`。

**当前 Research 闭环状态**：知识综合、创新选题筛查、可恢复的单活跃假设 Research Tree、Supervisor 结果核验、确定性 ErrorAnalysis、按需 DA Worker 探索、Manager Dossier/Report 和实验型证据约束 Writer 均有代码路径。跨候选切换与衍生假设先停在 `WAITING_HUMAN`，预算与组件暂停保存研究树检查点。`REVISE_EXPERIMENT` 之上增加了实验级探索层（`ExplorationPlan`），详见 `11-exploration-decision-space.md`。

---

## 1. 七条设计原则

改自 OpenScience 的 harness 设计，并按「本科毕设可维护」的规模收窄。

| 原则 | 具体含义 | 反面案例 |
|---|---|---|
| **薄编排** | 编排层只做调度、门禁、回退；科研判断留在模块内 | 每步都强制「计划-批判-复核」三连，成本翻倍但质量不变 |
| **产物即接口** | 模块只写文件，下游只读文件；不靠内存对象传递状态 | 上游把结论藏在上下文里，下游读不到就静默退化 |
| **证据可回溯** | 每个 claim 指向 evidence id / run id / 统计量 | 报告里出现「实验表明」但找不到对应 run |
| **失败可见** | 失败要分类、要留原始输出，不允许吞异常 | 重试到第 5 次成功后只记录最终结果 |
| **改动可归因** | 自迭代的每次改动都要有预期效果、评估方式、回滚点 | 一次改五处，效果说不清是哪处带来的 |
| **记忆有出处** | 记忆只作参考，必须带 run 路径与适用范围；冲突时以当前证据为准 | 把上次的结论当成这次的事实 |
| **可测量** | 任何新增机制都要能用「质量 / 成本 / 复现率」之一证明自己 | 「加了反思模块感觉更聪明」 |

---

## 2. 分层

```text
┌──────────────────────────────────────────────────────────┐
│ 入口层      CLI: study / run / inspect / resume          │
├──────────────────────────────────────────────────────────┤
│ 编排层      Orchestrator: 状态机 · 门禁 · 回退 · 预算      │
├──────────────────────────────────────────────────────────┤
│ 模块层      LIT · PLAN · EXP · DIAG · WRITE · EVOLVE      │
├──────────────────────────────────────────────────────────┤
│ 能力层      LLM 客户端（白名单）· 检索 · 沙箱执行 · 文件   │
│             · 统计 · 渲染 · 记忆 · 技能（按需加载）        │
├──────────────────────────────────────────────────────────┤
│ 记录层      run 目录 · JSONL · gate · manifest · trace     │
└──────────────────────────────────────────────────────────┘
```

编排层**不理解科研内容**：它只知道「阶段 → 产物路径 → 门禁结果 → 下一条边」。
科研语义全部下沉到模块与 `07-contracts.md` 定义的字段里。

---

## 3. 端到端数据流

```text
task.yaml ──► runs/<run_id>/
                 ├── task.yaml            输入快照（冻结，不可改）
                 ├── state.json           阶段状态机
                 ├── gates/               每阶段门禁结论
                 ├── literature/          query_plan / queries / candidates / evidence / deep_reads / gap
                 ├── plan/                innovation / candidates / recommendation / plan
                 ├── H*/runs/*/           frozen spec / protocol / resources / verified cells
                 ├── analysis/            analysis.json / dossier.json / report.md / supervisor
                 ├── paper/               writer_input / paper / claims / checklist
                 ├── memory/              scratch（本次便签，不跨 run）
                 └── evolution/           retro / proposals / applied

memory/  ← run 结束后由 MEM 写入
├── episodic.jsonl           每次 run 一条客观摘要
├── lessons.jsonl            跨 run 复用的经验/坑/片段
├── patterns/                可复制片段（可选）
└── index.json               容量与命中统计
```

关键约束：

- `task.yaml`、`protocol.json`、`plan.sha1` 一旦写入即**只读**。要改方案，必须开新的 `protocol.rev`，
  并在 `state.json` 里记录「因为什么退回」。
- 每个模块只能写自己的子目录；跨目录写入视为违约（便于权限与审计）。
- 汇总视图（如 `paper/paper.md`）不得成为唯一事实来源，原始 run 永远优先。
- 每次实验的确定性 `analysis.json`、结构化 `dossier.json` 和人工入口 `report.md` 引用 Supervisor 核验事实；原始 run 与 Gate 审计仍然保留。
- 单个假设分支终止不等于结束整项 Research。跨分支切换和派生假设需要用户批准；预算或组件暂停保留同一棵 Research Tree。

---

## 4. 阶段状态机

```text
CREATED → LIT → PLAN
                  ├─ KNOWLEDGE_SYNTHESIS → EXP/DIAG skip → WRITE → DONE
                  ├─ INNOVATION_DISCOVERY → IDEA/Novelty/Feasibility/Source
                  │                       → selected DatasetAudit → Pilot → Confirmation
                  ├─ DIRECT_EXPERIMENT / REPRODUCTION → PLAN → Protocol Review
                  └─ DATA_EXPLORATION → explicit human-input gate

每个实验 run
  ├─ Worker → Supervisor VERIFIED → ErrorAnalysis → optional approved DA Worker exploration
  │                                           → RunAssessment → ResearchDecision
  │                                           ├─ continue / revise / additional evidence
  │                                           ├─ TERMINATE_BRANCH → rerank → user-approved switch
  │                                           ├─ user-approved derived hypothesis → new branch
  │                                           └─ STOP_RESEARCH
  └─ FailureTriage → bounded same-protocol retry / component pause / budget pause / supervision block

reportable tree terminal → hashed WriterInputPackage → Writer → claim/hash/number gates → DONE
WAITING_HUMAN / BUDGET_PAUSED / COMPONENT_PAUSED → explicit decision or recovery → same Research Tree
```

补充：`PLAN` 证据不足且未超过 `max_reading_rounds` 时，编排层会回到 `LIT` 做一轮定向补充，
再重新进入 `PLAN`；证据足够后还会发起方法级深度阅读（`max_deep_reads` 篇、`max_deep_read_rounds` 轮）。
补充与深读都受剩余论文数与时间预算约束。

`state.json` 最小字段：

```json
{
  "run_id": "2026-11-24-001",
  "task_sha1": "…",
  "stage": "DIAG",
  "status": "RUNNING",
  "attempts": {"LIT": 1, "PLAN": 1, "EXP": 2, "DIAG": 1},
  "supplement_round": 0,
  "deep_read_round": 0,
  "history": [{"stage": "EXP", "event": "FAIL", "issue_ids": ["iss-003"], "at": "…"}]
}
```

`status` 取值：`RUNNING / WAITING_HUMAN / BLOCKED / DONE / ABORTED`。
`history` 只记 `issue_ids`，字段详情以 `analysis/issues.jsonl` 为准，避免两处漂移。
`WAITING_HUMAN` 只在「同一阶段连续 2 次 FAIL」或「需要花钱/下载大文件/访问受限数据」时出现。

---

## 5. 门禁（Gate）

门禁是**可执行的检查清单**，不是人工签字。格式统一：

```json
{
  "stage": "PLAN",
  "verdict": "PASS",
  "checks": [
    {"id": "PLAN-FALSIFIABLE", "ok": true,  "detail": "H1/H2 均有可观测的否证条件"},
    {"id": "PLAN-BASELINE",    "ok": true,  "detail": "基线取自 evidence:ev-014"},
    {"id": "PLAN-POWER",       "ok": false, "detail": "未给样本量依据", "severity": "warn"}
  ],
  "artifacts": ["plan/protocol.json", "plan/plan.md"],
  "frozen": {"protocol_sha1": "…"},
  "at": "2026-11-24T10:00:00Z"
}
```

- `verdict` 由 checks 推导：任意 `severity=fail` 的检查失败 → `FAIL`；只有 `warn` 失败 → `WARN`；否则 `PASS`。
- 模块只返回结构化的检查结果；编排层按预定义检查项（见各模块文档的「门禁」一节）统一生成 gate，
  防止模块自行包装通过结果或自行修改通过规则。

---

## 6. 门禁与回退

| 失败位置 | 典型原因 | 回退目标 | 上限 |
|---|---|---|---|
| `LIT` | 检索无结果 / 证据不可回溯 / 关键论断单源且无标注 | 重写检索式 | 3 轮 |
| `PLAN` | 假设不可证伪 / 无基线 / 预算超限 / 依赖缺失数据 | 回 `LIT` 补证据（≤ `max_reading_rounds`，默认 1） | 1 次 |
| `EXP` | 环境装不上 / 代码报错 / 数据校验失败 | 重跑同 cell | 2 次 |
| `EXP` | 结果与预期相反（科学负结果） | **不回退**，进入 `DIAG` | — |
| `DIAG` | 数据不完整 / 统计前提不成立 / 多重比较未校正 | 重跑受影响 cell 或标注为探索性 | 2 次 |
| `WRITE` | claim 找不到证据 / 数字与 stats 不一致 / 结论超出数据 | 回 `DIAG`，必要时回 `EXP` | 2 次 |
| `EVOLVE` | 改动未通过回归 / 同时改动无法归因 | 回滚改动，保留记录 | — |

同一阶段连续 2 次 `FAIL` → `WAITING_HUMAN`，并输出「已尝试什么、卡在哪、需要人做什么」的三行摘要。

---

## 7. 预算与终止

`task.yaml` 中声明，编排层强制执行（超限即停，不允许模块自行「再试一次」）：

```yaml
budget:
  max_wall_minutes: 240
  max_cost_usd: 5
  max_retries_per_stage: 2
  max_reading_rounds: 1
  max_deep_reads: 2
  max_deep_read_rounds: 1
  max_papers: 40
  max_experiment_cells: 24
```

终止条件（任一满足即 `ABORTED`，并写清原因）：

- 预算耗尽；
- 同一阶段连续 2 次 FAIL；
- 依赖的外部资源不可用（网络、API key、数据集授权）；
- 预注册的停止规则触发（如「前 8 个 cell 的效应量都小于阈值」）。

**科学负结果不是终止条件**，它必须走完 `DIAG → WRITE`，并在结论中如实呈现。

---

## 8. 全局失败模式

| 失败模式 | 症状 | 本框架的处置 |
|---|---|---|
| 静默换模型 | 结果与历史批次不可比 | LLM 客户端白名单硬校验，manifest 记录 model |
| 检索幻觉 | 引用了不存在的论文 | evidence 必须带可解析的 DOI/URL + 抓取时间 |
| 方案漂移 | 跑着跑着改了假设 | `protocol.json` 冻结 + sha1；改必须开 revision |
| 重试掩盖错误 | 失败 cell 被悄悄重跑到「成功」 | 每次尝试单独记录，`attempts` 计数进 gate |
| 把 bug 当发现 | 代码写错导致「显著提升」 | `DIAG` 强制区分实现错误与科学结论 |
| 过度概括 | 单次结果写成普适规律 | `limitations` + 适用范围字段，`WRITE` 门禁检查 |
| 迭代反噬 | 一次改动在回归集上变好、在新任务上变差 | 固定回归集 + 留出集 + 回滚点 |
| 记忆过时 | 上次的环境/版本已变，记忆还在推荐旧做法 | `stale` 标记 + 使用前复核 |
| 记忆污染 | 错误结论被当成参考反复复用 | 必须带出处；冲突时以当前证据为准；`deprecated` + 审计 |
| 成本失控 | 反思/辩论循环 | 预算硬上限 + 阶段串行 |

---

## 9. 已定边界与待定问题

1. **【已定】人机边界**：本框架采用半自动化：普通阶段可运行，以下情况必须人工确认：
   连续 2 次失败、付费或受限资源、协议修订、评估口径或门禁变更、最终交付。
2. **迭代的作用面**：自迭代只允许改 skill/prompt/配置，还是也允许改检索策略与统计口径？（当前：只允许改 skill/prompt/配置/检索式，不动评估口径）
3. **回归集规模**：`evals/tasks/` 放多少任务才能既控成本又说明问题？（当前：3–5 个同族任务）
4. **成本口径**：是否把检索/统计等非 LLM 成本计入总成本？（当前：分开报告，另给总计）
5. **记忆保留策略**：`lessons` 的上限与淘汰规则是否足够？（当前：≤500 条，cold → 低使用 → 最旧）
