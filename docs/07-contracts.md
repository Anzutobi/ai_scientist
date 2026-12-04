# 07 · 产物契约

本文件是模块之间的「接口规范」。**改字段先改这里**，再改实现。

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
│   ├── cases.jsonl
│   ├── factors.jsonl
│   ├── confirmations.md
│   ├── stats.json
│   └── figures/
├── paper/
│   ├── paper.tex
│   ├── paper.template.tex
│   ├── paper.md
│   ├── claims.jsonl
│   ├── narration.json
│   ├── refs.bib
│   ├── tables/
│   ├── figures/
│   ├── README.md
│   ├── Makefile
│   ├── build.ps1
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
所有 id 在 run 内唯一：`ev-###`、`iss-###`、`case-###`、`fac-###`、`c-###`、`p-###`、`c##`（cell）；
记忆 id `m-####` 在 `memory/` 内全局唯一。
生成与校验函数见 `src/scientist_core/contracts/ids.py`。

> `protocol.json` / `plan.sha1` 等方案生成实现后再加入；当前 PLAN 只写
> `evaluation.json`、`reading_request*`、`plan.md`（占位）、`action.json`、`decision.json`、`risks.md`。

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
`history` 只追加，不改写。`FAIL` 事件只记 `issue_ids`（指向 `analysis/issues.jsonl`）与可选的
`factor_ids`（指向 `analysis/factors.jsonl`），不复制分类字段。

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
| `schemas/case.schema.json` | `analysis/cases.jsonl` 每行 | kind（bad/good）、source、selection_rule、exploratory |
| `schemas/factor.schema.json` | `analysis/factors.jsonl` 每行 | level、supports/controls、status、falsification、feedback |
| `schemas/claim.schema.json` | `paper/claims.jsonl` 每行 | text、type、supports、evidence、uncertainty、section |
| `schemas/proposal.schema.json` | `evolution/proposals.jsonl` 每行 | class、target、change、expected_effect、eval、rollback |
| `schemas/memory.schema.json` | `memory/*.jsonl` 每行 | kind、scope、provenance、outcome、status |

其余文件（`synthesis.md`、`plan.md`、`report.md`、`confirmations.md`、`paper.md`、`retro.md`）为面向人的 Markdown，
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

编排层在**每次** LLM/工具调用前检查：

```text
if budget_used.llm_calls + 1 > budget.max_llm_calls: ABORT("budget:llm_calls")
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
| 分析 | 对照覆盖率 | 有 `controls` 的 factor / 总数 |
| 分析 | HARKing 违规数 | 未预注册却标 `confirmatory` 的 factor 数（应为 0） |
| 分析 | 反馈确认率 | 有 `confirmations.md` 记录的 feedback / 总数 |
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
