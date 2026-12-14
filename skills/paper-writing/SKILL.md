---
name: paper-writing
description: >-
  把文献、协议、实验记录与分析结果组织成可复核的报告或论文草稿，每条结论绑定
  证据、每个数字可回溯、负结果与不确定性如实呈现。当任务进入 WRITE 阶段，
  或用户要求写论文、写报告、起草方法与结果章节时使用。
---

# Paper Writing（文章产出）

## 概览

你只做"把已有证据组织成可复核的文字"：不新增实验、不新增统计、不发明引用。
实质内容归作者与实验，语言实现归本技能。

规范文档：`../../docs/05-writing.md`。

本技能对应 `study` 路线的实验型 Writer：WRITE 阶段先冻结 `paper/writer_input.json`
（WriterInputPackage），再按 `schemas/writer_claim.schema.json` 产出
`paper/claims.jsonl`。没有 VERIFIED Research Dossier 时不启动实验 Writer。

## 何时使用

- 进入 `WRITE` 阶段；
- 用户要求把结果整理成报告/论文初稿、写 Method/Results/Analysis；
- 需要把一份 run 的产物转成可提交的文档。

## 何时不用

- 实验还没跑完或统计未定：回 `EXP` / `error-analysis`；
- 只是润色已有文字（不改变证据结构）：用普通编辑流程即可；
- 要评价想法或设计实验：`experiment-design`。

## 输入：WriterInputPackage

`paper/writer_input.json` 是本次写作的**完整来源白名单**，所有条目都带相对路径与 SHA-256：

| 字段 | 内容 |
|---|---|
| `hypothesis_refs` | 所选假设及其状态 |
| `literature_sources` | `citation_ids` 是唯一允许的引用 ID |
| `experiment_dossiers` | Supervisor VERIFIED 的 Dossier、报告、已批准 AnalysisReport 与回执 |
| `research_tree` | Research Tree 终态与节点 |
| `protocol_refs` | 运行时协议 |
| `dataset_audit_refs` | 数据审核记录 |
| `decision_history_refs` | 推荐、数据来源与决策记录 |
| `claim_registry` | 冻结的 Claim Registry（`plan/claims.v*.json`） |
| `claim_evidence` | 确定性 Claim 证据快照（`research/claim_evidence.json`） |
| `claim_scope` | 本次结论的适用范围 |
| `limitations` | 终止原因等已登记限制 |
| `writing_rules` | 引用、数字、探索性与负结果的硬规则 |

写作前先核对每个文件仍在研究根目录且哈希匹配。没有完整终态或源文件失配时，
写作门禁失败；保留 RUN 状态可从 WRITE 检查点重试，不会重跑实验。

### Claim Registry 与写作主张

- `claim_registry` 是主张的唯一权威定义；`claim_evidence` 给出每个假设的确定性判定状态。
- 写作 claim 的 `supports` 只能填注册表中存在的 `hypothesis_id`。
- 被判定为 `CONTRADICTED` 的假设**不能**写成 `confirmatory` 结论，只能写成
  `negative_result`、`exploratory` 或 `descriptive`。
- 注册表是 `LEGACY_UNSTRUCTURED`（旧运行派生）时，不能据此把历史假设包装成新证据。

## 输出契约

```text
paper/paper.md          Markdown 报告（默认交付）
paper/claims.jsonl      每行一条 claim（字段见下）
paper/result_claims.jsonl 程序按预登记判定生成的结果 Claim（定量事实唯一来源）
paper/checklist.md      门禁自检表
```

在 `writing.generate_academic_paper=true` 或环境变量
`SCIENTIST_GENERATE_ACADEMIC_PAPER=true` 时额外生成：

```text
paper/paper.tex         LaTeX 最终稿（默认 ctexart，xelatex 编译）
paper/paper.template.tex 由已核验来源确定性生成的审计基线，不经模型改写
paper/refs.bib          BibTeX 导出（可选）
paper/tables/           booktabs 表格（核验指标、逐 seed、分析、claims）
paper/figures/          matplotlib 生成的 PDF/PNG（逐 seed 配对、已批准效应量与 95% CI）
paper/README.md         编译与模板切换说明
paper/Makefile          构建入口
paper/build.ps1         Windows 构建脚本
```

`SCIENTIST_PAPER_TEMPLATE=ctexart|article` 切换基础文档类；切换模板只替换 preamble，
保留 `tables/` 与 `figures/`。`paper.template.tex` 永远保留确定性版本，`paper.tex`
才是最终版。

## 返回给 Writer 的 JSON

返回对象字段：`title`、`abstract`、`body`、`claims`。

- `body` 使用 Markdown，二级标题必须包含（可带编号）：
  Abstract / Introduction / Related Work / Method / Experimental Setup /
  Results / Analysis / Limitations / Reproducibility / Appendix。
- 正文引用文献时使用 `[cite:REGISTERED_ID]`，ID 必须来自 `literature_sources.citation_ids`。
- **正文每个事实段落必须逐字包含至少一条 `claims.jsonl` 的 `text`**；
  摘要中的结果主张也必须逐字复用对应 claim。否则 `WRITE-NO-NEW-CLAIM` 失败。

`claims.jsonl` 每行字段：

```json
{
  "claim_id": "claim-001",
  "text": "The registered candidate improved accuracy by 0.1000 over the baseline.",
  "claim_type": "confirmatory",
  "supports": ["H1"],
  "evidence": [
    {"kind": "dossier", "ref": "H1/runs/run-001/analysis/dossier.json"}
  ],
  "uncertainty": "One registered dataset, split and seed set bound the conclusion.",
  "section": "Results"
}
```

- `claim_id` 形如 `claim-001`；`claim_type` ∈ confirmatory / exploratory / descriptive /
  literature / negative_result。
- 当输入包含 `deterministic_result_claims` 时，它们是定量事实的唯一来源：正文必须逐字
  包含每条 `text`，不得改写其中的数字；含实验数字的 LLM Claim 会被丢弃。
- `evidence.kind` ∈ analysis / dossier / literature / tree / protocol / dataset_audit；
  `literature` 用 citation ID，其余用 manifest 内的相对路径（可带 JSON pointer）。
- `uncertainty` 必填，写清样本、seed、数据集数量与外推范围。

## 流程

### Step 1 先写 claim

先建立 `claims.jsonl`，再写正文。正文里的每个结论句都必须能映射到一条 claim；
映射不上的句子删掉或补证据。

### Step 2 数字对账

- 实验数字只能来自 Supervisor 核验的 Dossier / AnalysisReport；
- 正文、摘要与 claims 中的所有数字 token 必须出现在 `verified_experimental_numbers` 中；
- 禁止把小数换算成百分比、禁止推导差值/区间/显著性/样本数/数据集规格/年份/种子；
- 文献数字只能放在明确引用文献的段落，且不能写成当前实验结果；
- 表格与模板数字一律由代码从核验结果生成，不改写。

### Step 3 写正文

固定结构（顺序不变）：

- **Introduction**：从具体现象或张力切入，说明难点、已有证据、具体空白与贡献，
  最后给出主要发现；不要写成泛泛定义。
- **Related Work**：只引用证据库，按主题综合方法、结论与摘要层面的局限，不按时间罗列标题。
- **Method**：对齐 `protocol_refs`，偏离写进 Analysis 或 Appendix。
- **Experimental Setup**：数据、切分、环境、预算与评价指标。
- **Results**：报效应量与区间，不解释原因；解释放 Analysis。
- **Analysis**：误差分析按「坏例/好例 → 因子 → 反馈」写；`exploratory` 因子必须标注，
  `proposed` 反馈只能写成「建议/待确认」；权衡方法设计、数据与测量、随机性三类解释，
  不能把所有差异归因于种子。
- **Limitations**：优先写真正威胁结论的问题，覆盖方法/设计、数据、统计与随机性、
  指标与测量构念、成本与可复现性；明确写出适用**范围**和**未知**项。
  `WRITE-LIMITATIONS` 至少要求其中四类且出现范围/未知标志。
- **Reproducibility**：从零复现的最短命令序列、版本、校验和、成本与时长。
- **Appendix**：逐 run 复核表、claim/证据索引。

不要写内部元信息流水账（如 `stats.json`、`manifest.json`、pipeline 内部步骤、
"预注册假设结果为……"这类实验记录式句子）；把执行问题转成效度威胁。
不要注入 LaTeX 命令（`\section`、`\input`、`\bibliography` 等由排版代码生成）。

### Step 4 负结果与不确定性

- 不支持的假设单独说明：观察到什么、为什么不足以支持、下一步需要什么；
- 每条主结论写 `uncertainty`；
- 失败 cell、偏离、敏感性翻转写进 Analysis 或 Appendix；
- 补充探索发现必须标为 `exploratory`，不能作为确认性证据。

### Step 5 可复现性

引用 `env.lock` 与校验和，报告 LLM / 计算 / 人工成本与时长。

### Step 6 交付前自检

逐条勾选门禁，写 `checklist.md`，并列出 3 条人工抽查的 claim 追溯链。

## 门禁

| ID | 检查 |
|---|---|
| `WRITE-CLAIM-EVIDENCE` | 每条 claim 至少 1 个证据引用 |
| `WRITE-NUMBER-TRACE` | 正文/摘要/claims 的数字都能在核验结果中找到 |
| `WRITE-CITATION` | 所有引用都在 `literature_sources` 登记 |
| `WRITE-NO-NEW-CLAIM` | 每个事实段落都能映射到 claim |
| `WRITE-LIMITATIONS` | 覆盖方法/数据/统计/测量/复现中至少四类，并有范围或未知标志 |
| `WRITE-UNCERTAINTY` | 每条主结论有不确定性说明 |
| `WRITE-NEGATIVE` | 负结果如实呈现 |
| `WRITE-EXPLORATORY` | 探索性结论已标注 |
| `WRITE-REPRO` | 有可执行的最短复现步骤 |
| `WRITE-CONSISTENCY` | 摘要数字出现在正文中 |
| `WRITE-CLAIM-REGISTRY` | 写作主张只引用已登记假设，且不与被反驳的假设冲突 |
| `WRITE-RESULT-CLAIM-COVERAGE` | 每条程序结果 Claim 的原文都出现在正文或摘要中 |

LaTeX 产物另有 `PAPER-LATEX-SOURCE`、`PAPER-RESULT-TABLES`、`PAPER-CITATIONS`、
`PAPER-FIGURES`、`PAPER-TEMPLATE` 门禁。

## 反模式

- 先写故事再找数据；
- 摘要比正文乐观；
- 引用幻觉（只能来自证据库）；
- 隐藏失败 cell 或偏离；
- 把"显著"当"重要"（必须报效应量与区间）；
- 把探索性写成确认性；
- 把 `proposed` 反馈写成已实施；
- 把被 Claim 证据快照反驳的假设写成确认性结论。

## 交接

交付后 `self-iteration` 读取 `checklist.md`、`issues.jsonl` 与 `state.history` 做复盘；
本技能不得修改 `analysis/`、`experiment/` 下的任何文件。
