# 01 · 查找文献与搜索模块（LIT）

## 1. 目标与边界

**目标**：在有限预算内，找到**足以改变实验方案**的证据——可复用的方法、可对照的基线、已知的失败模式、尚未解决的 gap。

**不做什么**：

- 不写综述（综述是 `WRITE` 阶段的事，且只在需要 Related Work 时做）；
- 不追求「查全」（只追求「关键证据没漏」）；
- 不下载/解析付费全文，只用可公开访问的元数据、摘要与开放全文；
- 不替 `PLAN` 做决定，只提供带证据的候选方案与风险。

---

## 2. 输入

| 来源 | 内容 |
|---|---|
| `task.yaml` | 研究问题、领域、约束（时间/算力/数据可得性）、禁止事项 |
| `memory/lessons.jsonl` | 历史检索式与已读文献 id（按 scope 取 top-k，仅作参考） |
| `budget.max_papers` | 最多处理多少篇（默认 40） |
| 上一步产物 | 首轮为空；`PLAN` 回退时携带「缺什么证据」的说明 |

---

## 3. 输出

```text
literature/
├── query_plan.json  检索计划：query_en / keywords / subquestions / 各源查询式
├── queries.json     检索式、数据源、时间窗、执行时间、命中数；含 query_en / translation（冻结）
├── candidates.jsonl 检索到的候选文献（原始元数据 + 摘要 + relevance）
├── evidence.jsonl   一条证据一行，字段见 schemas/evidence.schema.json
├── supplement_round_N.json 定向补充的请求、命中与新增统计（可选）
├── deep_read_index.json    深度阅读结果索引（方法/实验设计）
├── deep_reads/             每篇论文的深度阅读 JSON + Markdown
├── synthesis.md     按主题聚合的要点（不是综述）；补充轮追加 Supplement round N 统计
└── gap.md           未解决问题 + 本任务可切入的点 + 风险
```

**查询计划（可选 LLM）**：LIT 在检索前先生成计划。配置了
`SCIENTIST_LLM_BASE_URL` / `SCIENTIST_LLM_MODEL` 时，由本地 LLM 把口语问题转成
专业术语、关键词、子问题和各源查询式；没有 LLM 或调用失败时退回规则
（翻译 + 去停用词），并在 `query_plan.json` 记录 `provider` 与 `error`。

计划会给出 2–4 组短查询（`openalex_queries` / `arxiv_queries`）。每个源逐条检索，
按 DOI/标题合并去重，再用 `capabilities/ranking.py` 按关键词的 IDF 加权覆盖度重排；
`candidates.jsonl` 的 `relevance` 就是排序分数，截断到 `budget.max_papers` 后再生成 evidence。

**claim 与质量**：

- 配置了 LLM 时，由 `capabilities/claim_extraction.py` 把完整摘要交给 LLM，生成一句可读的
  `claim`；`quote` 仍保留摘要原文，`locator=abstract`，模型编造的数字会被丢弃并回退首句。
- `capabilities/quality.py` 按同行评审状态分级：

| quality | 条件 |
|---|---|
| `high` | 明确同行评审（journal/conference）且有摘要 |
| `medium` | 同行评审但无摘要；或评审状态未知但 DOI + 摘要齐全 |
| `low` | 预印本/仓库版本、撤稿、元数据不足 |

DOI + 摘要不再自动等于 `high`。

**深度阅读（方法/实验设计）**：当 PLAN 判定证据数量足够、但需要方法细节时，会对
1–`max_deep_reads` 篇候选抓取全文（优先 arXiv HTML，其次 PDF/OA PDF），抽取：

- `methods` / `baselines` / `datasets` / `metrics`
- `experimental_design`：对比、消融、对照、评估协议
- `useful_methods`：可复用到新实验的方法或设计
- `limitations`

全文拿不到时标记 `status=unavailable`；LLM 失败或没有提取到 methods/experimental_design 时标记
`status=partial`；只有 `status=ok` 才算完成。目标论文失败会继续尝试其他有全文的候选；
轮次由 `max_deep_read_rounds` 限制，默认 1。

**当前实现边界**：LIT 只做检索与自动抽取，`candidates.jsonl` 是原始候选；
`evidence.jsonl` 的 `claim` 由 LLM 从摘要生成，未配置 LLM 或调用失败时回退摘要首句；
`stance=inconclusive`、`single_source=true`。尚未做关键论断的交叉核对与 gap 综合，
因此 `LIT-KEY-DOUBLE / LIT-CONFLICT / LIT-GAP` 返回 warn。

`evidence.jsonl` 的核心字段：

| 字段 | 说明 |
|---|---|
| `evidence_id` | `ev-001` 递增，全 run 唯一 |
| `source.type` | `paper / dataset / benchmark / docs / repo` |
| `source.url` / `source.doi` | 至少一个可解析；两者都没有的条目一律丢弃 |
| `title / authors / year / venue` | 元数据；缺失写 `unknown`，不得编造 |
| `claim` | 用**一句话**概括「这篇文献主张什么」 |
| `quote` | 支撑该 claim 的原文片段（摘要/正文），保留原语言 |
| `locator` | 页码 / 章节 / 段落号，便于人工复核 |
| `stance` | `supports / refutes / inconclusive`（相对本任务的关键假设） |
| `quality` | `high / medium / low`（同行评审、样本量、可复现性） |
| `retrieved_at` | 抓取时间，ISO 8601 |

---

## 4. 流程

```text
问题分解 → 构造检索式 → 多源检索 → 去重（DOI/标题指纹）
   → 相关性筛选（标题+摘要）→ 结构化抽取（claim/quote/locator）
   → 交叉核对（关键论断 ≥2 独立来源）→ gap 分析 → 门禁
```

**4.1 问题分解**

把任务拆成 3–6 个可检索的子问题，例如：

- 这个任务的标准做法是什么？（method）
- 常用的基线/数据集是什么？（baseline）
- 已知的失败模式/坑是什么？（failure）
- 近两年有没有更强的替代方案？（SOTA）
- 有没有直接相关的负结果？（negative result）

**4.2 检索源（按优先级，够用即停）**

中文问题在检索前会先翻译成英文：默认依次尝试 Google 公共端点与 MyMemory；
翻译结果和使用的 provider 记录在 `queries.json` 的 `query_en` / `translation` 字段；
翻译失败不会中断检索，只退回原查询并记录错误。可用 `SCIENTIST_TRANSLATOR=none` 关闭。

| 源 | 用途 | 备注 |
|---|---|---|
| OpenAlex / Semantic Scholar Graph API | 元数据、引用关系、开放摘要 | 首选，无需 key 或有免费额度 |
| arXiv API | 预印本（ML/物理/CS） | 注意版本与发布时间 |
| PubMed E-utilities | 生物医学 | 仅在任务领域需要时启用 |
| 本地 PDF 目录（可选） | 用户自有文献 | 只读，路径写进 queries.json |

**4.3 去重与筛选**

- DOI 优先；无 DOI 时用 `normalize(title) + year` 指纹。
- 先按标题/摘要筛，再决定是否读全文；读全文的条目必须在 `queries.json` 记录理由。
- 与任务无关但高被引的论文**不自动入选**，避免「凑数」。

**4.4 交叉核对**

- 关键论断（会进入 `PLAN` 的）必须 ≥2 个独立来源，或者显式标注 `single-source`。
- 相互矛盾的证据要同时保留，并在 `synthesis.md` 写明分歧点，**不得只留支持自己方案的那篇**。

**4.5 gap 分析**

输出三个清单：

1. 已有方案覆盖了什么（可以直接复用）；
2. 明确没人做/做得不好的点（本任务的切入点）；
3. 做这个点需要的资源与风险（数据、算力、时间）。

---

## 5. 门禁

| ID | 检查 | 失败级别 |
|---|---|---|
| `LIT-SOURCES` | 至少 2 个独立检索源，且 `queries.json` 完整 | fail |
| `LIT-TRACEABLE` | 每条 evidence 都有可解析 URL/DOI 与 `retrieved_at` | fail |
| `LIT-QUOTE` | 每条 evidence 的 `claim` 有对应 `quote` + `locator` | fail |
| `LIT-KEY-DOUBLE` | 进入 `synthesis` 的关键论断 ≥2 源，或标注 `single-source` | warn |
| `LIT-CONFLICT` | 存在矛盾证据时，`synthesis.md` 有分歧说明 | fail |
| `LIT-GAP` | `gap.md` 至少给出 1 个可执行切入点 | fail |
| `LIT-BUDGET` | 处理篇数 ≤ `max_papers` | warn |

---

## 6. 反模式

| 反模式 | 后果 | 对策 |
|---|---|---|
| 只读摘要就当证据 | 结论与原文不符 | 必须给 `quote` + `locator` |
| 「据研究表明」无出处 | 无法复核 | 无 URL/DOI 直接丢弃 |
| 综述当一手证据 | 二次转述失真 | 综述只用于找原始文献 |
| 只收集支持性证据 | 确认偏误 | `stance` 三分类 + 冲突保留 |
| 检索式不记录 | 结果不可复现 | `queries.json` 冻结 |
| 无限扩检索 | 预算爆炸 | `max_papers` + 子问题闭环即停 |

---

## 7. 交给 PLAN 的契约

`PLAN` 只允许从 `literature/` 读以下内容，不得凭空引入外部知识当作证据：

- `evidence.jsonl` 中 `quality=high` 且 `stance ∈ {supports, refutes}` 的条目（用于选基线、定假设）；
- `synthesis.md` 的方法/基线/失败模式清单；
- `gap.md` 的切入点与风险。

`PLAN` 引用的每条关键决策都要写 `evidence_refs: ["ev-003", ...]`，没有引用的决策要在 `plan.md` 标注「工程默认值」。

---

## 8. 指标

| 指标 | 定义 | 用途 |
|---|---|---|
| 可回溯率 | 有 URL/DOI 的 evidence 占比 | 底线，应 = 100% |
| 单源关键论断数 | `single-source` 标记数量 | 越少越好 |
| 检索效率 | 进入 `synthesis` 的篇数 / 检索命中数 | 衡量筛选质量 |
| 证据利用率 | 被 `PLAN` 引用的 evidence 数 / 总数 | 过低说明检索跑偏 |
| 冲突发现数 | `refutes` 与矛盾条目数 | 为 0 时要怀疑检索偏差 |
