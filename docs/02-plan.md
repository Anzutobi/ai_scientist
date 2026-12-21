# 02 · Plan 模块（PLAN）

> **范围说明**：本文件后半部的 `action.json` / `noop` 和单阶段 PLAN 图描述早期 legacy `run` 路线。研究者常规 `study` 工作流见本节下方当前路径和 `docs/10-first-workflow.md`。

## 1. 目标与边界

新研究选定 Idea 后，Planner 在对应候选的 `protocols/scientific-vNNN.json` 中形成科学协议和独立审查记录。
创新探索在 PLAN 阶段只验证可检验预测、证伪条件、数据隔离和预算等轻量设计，完整科学协议审查延后到 EXP 数据源冻结后；其他既有卡片/直接实验路径保留兼容入口。
协议的 `draft` 保存主张、来源、实验组或观察对象、测量、流程和分析，包括领域自定义信息。
来源可以尚未取得。Reviewer 使用精简文献摘要、当前草案和未结问题判定科学性，同时给出执行能力判断及逐项映射；只有影响可检验性或解释有效性的根本问题阻断，其余问题记为 warning 建议。
科学协议最多允许一轮修订（初稿 + 1 次增量补丁）；补丁仅包含实际改动的字段或 JSON Pointer 操作，程序确定性合并，身份和版本字段由系统填写。
EXP 的实验协议修订同样支持 `experiment_patch` 增量合并，并复用精简证据与审查上下文；科学协议审查证据由 Manager 合并摘要与全文并按引用报告缺失项。
在这个阶段完整性状态为 `PENDING_FREEZE`。平台无法实施的合理设计保留在此，门禁报告 `CAPABILITY_UNSUPPORTED`。

通过能力检查后，Planner 为登记的 ML 后端生成严格执行清单。Manager 在预留训练前核对映射、
审批版本和预算。数据准备、指标登记和 Supervisor 独立评分仍各自出具回执。
每个实际运行的 `scientific_protocol_ref` 指向科学审查记录，`protocol_binding` 绑定执行清单及其上游审批。
没有新协议版本标记的历史研究按照原先保存的运行记录恢复。

科学草案在 PLAN 等待人工意见时，可用 `study --resume 运行目录 --protocol-answers 答复.json` 提交。
答复包含 `hypothesis_id`、该版审核记录内的 `record_sha256` 和自然语言 `feedback`。
Planner 依据意见提出新版本，Reviewer 复审。已冻结的运行继续使用原版本。

### 产物与实现位置

| 产物或能力 | 职责与文件 |
|---|---|
| 研究计划与假设 | `research_plan.schema.json` 汇集候选与研究身份。`hypothesis.schema.json` 保存入选假设、ML 适配信息及科学审核引用。`plan.schema.json` 供历史 PLAN 流程读取。 |
| 科学设计 | `schemas/scientific_protocol.schema.json`、`research/scientific_protocol.py`、`research/planner.py`。计划来源与测量、实验组、流程、判据和领域信息随版本保存。 |
| 科学审查 | `research/protocol_management.py`、`schemas/protocol_issue.schema.json`、`research/human_review.py`。审核可覆盖整份设计，意见沿用稳定 ID，版本保存逐项回复与解决依据。 |
| 执行与核验 | `research/protocol_compiler.py`、`research/manager.py`、`research/experiment_procedure.py`、`research/execution.py`。严格 ML 清单用 `experiment.schema.json`，生成式 Worker 资源用 `generated_plan.schema.json`，结果核验与产物引用用 `experiment_dossier.schema.json`。 |
| 主张与测量 | `research/claims.py`、`research/claim_evidence.py`、`schemas/claim_plan.schema.json`、`schemas/claim_evidence.schema.json`。开放观测可保存自己的构念和操作化，结果状态依赖有效回执。 |
| 启动、分流与恢复 | `orchestrator.py`、`study_cli.py`、`stages/research_plan.py`、`research/innovation.py`、`schemas/innovation_discovery.schema.json`、`research/dataset_constraints.py`、`research/dataset_clarification.py`、`contracts/loader.py`。 |
| 指引和验证 | `skills/experiment-design/SKILL.md`、`skills/protocol-review/SKILL.md`、`tests/test_scientific_protocol.py`、`tests/test_research_cli.py`、`tests/test_research_intent.py`、`tests/test_dataset_clarification.py`。 |

表中 Python 模块均位于 `src/scientist_core/`，Schema 位于 `schemas/`。

**目标**：把研究问题 + 文献证据，变成一个**可证伪、可执行、预算内**的实验方案，并在执行前冻结。

**不做什么**：

- 不写代码（代码在 `EXP`）；
- 不预测结果（只写预期方向与判读阈值）；
- 不修改 `LIT` 的证据（发现证据不足就退回 `LIT`）；
- 不做「跑通即成功」的方案——没有证伪条件的方案一律打回。

**当前实现**：Research PLAN 由 Planner 依据 LIT 证据生成并校验候选，协议在 EXP 设计阶段交给 ProtocolManagement 审核。新的主流程先生成 2–4 张轻量 Idea Card（复现 1–4 张）：创新模式从 Innovation Frame 生成带 Gap 证据的卡片，评分初筛后按分数逐张展开并做最近邻检索审查，最多修订两次；优化、实验验证和复现先做卡片初审，选一张再展开为完整假设。展开候选再执行所需的新颖性、可行性与来源核验。旧版完整的 3–5 条候选假设池保留兼容恢复路径。Planner 冻结一个 Idea 和一个精确 DatasetSourceCandidate 后，PLAN 正式下载数据，通过 DA Worker 统计、Supervisor ArtifactGate 审核和 Planner 数据适用性确认。只有审核适用时才把该 Idea 标记为可调度并进入 EXP。未获得足够文献或可用数据时回退到知识综合。

PLAN 的假设生成以及后续 EXP 的实验设计、协议审稿都按任务领域动态加载通用的 `experiment-design` Skill 与匹配的领域 Skill（如 `machine-learning-experiment-design`）；Skill 提供方法与反模式判断，不替代 Schema、Protocol Compiler、Claim Registry 或 Supervisor。领域扩展只需新增 `skills/<name>/SKILL.md` 元数据与正文，执行端能力仍需单独扩展。详见总体架构文档第 24 章与 `skills/README.md`。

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
├── research_mode.json           Planner 意图分流
├── literature_enrichment.json   全文覆盖及缺项
├── literature_synthesis.json    可追溯的文献综合
├── hypothesis_pool.jsonl        初始/修订后的假设与候选池
├── innovation_discovery.json    Idea 新颖性、可行性、来源选择和恢复状态
├── dataset_sources.json         已探测候选来源与稳定 source_id
├── claims.v1.json               Planner 预登记的科学主张注册表（Claim Registry）
├── claim_registry_summary.json  结构化/LEGACY 主张覆盖率
├── recommendation.json         Planner 冻结的正式研究方向
└── research_plan.v1.json        交给 ExperimentManager 的假设快照

创新数据和审计保存在研究根目录 `resources/`、`analysis/dataset_audit/`。实验 Protocol 仍由 Manager 的 EXP 设计环节生成、审核和绑定，不在 PLAN 冒充已审批协议。
```

通过 ProtocolManagement 审核后，实验 run 保存不可变 `experiment_spec.json`、`runtime_protocol.yaml` 与版本/hash 绑定。其核心字段包括：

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
PLAN 检查 LIT 证据/全文覆盖及研究模式
   ├─ 不足：写 reading_request(mode=search, ≤ max_reading_rounds)
   │            ↓
   │       LIT 定向检索 → PLAN 重新评估
   └─ 足够：写 reading_request(mode=deep_read, ≤ max_deep_reads)
                ↓
           LIT 深度阅读（方法/基线/实验对比设计/局限）
                ↓
           Knowledge synthesis → literature-only WRITE
           Direct / Reproduction → hypothesis → EXP protocol review
           Innovation → Idea / novelty / feasibility / Top-K source probe
                    → freeze Idea + source → download / DatasetAudit
                    → Planner suitability → hypothesis / EXP
   （创新证据或可用数据不满足门禁：保留审查结果，转到知识综合）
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

**4.4 研究流程 PLAN（当前 `study`）**

研究 PLAN 保存研究模式、文献综合、候选池和正式 ResearchPlan。方案优化、普通实验验证及论文复现先生成 Idea Card，按模式初审并展开首选。创新模式从 Innovation Frame 生成卡片并评分，`InnovationDiscoveryWorkflow` 每次只展开一张合格卡片，随后执行新颖性审查、可行性评估、来源验证和数据审计。新颖性审查最多允许两次实质修订。候选失败后按初审排名继续。直接实验沿用用户已锁定的比较。实验协议由 EXP 的 Manager 和 Planner 设计，经 ProtocolManagement 审核后写入 run。恢复已有研究时复用持久化计划和相应检查点。

**4.5 当前实验假设契约**

**4.5.1 HypothesisSpec**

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

**4.5.5 结构化科学主张（scientific_claims）**

Planner 不能只写"新方法优于基线"，还要把研究要验证什么写成可编译的科学主张：

| 字段 | 含义 |
|---|---|
| `claim_id` | `C1`、`C2`…；编译为注册表时加假设前缀（如 `H1-C1`），保证全局唯一 |
| `statement` | 待验证的科学陈述 |
| `metric` / `direction` | 判定该主张的指标与改善方向 |
| `required_stage` | `PILOT` 或 `CONFIRMATION`，确认性主张只能用确认实验判定 |
| `role` | `primary` / `secondary` / `guardrail`；护栏主张必须与主主张同时成立 |
| `minimum_effect` 或 `statistical_requirement` | 预登记判定规则；护栏可写负的容忍下限 |

`claims.compile_scientific_claims` 把声明编译为 Registry Claim 与 Measurement Plan
（输入来源、配对聚合、决策规则），Manager 在 EXP 启动时用 `ensure_frozen_registry`
冻结 `plan/claims.v1.json`；协议编译只读取冻结版本。没有声明时仍按
`LEGACY_UNSTRUCTURED` 派生，并由 `plan/claim_registry_summary.json` 记录覆盖率。

护栏示例：主主张 `C1` 要求 balanced accuracy 提升 ≥ 0.02；`C2` 要求
selection stability 的退化不超过 0.05（`minimum_effect=-0.05`）。若 `C1` 支持而
`C2` 反驳，假设整体是 `CONTRADICTED`，不能只报主指标。

**4.5.6 预注册**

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
