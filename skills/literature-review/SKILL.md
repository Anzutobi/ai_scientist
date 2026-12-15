---
name: literature-review
description: >-
  给定研究问题，完成结构化检索、证据抽取与 gap 分析，产出可回溯的
  evidence.jsonl、synthesis.md 与 gap.md。当任务进入 LIT 阶段，或用户要求
  查文献、做综述、找基线、确认某个方向是否已有人做过时使用。
stages: [LIT]
purposes: [search, claim_extraction]
triggers: [literature, review, search, 文献, 综述]
---

# Literature Review（文献检索）

## 概览

你的读者是 `PLAN`：它要拿你的证据决定基线、假设与风险。因此准确性优先于覆盖面，
每条证据必须能被人沿着 URL/DOI 与 locator 复核。

这不是"把搜索结果列出来"。检索式、筛选理由、矛盾证据都要留下记录。

规范文档：`../../docs/01-literature.md`（字段与门禁的权威定义）。

## 何时使用

- 进入 `LIT` 阶段；
- 用户问"这个方向有人做过吗 / 常用基线是什么 / 有没有负结果"；
- `PLAN` 退回补证据，且退回原因指向"缺基线/缺失败模式/缺数据来源"。

## 何时不用

- 只是查一篇论文的准确标题或 DOI：普通检索即可；
- 要评价某个想法值不值得做：`experiment-design` 之前的判断，不属于本技能；
- 要写 Related Work 正文：`paper-writing`。

## 能力检查

- **检索**：OpenAlex / Semantic Scholar / arXiv / PubMed 任一可用即可；
  全部不可用时停止，并明确报告"无法完成可回溯检索"，不要凭记忆写综述。
- **文件写入**：需要写 `queries.json`、`evidence.jsonl`；只读环境下降级为对话输出并标注。
- **记忆**：可读 `memory/lessons.jsonl` 里的历史检索式，但不得用它替代新检索。

## 流程

### Step 0 冻结检索简报

把问题拆成 3–6 个可检索子问题，覆盖：method / baseline / failure / SOTA / negative result。
子问题写进 `queries.json` 的 `subquestions`，后续每一步都要回答其中之一。

### Step 1 构造并执行检索

- 每个子问题至少一条检索式；至少 2 个独立数据源；
- 记录数据源、检索式、时间窗、执行时间、命中数；
- 先宽后窄：第一轮核心关键词，第二轮用第一轮出现的方法名/数据集名收窄；
- 处理篇数不超过 `budget.max_papers`，超了先筛再读。

### Step 2 去重与筛选

- DOI 优先去重；无 DOI 用 `normalize(title)+year` 指纹；
- 先看标题/摘要，再决定是否读全文；读全文必须记录理由；
- 与任务无关但高被引的论文不自动入选。

### Step 3 结构化抽取

每条证据写一行 `evidence.jsonl`，至少包含：

```text
evidence_id, source(url|doi), title, authors, year, venue,
claim, quote, locator, stance, quality, retrieved_at
```

- `claim` 一句话；`quote` 是支撑它的原文；`locator` 精确到页/节/段；
- 没有可解析 URL/DOI 的条目直接丢弃；
- 缺失元数据写 `unknown`，不得编造。

### Step 4 交叉核对与 gap

- 会进入 `synthesis` 的关键论断：≥2 个独立来源，否则标 `single_source: true`；
- 矛盾证据必须保留，并在 `synthesis.md` 写分歧点；
- `gap.md` 给出：可直接复用的方案、未解决的点、切入所需资源与风险。

## 门禁

| ID | 检查 |
|---|---|
| `LIT-SOURCES` | ≥2 个独立源，`queries.json` 完整 |
| `LIT-TRACEABLE` | 每条 evidence 有可解析 URL/DOI + `retrieved_at` |
| `LIT-QUOTE` | 每条 claim 有 quote + locator |
| `LIT-KEY-DOUBLE` | 关键论断 ≥2 源，或标注 single-source |
| `LIT-CONFLICT` | 矛盾证据有说明 |
| `LIT-GAP` | 至少 1 个可执行切入点 |
| `LIT-BUDGET` | 篇数未超上限 |

## 输出契约

```text
literature/queries.json
literature/evidence.jsonl
literature/synthesis.md
literature/gap.md
```

## 反模式

- 只读摘要就当证据（必须给 quote + locator）；
- 用综述转述代替一手文献；
- 只收集支持某方案的证据；
- 不记录检索式，导致结果不可复现；
- 无限扩检索，预算失控。

## 交接

`PLAN` 只从 `evidence.jsonl`（`quality=high` 且 `stance ∈ {supports, refutes}`）、
`synthesis.md`、`gap.md` 取信息；它引用你的证据时必须写 `evidence_refs`。
