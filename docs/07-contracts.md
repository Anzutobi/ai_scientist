# 07 · 产物契约

本文件是模块之间的「接口规范」。**改字段先改这里**，再改实现。

> 当前执行以 `schemas/*.schema.json`、`research/tree.json`、Pilot/Confirmation run 和 `paper/writer_input.json` 为准。本文下方早期 run/legacy stage 示例用于旧 `run` 入口，不代表 `study` 研究工作流的真实目录布局。

## 当前 Research 闭环主契约

- **输入快照**：`task.yaml` 冻结研究问题和初始预算。恢复时用户追加预算写入 `research/budget_amendments.json`，其中含原始 task SHA-256、CLI 用户确认值和时间，不改写 `task.yaml`。
- **ResearchMode**：PLAN 依据结构化 Planner 路由进入知识综合、创新发现、复现、直接验证或数据探索。`plan/research_mode.json` 恢复时复用。
- **InnovationDiscovery**：`plan/innovation_discovery.json` 通过 Schema 校验，合并 3–5 个 IdeaCard、NoveltyReviewRecord 版本、Feasibility、确切 DatasetSourceCandidate ID 和最终选择。每轮 `REVISE` 上限为两次；来源探测只对 Top-3 可行 Idea 进行；未被选中 Idea 不下载。
- **数据源冻结**：`plan/dataset_sources.json` 记录匿名 HTTPS HEAD 可达性、平台版本、size/hash/license 和稳定来源 ID。`resources/manifest.json` 绑定选中的具体 URL/版本/许可/hash/size。DA Worker 数据统计、ProtocolManagement approval、Supervisor ArtifactGate receipt 和 Planner 适用性状态绑定同一个数据 SHA-256。
- **Hypothesis / Experiment**：初始假设为 `H1`。派生 ID 使用 `^H[1-9][0-9]*(?:-R[1-9][0-9]*)*$`，且需 `parent_hypothesis_id`、`origin`、`derived_from`、novelty/feasibility 状态和 revision count。派生候选完整通过新颖性、可行性、预算、来源门禁并获用户批准后才追加为 `QUEUED`，父假设不被修改。
- **AnalysisReport**：`analysis/analysis.json` 在 VERIFIED run 后由确定性 ErrorAnalysis 生成。仅有单一事实、统计、证据位置及限制，不做科学路线决策。当前旧 stats/JSONL 会在 ArtifactGate 迁移兼容期间保留。
- **ExperimentDossier**：每次运行生成 `analysis/dossier.json` 与唯一人工优先 `analysis/report.md`。Dossier 区分 VERIFIED_RESULT、EXECUTION_FAILURE、POLICY_BLOCKED、ANALYSIS_UNAVAILABLE，并用路径和 SHA-256 引用 manifest、protocol、analysis、Assessment、ResearchDecision 和 DatasetAudit。Supervisor/worker 原始审计仍保留。
- **FailureRecord**：`analysis/failure_triage.py` 只按状态码/回执分类为工程、组件、数据质量、预算、策略阻断或 UNKNOWN。无 VERIFIED 指标的 run 不会生成科学 Assessment。失败类别写入 Dossier，不复制成大量日志文件。
- **RunAssessment / ResearchDecision**：RunAssessment 仅解释单个 VERIFIED run。ResearchDecision 单独提议树级动作，Manager 校验 trigger run、候选 ID、已核验 evidence/finding refs、预算、统计次数上限和 user approval，再持久化 proposed/applied/rejected/waiting 状态及 Research Tree event。
- **Research Tree**：`TERMINATE_BRANCH` 只结束当前假设并重新排序剩余候选；`STOP_RESEARCH` 才结束整项研究。跨候选切换和 `SPAWN_HYPOTHESIS` 先暂停 `WAITING_HUMAN`。预算暂停、组件暂停沿用同一 Research Tree 恢复。
- **WriterInputPackage**：可写作终态生成 `paper/writer_input.json`，manifest 只列明文献、假设、Dossier、AnalysisReport、协议、DatasetAudit 和决策树的路径/hash。Writer 校验引用 ID、来源 hash、结论数字及 `claims.jsonl`，不改写运行或分析事实。

---

## 1. 运行目录

```text
runs/<run_id>/
├── task.yaml                 输入快照（只读）
├── state.json                状态机
├── gates/                    01_lit.json … 07_memory.json
├── literature/
│   ├── query_plan.json
│   ├── queries.json
│   ├── candidates.jsonl
│   ├── evidence.jsonl
│   ├── supplement_round_N.json
│   ├── deep_read_index.json
│   ├── deep_reads/
│   ├── synthesis.md
│   └── gap.md
├── plan/
│   ├── evaluation.json
│   ├── plan.md
│   ├── action.json
│   ├── decision.json
│   ├── reading_request.json
│   ├── reading_request.round-N.json
│   ├── reading_request.deep_read-N.json
│   └── risks.md
├── experiment/
│   ├── env.lock
│   ├── manifest.json
│   ├── raw/<cell_id>.jsonl
│   ├── logs/
│   ├── artifacts/
│   ├── deviations.md
│   ├── blockers.md
│   └── checksums.sha256
├── analysis/
│   ├── report.md
│   ├── issues.jsonl
│   ├── stats.json
│   └── figures/
├── paper/
│   ├── paper.md
│   ├── claims.jsonl
│   ├── figures/
│   └── checklist.md
├── memory/
│   └── scratch.md            本次运行的便签（不参与跨 run 检索）
└── evolution/
    ├── retro.md
    ├── proposals.jsonl
    ├── experiments/
    └── applied.md
```

`run_id` 规则：`YYYY-MM-DD-NNN`（当天递增），例如 `2026-11-24-001`。
所有 id 在 run 内唯一：`ev-###`、`iss-###`、`c-###`、`p-###`、`c##`（cell）；
记忆 id `m-####` 在 `memory/` 内全局唯一。
生成与校验函数见 `src/scientist_core/contracts/ids.py`。

> 上述平铺 `experiment/` 与 `plan.md (noop)` 文件布局是早期骨架/legacy `run` 示例。当前 `study` 路线使用 `plan/research_plan.v1.json`、`research/tree.json` 与 `H*/runs/<run_id>/`。实验方案冻结在 `experiment_spec.json` 和 Supervisor `runtime_protocol.yaml`，不得把早期示例当作当前研究文件事实源。

---

## 2. 读写矩阵

| 模块 | 可读 | 只可写 |
|---|---|---|
| `LIT` | `task.yaml` | `literature/`、返回 GateResult |
| `PLAN` | `task.yaml`、`literature/` | `plan/`、返回 GateResult |
| `EXP` | `plan/` | `experiment/`、返回 GateResult |
| `DIAG` | `experiment/`、`plan/` | `analysis/`、返回 GateResult |
| `WRITE` | `literature/`、`plan/`、`experiment/`、`analysis/` | `paper/`、返回 GateResult |
| `EVOLVE` | `state.json`、`gates/`、`analysis/`、`paper/`、`experiment/`、`evals/`、`memory/` | `evolution/`、返回 GateResult |
| `MEM` | 当前 run 全部产物 + `memory/` | `memory/`、返回 GateResult（编排层落 `gates/07_memory.json`） |
| 编排层 | 全部 | `state.json`、`gates/*.json`、`gates/index.json` |

跨模块写入、或改写已冻结文件（`task.yaml`、`protocol.json`、`plan.sha1`、`raw/*`）→ 视为违约，编排层应中止并记录。
模块不得直接写 gate 文件；编排层根据模块返回的 GateResult 和预定义检查项落盘到 `gates/`。
`skills/` 与 `docs/` 对模块只读，运行中不得改写技能或规范文件。

---

## 3. 状态机与事件

`state.json`：

```json
{
  "run_id": "2026-11-24-001",
  "task_sha1": "…",
  "stage": "EXP",
  "status": "RUNNING",
  "attempts": {"LIT": 1, "PLAN": 1, "EXP": 1},
  "budget_used": {"llm_calls": 12, "tool_calls": 40, "cost_usd": 0.8, "wall_minutes": 25},
  "history": [
    {"at": "2026-11-24T09:01:00Z", "stage": "LIT", "event": "PASS", "detail": "23 evidence"},
    {"at": "2026-11-24T09:10:00Z", "stage": "PLAN", "event": "PASS", "detail": "protocol rev-1"},
    {"at": "2026-11-24T09:30:00Z", "stage": "EXP", "event": "FAIL", "issue_ids": ["iss-003"]}
  ]
}
```

允许的 `event`：`START / PASS / WARN / FAIL / ROLLBACK / RESUME / HUMAN / DONE / ABORT`。
`history` 只追加，不改写。`FAIL` 事件只记 `issue_ids`（指向 `analysis/issues.jsonl`），不复制分类字段。

---

## 4. 门禁文件

```json
{
  "stage": "EXP",
  "verdict": "WARN",
  "checks": [{"id": "EXP-COST", "ok": false, "detail": "超预算 12%", "severity": "warn"}],
  "artifacts": ["experiment/manifest.json"],
  "frozen": {"protocol_sha1": "…", "protocol_match": true},
  "at": "2026-11-24T10:00:00Z"
}
```

- `stage`：`LIT / PLAN / EXP / DIAG / WRITE / EVOLVE / MEM`
- `verdict`：`PASS / WARN / FAIL`，由 checks 推导，模块不得手填
- `checks[].severity`：`fail`（默认）或 `warn`
- `frozen`：涉及冻结对象的阶段必须给哈希

---

## 5. Schema 索引

| 文件 | 约束对象 | 关键字段 |
|---|---|---|
| `schemas/task.schema.json` | `task.yaml` 转 JSON 后 | question、constraints、budget、deliverables |
| `schemas/evidence.schema.json` | `literature/evidence.jsonl` 每行 | source、claim、quote、locator、stance、quality |
| `schemas/plan.schema.json` | `plan/protocol.json` | hypotheses[].falsification、baseline、statistics、execution |
| `schemas/run.schema.json` | `experiment/manifest.json` | harness、model、environment、cells、cost、统一失败分类 |
| `schemas/issue.schema.json` | `analysis/issues.jsonl` 每行 | root_cause、retryable、learnable、scientific_outcome、action |
| `schemas/proposal.schema.json` | `evolution/proposals.jsonl` 每行 | class、target、change、expected_effect、eval、rollback |
| `schemas/memory.schema.json` | `memory/*.jsonl` 每行 | kind、scope、provenance、outcome、status |
| `schemas/research_mode.schema.json` | ResearchMode | Knowledge / innovation / reproduction / direct experiment / exploration routing |
| `schemas/innovation_discovery.schema.json` | Idea workflow | novelty rounds、feasibility、source ID、selection 和 dataset audit state |
| `schemas/analysis_report.schema.json` | VERIFIED AnalysisReport | source hash binding、metric diagnostics、findings、limits |
| `schemas/experiment_dossier.schema.json` | Per-run Dossier | result/failure classification、analysis and decision refs |
| `schemas/failure_record.schema.json` | Deterministic FailureRecord | failure class, code, retry bound, scientific result availability |
| `schemas/research_decision.schema.json` | ResearchDecision | action, target, evidence refs, user approval and status |
| `schemas/writer_input.schema.json` | Writer input manifest | source paths and SHA-256 inventory |
| `schemas/writer_claim.schema.json` | `paper/claims.jsonl` | claim type, evidence refs and uncertainty |
| `schemas/budget_amendment.schema.json` | user-approved budget addition | frozen task SHA-256, time/API/cell increments |

其余文件（`synthesis.md`、`plan.md`、`report.md`、`paper.md`、`retro.md`）为面向人的 Markdown，
只约定章节结构，不做机器校验，但门禁会检查必需小节是否存在。

校验入口：

```bash
py -m scientist_core validate --run runs/<run_id>
```

- 只校验已存在的产物，缺失的阶段跳过；
- 逐行校验 JSONL，错误信息带行号与 JSON Pointer；
- API：`contracts.loader.validate_artifact / validate_json / validate_jsonl`；
- 非 editable 安装时，用 `SCIENTIST_SCHEMAS` 指向 `schemas/`。

---

## 6. 版本与冻结

| 对象 | 冻结方式 | 变更方式 |
|---|---|---|
| `task.yaml` | 复制进 run 目录，记 `task_sha1` | 只能开新 run |
| `protocol.json` | `plan.sha1` + gate `frozen` | 新建 `rev-N` 文件并记入 `state.history` |
| `experiment/raw/*` | 只追加，`checksums.sha256` | 不可改；补跑写新 cell 文件 |
| `analysis/stats.json` | 由脚本生成 | 重算时覆盖并保留 `stats.prev.json` |
| `paper/claims.jsonl` | 由统计结果生成 | 改 claim 必须同步改证据引用 |

---

## 7. 日志、Trace 与成本

- 每次 LLM 调用记一行 `trace.jsonl`（全局，`runs/<run_id>/trace.jsonl`）：
  `{at, stage, model, prompt_sha1, tokens_in, tokens_out, latency_ms, cost_usd, tool_calls}`；
- 每次工具调用记 `{at, stage, tool, args_sha1, exit_code, duration_ms}`；
- 成本口径：`llm_cost` 与 `compute_cost`（本地按 0 计但记录时长）分开，报告里另给总计；
- `trace.jsonl` 只追加，便于事后审计「是不是偷偷换了模型」。

---

## 8. 预算执行

编排层跟踪时间，模型客户端在请求前校验剩余时间并预留费用：

```text
if budget_used.wall_minutes > budget.max_wall_minutes: ABORT("budget:time")
if budget_used.cost_usd + est > budget.max_cost_usd: ABORT("budget:cost")
```

模块不能捕获 `BudgetExceeded` 后自行降级；只能写 `state` 并退出。

---

## 9. 人工介入点

| 触发条件 | 需要人做什么 | 记录位置 |
|---|---|---|
| 同一阶段连续 2 次 FAIL | 判断是修环境、改方案还是终止 | `state.history` + `retro.md` |
| 需要付费 API / 大文件下载 / 受限数据 | 授权或提供替代数据 | `task.yaml` 备注 + `blockers.md` |
| 协议需要修订（`protocol.rev-N`） | 确认修订理由与影响，批准新 revision | `state.history` + `deviations.md` |
| 评估口径 / 门禁阈值 / 数据划分变更（含 EVOLVE 的红线请求） | 人工评审，并记为「方法变更」 | `applied.md` 评审栏 |
| 最终交付前 | 确认结论边界 + 抽查 3 条 claim 的追溯链 | `paper/checklist.md` |

---

## 10. 指标目录（全局统一口径）

| 类别 | 指标 | 计算方式 |
|---|---|---|
| 过程 | 门禁通过率 | PASS 阶段数 / 总阶段数 |
| 过程 | 回退次数 | `state.history` 中 ROLLBACK 数 |
| 过程 | 人工介入次数 | HUMAN 事件数 |
| 文献 | 可回溯率 | 有 URL/DOI 的 evidence / 总数 |
| 文献 | 证据利用率 | 被 PLAN 引用的 evidence / 总数 |
| 方案 | 可证伪率 | 有 falsification 的假设 / 总数 |
| 实验 | 成功率 | status=ok 的 run / 期望 run |
| 实验 | 复现一致率 | 同 cell 跨 seed 结论一致的比例 |
| 分析 | 归因覆盖率 | 有 `root_cause + retryable + learnable` 的 issue / 总数 |
| 写作 | claim 支撑率 | 有证据的 claim / 总数 |
| 写作 | 数字可追溯率 | 可对账的正文数字 / 总数 |
| 迭代 | 提案采纳率 | adopted / proposed |
| 迭代 | 回归通过率 | 未回滚的 adopted / adopted |
| 记忆 | 命中率 | 被下游实际引用的记忆 / 被检索数 |
| 记忆 | 过时率 | `stale`/`deprecated` 条目占比 |
| 成本 | 单位质量成本 | 主质量指标 / 总成本（LLM+计算） |

---

## 11. 记忆库

```text
memory/
├── episodic.jsonl      每次 run 一条客观摘要
├── lessons.jsonl       跨 run 的 lesson / pitfall / pattern
├── patterns/           可复制片段（检索式、环境序列、统计脚本片段）
├── index.json          条数、容量、最近使用、命中统计
└── audit.jsonl         写入/合并/废弃审计（只追加）
```

- **写入**：run 结束后由 `MEM` 执行；`EVOLVE` 采纳的改动由 `MEM` 落成 `lesson`/`pitfall`。
- **读取**：`LIT`、`PLAN`、`EXP`、`DIAG` 开始前按 `scope` 检索 top-k（默认 5，字符预算 2000）。
- **注入**：必须带 `source_runs`、`scope` 与「非当前证据」声明（格式见 `08-memory.md` §6.2）。
- **容量**：`lessons ≤ 500`、`episodic ≤ 200`；超限按 cold → 低使用 → 最旧淘汰，保留 evidence 指针。
- **冲突**：当前证据优先；冲突条目收窄 scope 或标 `deprecated`，并写 `audit.jsonl`。
- **门禁**：`MEM-*` 独立落成 `gates/07_memory.json`，在 `06_evolve.json` 之后写入。
