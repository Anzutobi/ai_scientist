# 05 · 文章产出与结论模块（WRITE）

## 1. 目标与边界

**目标**：把 `LIT + PLAN + EXP + DIAG` 的产物组装成一份**可复核**的研究报告/论文草稿，
让每个数字、每条结论都能追到证据。

**不做什么**：

- 不新增实验、不新增统计（要新数据就回 `EXP`）；
- 不发明引用（引用只能来自 `literature_sources` 登记的 ID）；
- 不把探索性结果写成确认性结论；
- 不为了叙事流畅而隐藏负结果、失败 cell 与不确定性；
- 不重算统计：Writer 只展示已核验的 Dossier / AnalysisReport。

---

## 2. 接入路径

```text
reportable tree terminal
  → 冻结 WriterInputPackage（paper/writer_input.json，全部来源带 SHA-256）
  → WRITE 数值/引用/claim 门禁
  → paper.md + claims.jsonl + checklist.md
  → 可选：确定性 LaTeX 基线 + 最终稿 + 表格/图/bib/构建脚本
```

进入写作的条件：Research Tree 状态为 `FEASIBILITY_COMPLETE`、`INCONCLUSIVE` 或
`CONDITIONS_LIMITED`，且存在至少一个 `VERIFIED` 且带结果的节点。没有可核验结果时
Writer 不启动，只保留执行条件/治理记录。

`configs/feasibility_task.yaml` 的 `writing.generate_academic_paper` 默认关闭，新任务创建时
冻结该设置。打开后才生成 LaTeX、图表和构建文件。临时测试可在启动任务前设置
`SCIENTIST_GENERATE_ACADEMIC_PAPER=true`。

预算或契约错误会返回 `wait_for_human`，保留 RUN 状态，可从 WRITE 检查点重试，不会重跑实验。

---

## 3. 输入：WriterInputPackage

`WriterInputPackage` 不是"读整个运行目录"，而是明确规定：

| 字段 | 约束 |
|---|---|
| `hypothesis_refs` | 所选假设及状态 |
| `literature_sources` | `citation_ids` 是唯一允许的引用 ID |
| `experiment_dossiers` | 仅 Supervisor `VERIFIED` 的 Dossier / 报告 / 已批准 AnalysisReport |
| `research_tree` | 终态 Research Tree |
| `protocol_refs` | 运行时协议 |
| `dataset_audit_refs` | 数据审核与来源记录 |
| `decision_history_refs` | 推荐、数据来源与决策记录 |
| `claim_registry` | 冻结的 `plan/claims.v*.json` |
| `claim_evidence` | 确定性 `research/claim_evidence.json` |
| `claim_scope` | 结论适用范围 |
| `limitations` | 终止原因等已登记限制 |
| `writing_rules` | 引用、数字、探索性、负结果四条硬规则 |

写作前逐个核对：路径仍在研究根目录、非符号链接、SHA-256 与冻结值一致。
任一失配即写作门禁失败，不会用变更后的来源重写历史报告。

### 3.1 Claim Registry 联动

- Planner 用 `scientific_claims` 预登记科学主张（`C1`、`C2`…）：写明 `statement`、`metric`、
  `direction`、`required_stage`、`role` 与判定规则。`role=guardrail` 表示主结论成立
  还必须满足的护栏条件（例如精度下降不超过容忍值），其 `minimum_effect` 可以是负值。
- `compile_scientific_claims` 把这些声明编译为 Registry Claim 与 Measurement Plan；
  没有声明时仍按 `LEGACY_UNSTRUCTURED` 派生，`plan/claim_registry_summary.json`
  记录结构化/LEGACY 主张数量与比例。
- PLAN/EXP 启动时 `ensure_frozen_registry` 冻结第一版注册表；恢复运行读取同一版本。
- 协议编译通过 `registry_entry` 使用冻结主张，而不是假设草案里的自由文本。
- 每次研究结束（终态或暂停）在存在 VERIFIED 结果时写入 `research/claim_evidence.json`
  并追加历史快照，记录每个 Measurement Plan 与 Claim 的确定性状态。
- `paper/result_claims.jsonl` 由 `result_claims.py` 从冻结判定与已批准 AnalysisReport
  生成：数值、区间、p 值与 `SUPPORTED`/`CONTRADICTED` 全部来自程序，是论文定量事实的
  唯一来源；LEGACY 记录不生成结果 Claim。
- Writer 拿到 `claim_registry` 与 `claim_evidence` 后：
  - claim 的 `supports` 只能引用注册表中的 `hypothesis_id`；
  - 被判定 `CONTRADICTED` 的假设不能写成 `confirmatory`；
  - `LEGACY_UNSTRUCTURED` 的旧运行派生主张只能作历史展示，不能当作新证据。
- 旧运行没有冻结注册表或证据快照时，`WRITE-CLAIM-REGISTRY` 跳过，只做常规 claim 校验。

---

## 4. 输出

```text
paper/
├── writer_input.json   哈希绑定的只读来源索引
├── paper.md            有界研究报告草稿
├── claims.jsonl        每条结论一行，绑定证据
├── result_claims.jsonl 程序生成的确定性结果 Claim（定量事实唯一来源）
├── checklist.md        证据、数字、负结果、复现和排版门禁
├── paper.tex           由正式 Markdown 生成的编译入口（最终稿）
├── paper.template.tex  由已核验来源确定性生成的审计基线
├── refs.bib            WriterInputPackage 登记的书目信息
├── tables/             Dossier 指标、逐 seed 核验值、批准的诊断与 claim 索引
├── figures/            Supervisor 核验的逐 seed 配对图与已批准效应量 95% CI 图（PDF 和 PNG）
├── README.md
├── Makefile
└── build.ps1
```

`paper.md` 结构固定：Abstract / Introduction / Related Work / Method /
Experimental Setup / Results / Analysis / Limitations / Reproducibility / Appendix。
正文每段事实描述必须逐字包含至少一条 claim，摘要中的结果主张也必须逐字复用对应 claim。

**确定性基线**：`paper.template.tex` 始终由 `_verified_result_report` 从已核验来源重算，
不经模型改写；`paper.tex` 使用通过门禁的 `paper.md`。两者共用同一组表格与图。
模型写作失败或数值退修耗尽时，确定性报告会作为兜底文稿。

**效应量图**：`figures/*_effect_ci.*` 只绘制已批准 AnalysisReport 中登记的
`paired_delta/paired_improvement.mean` 与 95% CI；排版层不重新计算统计量，
缺少区间时跳过该图。

**模板切换**：`SCIENTIST_PAPER_TEMPLATE=ctexart|article`（默认 `ctexart`）。
切换模板只替换 preamble/documentclass，保留正文与 `tables/`、`figures/`。
未知取值会在排版前被拒绝。

**PDF 构建**：在 `paper/` 执行 `./build.ps1` 或 `make`。脚本优先使用 Tectonic，
并支持本机 XeLaTeX 和 `ctex`；用 XeLaTeX 构建含引用的论文时还需要 BibTeX。
Tectonic 首次使用时会下载文档所需的宏包和字体。

---

## 5. 流程

```text
列 claim 清单（来自核验 Dossier / AnalysisReport）
  → 逐条绑定证据 → 写 Results
  → 写 Method/Setup（对齐协议）→ 写 Intro/Related（只用证据库）
  → 写 Analysis（坏例/好例 → 因子 → 反馈）
  → 写 Limitations/Reproducibility → 数字对账 → 自检 → 门禁
```

**5.1 claim 先行**

定量结果 Claim 先由程序从冻结判定生成，LLM 只补充解释性 Claim；最终 `claims.jsonl`
是两者合并后的结果。正文里的每个结论句都必须能映射到某条 claim；不能映射的句子
要么删，要么补证据。

**5.2 数字对账**

- 实验数字只来自 VERIFIED Dossier / AnalysisReport，且必须出现在 Writer 的
  `verified_experimental_numbers` 白名单中；
- 正文、摘要、claims 三处一致，以冻结结果为准；
- 禁止把小数换算成百分比、禁止推导差值/区间/显著性/样本数/数据集规格/年份/种子；
- 文献数字只能放在明确引用文献的段落，且不能写成当前实验结果；
- 表格与确定性模板的数字一律由代码生成。

**5.3 引用**

- 只引用 `literature_sources` 中登记的 ID，正文用 `[cite:ID]`；
- Related Work 的每一句都要能落到某个证据；
- 不引用摘要里没读过的内容；不引用"二手综述"当一手证据。

**5.4 负结果与不确定性**

- 不支持的假设必须有独立说明：观察到什么、为什么不足以支持、下一步需要什么；
- 每条主结论写 `uncertainty`（样本、seed、数据集数量、外推范围）；
- 失败 cell / 偏离 / 敏感性翻转写进 Analysis 或 Appendix；
- 补充探索发现标为 `exploratory`。

**5.5 Limitations 结构化要求**

`WRITE-LIMITATIONS` 不再只检查"出现范围字样"，而是在 Limitations 章节内按维度核对：

| 维度 | 关键词示例 |
|---|---|
| 方法与设计 | method / design / ablation / 方法 / 设计 / 消融 |
| 数据与样本 | dataset / sample / 数据 / 样本 / 数据集 |
| 统计与随机性 | statistic / seed / variance / confidence / 统计 / 种子 / 方差 |
| 指标与测量构念 | metric / measure / construct / 指标 / 测量 / 构念 |
| 成本与可复现性 | cost / reproduc / budget / 成本 / 复现 / 预算 |

至少覆盖 4 类，并出现范围或未知标志（scope / range / unknown / 范围 / 未知 / 未量化）。
缺少来源的条目应明确写成未知，不得由模型补全。

**5.6 可复现性**

- 给出从零复现的最短命令序列（环境、数据校验、执行、统计）；
- 引用 `env.lock` 与 `checksums.sha256`；
- 报告实际成本与时长（LLM / 计算 / 人工分开）。

---

## 6. 门禁

| ID | 检查 | 失败级别 |
|---|---|---|
| `WRITE-CLAIM-EVIDENCE` | 每条 claim 至少 1 个证据引用 | fail |
| `WRITE-NUMBER-TRACE` | 正文/摘要/claims 的数字都来自核验结果 | fail |
| `WRITE-CITATION` | 所有引用都在 `literature_sources` 中 | fail |
| `WRITE-NO-NEW-CLAIM` | 每个事实段落都能映射到 claim | fail |
| `WRITE-LIMITATIONS` | 覆盖方法/数据/统计/测量/复现中至少四类，并有范围或未知标志 | fail |
| `WRITE-UNCERTAINTY` | 每条主结论有不确定性说明 | fail |
| `WRITE-NEGATIVE` | 负结果被如实呈现 | fail |
| `WRITE-EXPLORATORY` | 探索性结论已标注，未混入主结论 | fail |
| `WRITE-REPRO` | 有可执行的最短复现步骤 | fail |
| `WRITE-CONSISTENCY` | 摘要数字出现在正文中 | fail |
| `WRITE-CLAIM-REGISTRY` | 写作主张只引用已登记假设，且不与被反驳的假设冲突 | fail |
| `WRITE-RESULT-CLAIM-COVERAGE` | 每条程序结果 Claim 的原文都出现在正文或摘要中 | fail |
| `PAPER-LATEX-SOURCE` | `paper.tex` 有完整 document 环境并包含全部生成输入 | fail |
| `PAPER-RESULT-TABLES` | `paper/tables/` 至少包含核验指标与逐 seed 表 | fail |
| `PAPER-CITATIONS` | 引用键都能在 `refs.bib` 解析 | fail |
| `PAPER-TEMPLATE` | `paper.template.tex` 是合法确定性基线 | fail |
| `PAPER-FIGURES` | `paper/figures/` 有逐 seed 图（matplotlib 不可用则 warn） | warn |
| `PAPER-PDF` | PDF 单独构建，不阻塞交付 | not run |

---

## 7. 反模式

| 反模式 | 后果 | 对策 |
|---|---|---|
| 先写故事再找数据 | 结论先行 | claim 先行 + 证据绑定 |
| 摘要比正文乐观 | 过度概括 | 摘要关键结果逐字复用 claim |
| 引用幻觉 | 学术不端风险 | 引用只来自证据库 + 可解析校验 |
| 隐藏失败 cell | 不可复现 | Appendix 逐 run 复核表 |
| 「显著」当「重要」 | 误导 | 必须同时报效应量与区间 |
| 把探索性写成确认性 | HARKing | `claim_type` + 门禁 |
| 把 proposed 反馈写成已实施 | 夸大改动 | 只引用已确认因子 |
| 把被反驳的假设写成确认结论 | 与证据矛盾 | `WRITE-CLAIM-REGISTRY` |
| LLM 重新定义定量结论 | 与程序结果冲突 | 程序结果 Claim 为唯一来源，含实验数字的 LLM Claim 被丢弃 |

---

## 8. 交给 EVOLVE 的契约

`WRITE` 完成后，`EVOLVE` 可以读取：

- `paper/checklist.md`：哪些门禁曾经失败；
- `paper/claims.jsonl` 与 `research/claim_evidence.json`：主张与确定性判定；
- `analysis/error_analysis/analysis.json`：诊断事实；
- `state.json` 的 `history`：回退发生在哪、为什么；
- `experiment/manifest.json`：成本与时长。

`EVOLVE` **不得**直接修改 `paper/` 下的任何文件；改动落在下一轮运行的配置/skill 里。

---

## 9. 指标

| 指标 | 定义 | 用途 |
|---|---|---|
| claim 支撑率 | 有 ≥1 证据的 claim 占比 | 应 = 100% |
| 数字可追溯率 | 能在核验结果中找到的正文数字占比 | 应 = 100% |
| 引用有效率 | 可解析且在证据库中的引用占比 | 应 = 100% |
| 不确定性覆盖率 | 有 `uncertainty` 的主结论占比 | 应 = 100% |
| 负结果披露率 | 被如实写入的负结果 / 实际负结果 | 应 = 100% |
| Limitations 维度覆盖率 | 已覆盖的限制维度数 / 5 | 应 ≥ 4 |
| 复核耗时 | 人工按 Appendix 复核一遍所需时间 | 衡量可核查性 |
