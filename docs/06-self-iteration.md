# 06 · 自迭代模块（EVOLVE）

## 1. 目标与边界

**目标**：把一次运行暴露的问题，变成**下一次运行的具体改动**，并且能证明改动有效、无效可回滚。

**不做什么**：

- **不自己实现存储**：记忆由 `MEM` 维护（见 `08-memory.md`），`EVOLVE` 只读它、并在采纳后请求写入；
- 不自动改评估口径、门禁阈值、数据集划分——这些是「裁判」，不允许运动员修改；
- 不在一次改动里混入多个变量；
- 不在没有回归验证的情况下把改动设成默认。

一句话：**只做「复盘 → 提案 → A/B → 采纳/回滚」的工程闭环，不做「自我进化」的叙事。**

---

## 2. 输入

| 来源 | 内容 |
|---|---|
| `state.json` | 阶段耗时、回退次数、失败位置 |
| `gates/*.json` | 哪些检查项 FAIL/WARN |
| `analysis/issues.jsonl` | 问题类型与分布 |
| `analysis/cases.jsonl`、`analysis/factors.jsonl` | 坏例/好例与因子分布，优先看人工确认过的因子 |
| `paper/checklist.md` | 交付前遗留问题 |
| `memory/lessons.jsonl` | 已试过的改动、结论与适用条件（避免重复提案） |
| `experiment/manifest.json` | 成本、时长、失败率 |
| `evals/tasks/` | 固定的回归任务集（见 §4.4） |
| 人工反馈（可选） | 导师/作者对产出的评价 |

---

## 3. 输出

```text
evolution/
├── retro.md            复盘：发生了什么 / 卡在哪 / 哪些是可改进的
├── proposals.jsonl     一条改动一行（字段见 schemas/proposal.schema.json）
├── experiments/        改动的 A/B 运行记录（复用 runs/ 的结构，只存摘要）
└── applied.md          已采纳改动清单 + 回滚方法
```

`proposals.jsonl` 字段：

```json
{
  "proposal_id": "p-001",
  "class": "skill | prompt | retrieval | code_template | config | workflow",
  "target": "skills/literature-review/SKILL.md#Step 2",
  "problem": "LIT 阶段 40 篇里只有 6 篇进入 synthesis，证据利用率 0.15",
  "change": "在筛选技能里加入「与 3 个子问题的匹配度打分，低于 2 分丢弃」",
  "expected_effect": "证据利用率 ≥ 0.3，且关键论断单源数不增加",
  "eval": {"tasks": ["evals/tasks/toy-mlp.yaml"], "metric": "evidence_utilization", "n": 3},
  "risk": "可能漏掉跨领域的关键证据",
  "rollback": "还原该文件到 sha1 之前版本（见 applied.md）",
  "status": "proposed | testing | adopted | rejected | rolled_back"
}
```

_EVOLVE 不直接写记忆_：采纳/拒绝的结论以 `evolution/applied.md` 为事实来源，
由编排层在同一轮末尾触发 `MEM` 写入 `lessons`（见 `08-memory.md` §5）。

---

## 4. 流程

```text
复盘（retro）→ 查记忆（是否试过）→ 选 1 个最痛的问题 → 写提案（含预期效果与回滚）
   → 在回归集上跑基线 → 应用改动 → 复跑 → 比较 → 采纳/回滚 → 记录 → 请求 MEM 写入
```

**4.1 复盘（retro）**

按「阶段 × 失败类型」统计：

| 维度 | 看什么 |
|---|---|
| 失败位置 | 哪个阶段 FAIL/WARN 最多 |
| 失败类型 | `root_cause / retryable / learnable / scientific_outcome` 的分布 |
| 因子结构 | `factor.level` 分布、`confirmatory`/`exploratory` 比例、对照覆盖率 |
| 成本结构 | LLM / 计算 / 人工各占多少 |
| 返工 | 回退次数、重跑 cell 数 |
| 交付质量 | claim 支撑率、数字可追溯率、人工复核耗时 |

结论必须落到一句可执行的话，例如「LIT 的筛选规则太宽，导致证据利用率 0.15」。

先筛 `learnable=true` 的 issue 作为提案候选；`learnable=false` 的问题只做修复/重跑，不进迭代。
因子只有在 `analysis/confirmations.md` 中被人工确认后，才能作为跨 run 提案的依据；
`exploratory` 因子可以写进 `retro.md`，但不得直接变成默认做法。

提案应引用 `factor_id` / `issue_id`，并说明与已有 `memory/lessons.jsonl` 条目的关系（避免重复提案）。

**4.2 选一个问题**

- 先在记忆里查：同类问题是否已经提过、结果如何；已试过且失败的不要原样重提（换条件可以）；
- 一次只改一处；
- 优先改「高频 + 影响交付质量」的；
- 不改「只是让输出更好看」的；
- 不改评估口径（见 §5 的红线）。

**4.3 提案**

必须写清五件事：问题、改动、预期效果、怎么测、怎么回滚。
缺任何一项的提案不进入 `testing`。

**4.4 回归验证（A/B）**

- 固定回归集：`evals/tasks/` 放 3–5 个**同族但不同实例**的任务（例如不同数据集/不同指标的同类型实验）；
- 基线：改动前的配置跑一遍，结果存 `evolution/experiments/baseline-<date>/`；
- 改动：同一批任务、同一预算、同一模型跑一遍；
- 比较：主指标（如证据利用率、claim 支撑率、返工次数）+ 成本；
- 至少 3 次重复，报中位数与范围，不报单次「最好成绩」；
- 留出集：如果条件允许，再用 1–2 个**没参与调参**的任务验证，防止过拟合到回归集。

**4.5 采纳/回滚**

| 结果 | 处置 |
|---|---|
| 主指标提升且成本不显著变差 | 采纳，写入 `applied.md`，更新默认配置 |
| 主指标不变、成本下降 | 采纳（效率改进） |
| 主指标下降 | 拒绝，保留提案与数据 |
| 结果不稳定（3 次方向不一致） | 不采纳，标注「证据不足」，可再测 |

采纳必须记录：改动的文件、sha1 前后对比、生效日期、回滚命令，并请求 `MEM` 写入一条 `lesson`/`pitfall`。

---

## 5. 红线（不允许自迭代触碰）

| 对象 | 原因 |
|---|---|
| `evals/` 的任务与判分 | 运动员不能改裁判 |
| 门禁检查项与阈值 | 否则可以把 FAIL 改没 |
| 数据划分与校验和 | 否则等于换题 |
| 统计检验与 α | 否则等于 p-hacking |
| `paper/` 与 `analysis/` 的产物 | 结论必须来自当次运行 |

需要改这些，必须走人工评审，并在论文中作为「方法变更」单独说明。

---

## 6. 门禁

| ID | 检查 | 失败级别 |
|---|---|---|
| `EVO-ONE-CHANGE` | 每个提案只改一处 | fail |
| `EVO-HYPOTHESIS` | 有预期效果与可测指标 | fail |
| `EVO-ROLLBACK` | 有明确回滚方法 | fail |
| `EVO-BASELINE` | 有改动前的基线结果 | fail |
| `EVO-REPEAT` | 至少 3 次重复 | warn |
| `EVO-HELDOUT` | 有留出集验证（或说明为何没有） | warn |
| `EVO-NO-JUDGE-EDIT` | 未修改评估口径/门禁/划分 | fail |
| `EVO-RECORD` | `applied.md` 记录完整（文件/sha1/日期/回滚） | fail |

---

## 7. 反模式

| 反模式 | 后果 | 对策 |
|---|---|---|
| 一次改五处 | 无法归因 | 一次一处 |
| 只跑一次就采纳 | 噪声当改进 | ≥3 次 + 范围 |
| 用回归集当唯一证据 | 过拟合 | 留出集 |
| 改门禁让结果通过 | 自欺 | 红线 |
| 改完不记录 | 无法回滚 | `applied.md` |
| 重复提案 | 浪费预算 | 先查 `memory/lessons.jsonl` |
| 把「输出更流畅」当质量提升 | 指标漂移 | 指标必须可计算 |

---

## 8. 指标

| 指标 | 定义 | 用途 |
|---|---|---|
| 提案采纳率 | adopted / proposed | 衡量提案质量 |
| 回归通过率 | 采纳后未回滚的提案占比 | 衡量改动稳定性 |
| 问题复现率 | 同类 FAIL 在下一轮是否再出现 | 衡量改动是否真的解决问题 |
| 单位质量成本 | 质量指标 / 总成本 | 防止「靠加钱提升」 |
| 回滚次数 | rolled_back 数量 | 过高说明评估不充分 |
| 重复提案率 | 与记忆重复的提案 / 总提案 | 衡量记忆是否真的被用上 |
