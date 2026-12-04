# 04 · 误差分析模块（DIAG）

## 1. 目标与边界

**目标**：在写任何结论之前，回答六个问题：

1. 数据/执行是否有问题？（工程）
2. 观察到的是真实效应还是噪声？（统计）
3. 哪些**坏例/好例**最能说明问题？（样例）
4. 如果不成立，是哪个**因子**造成的？好例为什么没有发生？（归因）
5. 下一步能做什么具体动作、怎么验证？（可执行反馈）
6. 哪些结论是预注册的，哪些是看到结果后才提出的？（防 HARKing）

**不做什么**：

- 不重跑实验（重跑由编排层决定，`DIAG` 只指出「哪个 cell 需要重跑」）；
- 不改协议、不改代码、不改数据（协议问题回 `PLAN`，实现问题回 `EXP` 或新 revision）；
- 不写论文叙事（`05` 的事）；
- 不因为结果不符合预期就判定「实验失败」；
- **不自动采纳自己的建议**（`DIAG` 只提议，人工确认后才进入新 revision）。

### 1.1 口径：问题 / 案例 / 因子 / 反馈

四个层次各有分工，不得互相替代，也不得混用字段：

| 层次 | 中文 | 文件 / 字段 | 回答什么 | 粒度 |
|---|---|---|---|---|
| 记录 | **问题** issue | `analysis/issues.jsonl` | 哪里出了可判定的问题？（工程/统计） | 一条可判定问题 |
| 证据 | **案例** case | `analysis/cases.jsonl` | 哪条样例能证明？是坏例还是好例？ | 一条 run/seed 记录 |
| 解释 | **因子** factor | `analysis/factors.jsonl` | 为什么会这样？好例为何没发生？ | 跨案例的解释 |
| 行动 | **反馈** feedback | `factor.feedback` + `report.md` | 改什么、怎么验证、影响面多大？ | 一条提议 |

固定用词（全文、技能、论文一致）：

- **坏例**（bad case）：错误、离群、反例、假阴性/假阳性等异常样例；
- **好例**（good case）：同分布下的对照或成功样例，用来检验因子是否只在坏例上成立；
- **案例** = 坏例 + 好例的统称，是**证据**，不是结论；
- **因子** = 从一组案例中归纳出的、可检验的解释；**归因**专指「案例 → 因子」这一步；
- **反馈** = 因子对应的可执行建议；`DIAG` 只写 `proposed`/`no_action`；
- `root_cause` 是**问题级**根因；`factor.level` 复用同一枚举，不另造第二套分类；
- 不用「误差原因」「失败原因」等模糊词代替以上四层。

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

**raw 记录的兼容口径**（不同 EXP 实现的字段名可能不同）：

- 指标优先读 `metrics`，其次 `output`，最后读顶层数值；`mean_accuracy` 会归一化为
  `accuracy`，`fold_*` / `std_*` / `n_*` 不计入指标；
- `status` 缺省时由 `error` / `exit_code` 推断（有 error 或 exit_code≠0 → `error`，否则 `ok`）；
- 没有逐行 `baseline_metrics` 时，把 `params.condition/preprocessing` 含
  `raw` / `none` / `baseline` / `control` 的 cell 当作基线，按 seed 与其他 cell 配对；
  `stats.json#/comparison` 记录 `mode=within_row|between_cell` 与 `baseline_cell`；
- `examples` 缺失时只能做 run 级坏例/好例，并生成一条 `data` issue；建议 EXP 记录
  `y_true/y_pred/score` 以获得逐样本案例。

---

## 3. 输出

```text
analysis/
├── report.md            人读版：数据质量 → 描述统计 → 检验 → 敏感性
│                        → 坏例/好例 → 因子 → 反馈
├── issues.jsonl         一条问题一行（问题级），供 WRITE 与 EVOLVE 引用
├── cases.jsonl          一条案例一行（坏例/好例，证据级）
├── factors.jsonl        一条因子一行（解释级，含反馈提议）
├── confirmations.md     人工确认记录（因子 → 采纳/拒绝/改协议），由人填写
├── stats.json           所有统计量的机器可读汇总
└── figures/             图（只存可再生的脚本引用）
```

四类记录的引用方向固定：

```text
issue  ←  case（linked_issues，可选）
case   ←  factor（supports / controls）
factor ←  confirmations.md（人工确认）
factor →  PLAN revision（仅当 feedback.requires_plan_revision=true）
```

`issues.jsonl` 字段（问题级，见 `schemas/issue.schema.json`）：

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

`cases.jsonl` 字段（证据级，见 `schemas/case.schema.json`）：

```json
{
  "case_id": "case-001",
  "kind": "bad",
  "source": {"run_id": "2026-12-01-001", "cell_id": "c01", "seed": 2, "record": 37,
             "path": "experiment/raw/c01.jsonl"},
  "observation": "该 seed 的假阴性集中在阈值 0.42 附近",
  "expectation": "协议预测阈值 0.5 时 macro-F1 最高",
  "gap": "实际最优阈值比预注册阈值低 0.08",
  "selection_rule": "按 |阈值偏差| 排序取前 3 条，取第 1 条",
  "evidence": ["experiment/raw/c01.jsonl:37", "analysis/stats.json#/thresholds"],
  "linked_issues": ["iss-003"],
  "exploratory": true,
  "created_at": "2026-12-01T06:10:00Z"
}
```

`factors.jsonl` 字段（解释级，见 `schemas/factor.schema.json`）：

```json
{
  "factor_id": "fac-001",
  "statement": "类别不平衡时，固定 0.5 阈值会系统性低估少数类召回",
  "level": "analysis",
  "mechanism": "训练集少数类占比 12%，未做阈值调优时决策边界偏向多数类",
  "supports": ["case-001", "case-002"],
  "controls": ["case-004"],
  "confidence": "medium",
  "status": "exploratory",
  "evidence": ["experiment/raw/c01.jsonl:37", "analysis/stats.json#/recall_minority"],
  "falsification": "在 c02 上做阈值扫描；若最优阈值仍为 0.5，则该因子不成立",
  "feedback": {
    "action": "在 protocol 的 statistics 中增加阈值选择规则，并在新 revision 预注册",
    "target": "plan/protocol.json#/statistics",
    "verification": "新 revision 的阈值扫描曲线与坏例分布一致，且好例性能不下降",
    "expected_effect": "minority recall +0.05 以上，macro-F1 不降",
    "scope": "plan",
    "requires_plan_revision": true,
    "status": "proposed"
  },
  "human_confirmed": false,
  "created_at": "2026-12-01T06:20:00Z"
}
```

`stats.json` 至少包含：每个假设的检验名、样本量、效应量、置信区间、p 值、校正后 p 值，
以及「探索性 / 确认性」标记。

---

## 4. 流程

```text
完整性 → 描述统计 → 前提检查 → 主检验 → 效应量与CI
   → 多重比较校正 → 敏感性分析
   → 坏例/好例筛选 → 案例表 → 因子归纳 → 反馈提议 → 人工确认 → 门禁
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

**4.6 坏例/好例筛选（案例表）**

先选样例，再做解释；顺序不能反过来（否则就是先有结论再找例子）。

- **坏例**：错误分类、离群点、残差最大、假阴性/假阳性、超时/空输出、与预注册预测相反的 run；
- **好例**：同 cell 同分布下的成功 run、与坏例最接近但结果正常的 run（匹配对照）、最强基线 run；
- **抽样规则**必须可复现（阈值、排序、top-k、匹配键），写进 `selection_rule`；
- 每个案例必须能定位到 `run_id + cell_id + seed + record`，并附证据路径；
- 看到结果之后才选的案例，`exploratory=true`；
- **有坏例时**必须有对照好例；**没有失败/误分类时只记录好例，不强行制造坏例**；
  全绿运行允许 `bad=0`，门禁不会因此失败。

案例写 `analysis/cases.jsonl`，一个案例一行；同一记录可以既是某问题的证据，又是某因子的对照。

**4.7 因子归纳（归因）**

把「假设不成立」拆成可检查的分支，再从案例归纳因子：

```text
结果不支持 H1
├─ 实现问题？   → factor.level=code          → 代码审查/单元测试/小样本复算
├─ 数据问题？   → factor.level=data          → 校验和/分布/泄漏检查
├─ 统计问题？   → factor.level=analysis      → 前提/校正/样本量
├─ 条件不满足？ → factor.level=scientific    → 协议适用条件是否成立（inconclusive）
└─ 假设真的错？ → factor.level=scientific    → 记录为负结果（negative），进入 WRITE
```

每个因子必须满足：

1. 至少 1 个坏例支持（`supports`），至少 1 个好例对照（`controls`）；
2. 能解释「坏例为什么坏、好例为什么没坏」；只在坏例上成立、无法排除混杂的，`confidence` 不得为 high；
3. 有可证伪路径（`falsification`），说明下一步怎么验证/反驳；
4. 附证据路径；不能只写「可能是实现问题」；
5. 标注 `status`：

```text
confirmatory  预注册假设的检验结果 → 必须引用 hypothesis_ref（H1…）
exploratory   看到结果后才提出的因子 → 一律 exploratory
```

**没有异常时允许没有因子**：如果所有 run 都成功、没有误分类/离群/失败，`factors.jsonl`
可以为空，`DIAG-FACTORS` / `DIAG-FEEDBACK` 仍然通过；报告会写「未发现可复现异常」。

归因结论必须附证据路径；不能只写「可能是实现问题」。

**4.8 反馈（只提议，不执行）**

每个因子给一条 `feedback`（或明确 `no_action` 并写原因）：

- `action` 指向具体文件/字段/参数；
- `target` 说明改哪里；
- `verification` 说明做完之后如何判断已解决；
- `scope` 说明影响面：`experiment / data / code / environment / plan`；
- `requires_plan_revision=true` 时，必须走 `PLAN` 新 revision，不能直接改协议；
- `status` 只能是 `proposed` 或 `no_action`；**`DIAG` 不得写 `adopted`**。

人工在 `analysis/confirmations.md` 记录确认结果（采纳 / 拒绝 / 改协议），格式：

```text
| factor_id | decision | reviewer | date | linked_revision | note |
| fac-001   | adopted  | 张三     | 2026-12-02 | rev-2 | 阈值规则进入新协议 |
```

未经确认的反馈不得进入 `plan/`、`experiment/` 或代码。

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
| `DIAG-CASES` | 至少 1 个好例；有坏例时必须有对照好例；均有可复现 `selection_rule` 与证据路径 | fail |
| `DIAG-FACTORS` | 有因子时每个因子有 `supports` + `controls` + `falsification` + 证据；无异常时允许 0 因子 | fail |
| `DIAG-FEEDBACK` | 有因子时每个因子有 `proposed`/`no_action` 反馈；无异常时允许 0 反馈 | fail |
| `DIAG-NO-HARK` | 看到结果后才提出的因子标为 `exploratory`；`confirmatory` 必须引用预注册假设 | fail |
| `DIAG-HUMAN-CONFIRM` | 反馈只提议；未经 `analysis/confirmations.md` 确认不得改 `plan/`、`experiment/` 或代码 | fail |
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
| 只看坏例 | 因子无法排除混杂，过度归因 | 坏例 + 好例对照（`DIAG-CASES`） |
| 为了凑门禁制造坏例 | 把正常 run 误判为失败 | 无异常时 `bad=0`，只记好例 |
| 看到结果才编假设 | HARKing，假阳性 | `exploratory` 标注 + 预注册核对（`DIAG-NO-HARK`） |
| DIAG 直接改协议/代码 | 绕过人工确认，事后调参 | 只提议，`confirmations.md` 确认（`DIAG-HUMAN-CONFIRM`） |
| 归因写「可能」 | 无法行动 | `action`/`falsification` 必须可验证 |

---

## 7. 交给 WRITE 的契约

`WRITE` 只能使用：

- `analysis/stats.json` 的数值（不得手抄）；
- `analysis/issues.jsonl` 的问题与影响；
- `analysis/cases.jsonl` 的坏例/好例（用于误差分析小节与附录逐条复核）；
- `analysis/factors.jsonl` 的因子与反馈（用于 Discussion/Limitations；`exploratory` 必须如实标注）；
- `experiment/manifest.json` 的执行身份；
- 原始 run 的引用路径（用于附录与逐条复核表）。

`WRITE` 不得把 `exploratory` 因子写成确认性结论，也不得把 `proposed` 反馈写成已实施改动。
`WRITE` 若发现某个 claim 缺少统计支撑 → 回 `DIAG`；`DIAG` 若发现缺数据 → 回 `EXP`。

---

## 8. 指标

| 指标 | 定义 | 用途 |
|---|---|---|
| 归因覆盖率 | 有 `root_cause + retryable + learnable` 且（`scientific` 时有 `scientific_outcome`）的 issue / 总 issue | 应 = 100% |
| 可执行率 | 有可验证 action 的 issue 占比 | 应 = 100% |
| 敏感性稳定率 | 敏感性分析后结论不变的假设占比 | 衡量结论稳健性 |
| 对照覆盖率 | 至少 1 个 `controls` 的因子 / 总因子 | 应 = 100% |
| 因子解释率 | 同时有 `supports`+`controls` 且 `falsification` 可执行的因子 / 总因子 | 应 = 100% |
| HARKing 违规数 | 未经预注册却标 `confirmatory` 的因子数 | 应 = 0 |
| 反馈确认率 | 有 `confirmations.md` 记录的反馈 / 总反馈 | 人工阶段应 = 100% |
| 重跑触发率 | `needs_rerun=true` 的 issue 占比 | 过高说明上游质量差 |
| 探索性占比 | 探索性结论 / 全部结论 | 过高说明预注册不足 |

---

## 9. 实现

`src/scientist_core/stages/diag.py`（`DiagStage`）按本规范产出四层记录：

- 统计：`capabilities/statistics.py`，仅标准库（t 分布 CDF、Holm/BH、符号检验回退）；
- 输入：只读 `experiment/`、`plan/protocol.json`、`task.yaml`；
- 输出：`analysis/report.md`、`stats.json`、`issues.jsonl`、`cases.jsonl`、
  `factors.jsonl`、`confirmations.md`（已存在则不覆盖，保留人工记录）；
- 后端开关：`SCIENTIST_DIAG_BACKEND=rules`（默认）/ `stub`；
- 不重跑、不改协议、不改代码；反馈只写 `proposed`/`no_action`。

`da_worker`（`origin/da-worker`）是独立的 LLM 数据分析 worker，只有
`sample-data-summary`（CSV 行数/列名/预览）技能，不含 DIAG 统计；两者不重复。
若要把本阶段接到 da_worker 的 `SkillExecutor`，用一个 JSON stdin/stdout 脚本
调用 `DiagStage` 即可，无需重写执行器。

**LLM 辅助叙述**：`DiagStage` 可在确定性统计与因子生成之后，调用
`capabilities/llm.py` 改写因子的 `statement/mechanism/falsification` 与
`feedback.action/verification/expected_effect`。约束：

- 数值、证据路径、`status`、`confidence`、`supports/controls`、`human_confirmed`
  一律不可改；LLM 返回的越权字段会被丢弃；
- LLM 未配置或调用失败时保留确定性文本，并在 `stats.json#/narrative` 记录原因；
  不影响门禁；
- 使用与 PLAN 相同的 `SCIENTIST_LLM_BASE_URL / MODEL / API_KEY(_FILE)`。

试点演示：在 `evals/exp_pilot/` 完成 EXP 后运行 `py evals/exp_pilot/run_diag.py`，
会打印 15 项 DIAG 门禁与产物路径；Web 控制台的「分析」页直接展示同一批文件。
