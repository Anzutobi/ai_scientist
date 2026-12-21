# 13 · WRITE 模块融合方案（AI Scientist-v3 + paper_writing 分支）

> 状态：设计稿，待确认后实施。
> 目标分支：`xrw_test`
> 参考基线：`8982092`（Web 分析/预算适配完成）
> 原则：先融合思路与安全边界，不直接 `git merge` 旧分支；保留当前研究流程的证据约束和确定性回退。

---

## 1. 背景与目标

当前 `xrw_test` 的 WRITE 已经具备很强的**证据安全边界**：

- `paper/writer_input.json`：哈希绑定的只读输入包
- 只允许使用 `VERIFIED` Dossier / AnalysisReport、已登记文献、Claim Registry
- `result_claims.jsonl` 由程序按预登记规则生成，作为实验数字的唯一来源
- `claims.jsonl` 绑定 evidence ref、uncertainty、claim type
- 一组确定性门禁（数字追溯、引用、负面结果、探索性结论、Limitations 等）
- 失败时回退到 `_verified_result_report` + `paper_artifacts.py` 的确定性报告/LaTeX

但目前写作成品质量有明显短板：

1. **写作过程是一轮大 JSON**：模型一次返回整个 `title/abstract/body/claims`，容易出现结构生硬、逐段拼接、像实验流水账。
2. **数字门禁过于刚性**：正文所有数字 token 都必须命中白名单，导致模型写作时被迫回避正常表达，甚至多次失败回退到确定性模板。
3. **LaTeX 只是 Markdown 的简单转换**：缺少 subsection、交叉引用、规范摘要/附录、图注和排版层面的打磨。
4. **缺少写作前的叙事规划**：没有显式决定“这篇论文的主论点和章节分工”，容易把研究树里的所有节点平铺进论文。
5. **缺少论文级审查/修复闭环**：现有 Supervisor 审查偏科研协议与证据，缺少针对“论文表述是否过度、结构是否清楚、图表/附录是否完整”的 paper review + repair loop。

目标：在**不削弱证据约束、不增加不可控成本、不破坏现有研究流程和 Web 展示**的前提下，把 WRITE 的成品质量提升到接近 AI Scientist-v3 的水平，并吸收 `paper_writing` 分支的分段叙述与双层回退经验。

---

## 2. 三个参考对象的盘点

### 2.1 当前 `xrw_test` WRITE

主要文件：

- `src/scientist_core/stages/research_write.py`
- `src/scientist_core/research/writer.py`
- `src/scientist_core/research/paper_artifacts.py`
- `skills/paper-writing/SKILL.md`

值得保留的部分：

- `WriterInputPackage` 的哈希绑定与来源 allowlist
- Claim Registry / `result_claims.jsonl` / `claims.jsonl` 三层结构
- 研究模式对知识模式、优化模式、验证模式的区分
- 确定性 fallback 永远可用
- 写入门禁对研究真实性的保护

需要替换或增强的部分：

- 单轮大 JSON 写作 → 先规划再分节写作 + 可验证修复
- 全量数字白名单硬拦 → `paper_data` 结构化事实 + 分节数字校验 + 修复反馈
- Markdown 简单转 LaTeX → 原生 LaTeX 模板 + 结构化渲染
- 无 paper-level review/repair → 可配置的写作审查与修复循环

### 2.2 `paper_writing` 分支

参考文件：`paper_writing:src/scientist_core/stages/write.py`、`docs/05-writing.md`、`skills/paper-writing/SKILL.md`。

它做了这些探索：

- 双层写作：确定性模板 `paper.template.tex` 永远保留，LLM 只负责润色/补写叙述。
- 分段 narrator：Abstract / Introduction / Related Work / Method / Results / Discussion / Limitations / Conclusion 逐节接受或回退。
- `narration.json` 记录哪些 section 被接受/拒绝、拒绝原因。
- 表格、图、BibTeX、构建脚本由代码生成；LLM 不拥有数字与图表。
- 安全改写：禁止内部元信息、禁止 LaTeX 注入、引用必须来自文献库、失败 section 回退模板。
- Limitations/Discussion 有较明确的写作维度要求。

局限：

- 基于旧版 `stats.json` / `analysis/` 布局，不是研究树 + `WriterInputPackage` 架构。
- narrator 是 Markdown、分段式调用，章节之间的论证一致性弱于“先有全文策略再写”。
- 没有 claim grounding、paper review、证据审计这类论文级闭环。

结论：**不直接 merge 该分支**，把“双层回退 + 分节审计 + narration 记录 + 图表代码化”移植到新 WRITE。

### 2.3 AI Scientist-v3（本地 vendor）

参考路径：`../evaluation/vendor/AI-Scientist-v3`，重点看：

- `src/agents/skills/write-paper/SKILL.md`
- `src/agents/skills/write-paper-standalone/SKILL.md`
- `src/agents/skills/review-paper/SKILL.md`
- `src/agents/skills/validate-paper/SKILL.md`
- `src/prompts/paper.md`、`paper_standalone.md`、`paper_strategy.md`、`paper_review/`
- `src/orchestrator/paper_step.py`、`paper_review.py`、`paper_evidence_audit.py`、`paper_finalize.py`
- `src/orchestrator/paper_data.py`

它写得好的核心不是“模型更强”，而是**流程设计**：

1. **先整理唯一事实源 `paper_data.json`**：所有指标、对比、消融、来源 id 先由代码汇总。
2. **先做 framing / strategy**：选一个有证据支撑的中心论点，而不是把搜索历史按时间顺序写成日记。
3. **强调 standalone paper**：把相关方法组织成少量 method families，只讲服务中心论点的 baseline / proposed / ablation；明确禁止 chronology 标题和 pipeline 内部术语。
4. **原生 LaTeX 产出**：直接按 venue 模板写 `paper.tex`，附带 `claims_grounding.json`、`figure_manifest.json`。
5. **强校验器**：章节完整性、citation 解析、claim→source grounding、图清单与可读性预算、LaTeX 编译与渲染后检查、Supplementary Information 检查。
6. **验证驱动修复**：把 `validation_feedback.json` / 证据审计反馈送回 writer，最多修复 N 轮；失败可回退。
7. **论文级 review**：独立 reviewer 只输出结构化意见（不改稿），并且明确要求“不要要求新实验，只能基于已有证据改稿”。
8. **证据审计**：检查可见主张是否真的被 `paper_data` / 引用 / 来源支持，而不是只检查格式。

不适合直接照搬的部分：

- campaign / variant / final_evaluation 等具体目录与字段假设
- Docker 容器化执行、OpenAI 外部 review 依赖
- `generate-concept-figure` 概念图生成链路（引入额外模型/成本，暂不纳入第一期）
- shell 驱动、大量 PowerShell 不友好的脚本
- 依赖联网抓取参考文献的流程

---

## 3. 融合后的总体设计

### 3.1 一句话方案

> 以当前 `WriterInputPackage` 为冻结输入端，生成结构化 `paper_data.json`；先产出可审计的 `paper_strategy.json`（中心论点和章节计划），再由 LLM 按模板写出原生 LaTeX 初稿；代码负责数字/表格/图/引用/claims grounding 的确定性检查和回退；校验器发现问题后带反馈修复，最后通过论文级 review/审计与编译检查。

### 3.2 目标流程

```text
Frozen WriterInputPackage + verified sources (hash bound)
        │
        ▼
[1] build_paper_data()
    paper/paper_data.json
    - verified dossiers / metrics / result_claims
    - claim registry status
    - hypothesis / negative / exploratory facts
    - approved analysis findings / cases / factors
    - literature citations + bib provenance
    - deterministic tables / figure source data
        │
        ▼
[2] plan_paper_strategy()  (可配置；无 LLM 时使用确定性模板策略)
    paper/paper_strategy.json
    - 中心论点 thesis
    - 范围与禁止夸大边界
    - method families / section plan
    - 每个 section 应覆盖的 claim_ids / figure / table
    - 负面/探索性结果在文中的角色
        │
        ▼
[3] draft_paper()  (LLM，原生 LaTeX)
    paper/paper.tex
    paper/claims_grounding.json
    paper/figure_plan.json / figure_manifest.json
    + 同步生成 paper/paper.md 可读视图（兼容现有检查与 Web）
        │
        ▼
[4] deterministic validation + repair loop
    - structure / template / citation / claim grounding
    - number grounding against paper_data
    - registry status (CONTRADICTED 不得写成 confirmatory)
    - result_claims 覆盖
    - figure manifest / readability
    - no pipeline leakage / no chronology diary
    - LaTeX compile (可选但推荐)
      │ fail
      ├──▶ validation_feedback.json → 让 writer 修复（最多 N 轮）
      │
      ▼ pass
[5] optional paper review + evidence audit  (独立只读角色，不新增实验)
      │ request changes
      └──▶ 回到 [3] 精准修复，再重新校验
        │
        ▼
[6] finalize
    paper/paper.tex / paper.pdf
    paper/paper.md / claims.jsonl / result_claims.jsonl
    paper/claims_grounding.json / refs.bib / references_provenance.json
    paper/tables/ / figures/ / figure_manifest.json
    paper/validation_report.json / review.json / narration.json
    paper/checklist.md / README.md / build files
    + 确定性回退 paper.template.tex 始终保留
```

### 3.3 与现有 WRITE 的兼容策略

- **默认开启新模式，但保留完整旧路径**：
  - `writer_engine`: `legacy`（旧逻辑）/ `research_v3`（新融合）
  - 第一阶段可以先用配置/env 开关验证；稳定后默认 `research_v3`
  - 新模式下任何关键失败（LLM 不可用、门禁失败、LaTeX 无法构成）都回退到现有确定性报告与 `paper.template.tex`，不能把整个 run 卡成 FAIL
- `writer_input.json` 继续是唯一冻结输入，哈希校验逻辑不变；`paper_data.json` 只能由它和已核验来源派生。
- `claims.jsonl` 的 schema 和研究门禁继续保留；新增 `claims_grounding.json` 作为论文可见主张到 `paper_data` source id 的映射，不替代原 claims。
- `paper.md` 继续产出，作为可读视图/兼容 Web 和现有测试；最终排版以 `paper.tex` 为准。
- `stages/research_write.py` 的返回 artifacts 增加新产物，但已有 artifact 名称不变。

---

## 4. 关键数据结构设计

### 4.1 `paper/paper_data.json`（唯一事实数据包）

只允许由已验证输入生成，建议结构：

```json
{
  "schema_version": 1,
  "research_id": "...",
  "writer_input_sha256": "...",
  "research_question": "...",
  "selected_hypothesis_id": "H1",
  "hypotheses": [
    {"hypothesis_id": "H1", "status": "INCONCLUSIVE", "text": "...", "claim_refs": ["C1"]}
  ],
  "verified_experiments": [
    {
      "run_id": "...",
      "experiment_id": "EXP002-H1",
      "experiment_kind": "CONFIRMATION",
      "metrics": {
        "macro_f1": {
          "baseline_mean": 0.6525,
          "candidate_mean": 0.9171,
          "paired_delta": 0.2646,
          "ci95": [0.1934, 0.3358],
          "p_adjusted": 0.0002,
          "source_ids": ["dossier:...", "result_claim:..."]
        }
      }
    }
  ],
  "result_claims": [
    {
      "claim_id": "result-001",
      "text": "...",
      "claim_type": "confirmatory|negative_result|exploratory|descriptive",
      "source_ids": ["..."],
      "display_numbers": ["0.9171", "0.6525"]
    }
  ],
  "claim_registry": {"H1-C1": "SUPPORTED", "H1-C2": "INCONCLUSIVE"},
  "approved_analysis": {
    "findings": [],
    "cases": [],
    "factors": [],
    "limitations": []
  },
  "literature": [
    {"citation_id": "ev-001", "bib_key": "TextGTL2024", "source_ids": ["literature:..."]}
  ],
  "provenance": {
    "writer_input": "paper/writer_input.json",
    "source_hashes": {}
  }
}
```

要求：

- 所有数字预先格式化为稳定字符串（避免不同模型舍入不一致）。
- 每个数字条目必须带 `source_ids`，便于 validator 做“数字→来源”的反查。
- `UNVERIFIED` / 只有 proposed 的 factor / 未确认反馈不得进入 `verified_experiments` 或事实主张。
- 与 `result_claims.jsonl` 保持同一内容，必要时由 `result_claims` 生成后回填 source_ids。

### 4.2 `paper/paper_strategy.json`（先定叙事，再动笔）

由一次轻量 LLM 调用或确定性规则生成（论文很短/预算紧时可关闭 LLM）：

```json
{
  "schema_version": 1,
  "thesis": "one defensible central claim supported by verified evidence",
  "thesis_status": "supported|negative|inconclusive",
  "audience": "general ML / domain reader",
  "method_families": [
    {"name": "Baseline", "role": "baseline", "evidence_ids": ["..."]},
    {"name": "Candidate", "role": "candidate", "evidence_ids": ["..."]}
  ],
  "narrative_scope": {
    "include": ["..."],
    "exclude": ["..."],
    "negative_results_policy": "must disclose..."
  },
  "section_plan": [
    {"section": "Abstract", "goal": "...", "must_use_claim_ids": ["result-001"]},
    {"section": "Introduction", "goal": "...", "must_use_claim_ids": []},
    {"section": "Results", "goal": "...", "must_use_claim_ids": ["result-001", "result-002"]}
  ],
  "figure_plan": [],
  "table_plan": []
}
```

约束：

- 只能使用 `paper_data.json` 中的 thesis / evidence id，不得引入新事实。
- 中心论点必须与 `result_claims` / hypothesis status 相容；当研究结论是 `INCONCLUSIVE` 或 `CONTRADICTED` 时，策略必须是 negative / inconclusive paper，而不是勉强包装成正结果。
- 允许选择“围绕最有证据的主线组织”，但不能隐藏已被验证的关键矛盾或负面结果；负面/探索性内容可以放在 Results 子节、Discussion 或 Appendix，但必须有明确角色。

### 4.3 `paper/claims_grounding.json`

沿用 v3 思路，但 source id 指向本项目的 `paper_data`：

```json
{
  "claims": [
    {
      "claim_id": "paper-claim-001",
      "claim": "The masked-label candidate improved macro-F1 over the baseline in the confirmation phase.",
      "source_ids": ["result-001", "experiment:EXP002-H1"],
      "claim_type": "confirmatory",
      "section": "Results",
      "citation_keys": []
    }
  ]
}
```

校验：

- 每个 `source_ids` 必须存在于 `paper_data.json`。
- `claim_type` 与 Claim Registry 状态一致；`CONTRADICTED` 不能标 `confirmatory`。
- 正文中每个定量/对比/因果性声称都能追踪到一条 grounding claim（validator 至少检查包含关键数字/指标名的句子和摘要中的结果句）。
- 摘要中的结果主张必须能在 `result_claims` 找到对应项。

---

## 5. 写作 Prompt / Skill 融合

### 5.1 新增/重写 `skills/paper-writing/SKILL.md`

把三类内容合到一起：

1. 当前 `xrw_test` 的科研证据规则（Claim Registry、VERIFIED 来源、负面/探索性、Limitations 五维、引用 allowlist）。
2. v3 standalone 的论文叙事规则：
   - 论文是围绕一个可辩护中心论点的 standalone study，不是实验搜索日记。
   - 不按 `first we tried X, then Y`、`iteration/stage/round/EXP001` 组织可见正文。
   - 相关方法归并成少量 method families，只保留支撑中心论点的 baseline / candidate / ablation。
   - Introduction 从问题/张力切入并以贡献和主要发现收束；Related Work 按主题综合而不是列标题；Discussion 权衡多种解释；Limitations 写真正威胁结论的方面。
   - 可见正文不得出现 `stats.json`、`worker_01`、`pipeline`、`run_id` 等内部元信息。
   - Supplementary Information/Appendix 是必有部分，承载复现细节、补充表图、完整统计与限制。
3. `paper_writing` 分支的叙述安全规则：
   - 数字/表格/图由确定性数据渲染或从 `paper_data` 引用，不自行计算或换算。
   - 每个 section 独立检查；失败可回退确定性模板段。
   - `narration.json` 记录各 section 的生成/接受/修复/回退情况。

### 5.2 Prompt 组成

建议拆成三个互不混淆的角色：

| 角色 | 输入 | 输出 | 能不能改数字 |
|---|---|---|---|
| Strategy writer | `paper_data.json` + 研究问题/状态 | `paper_strategy.json` | 不能 |
| Paper writer | `paper_data.json` + `paper_strategy.json` + 模板 + skill | `paper.tex`、`claims_grounding.json`、`figure_manifest.json` | 只能逐字复用 `paper_data` 中已登记数值 |
| Paper reviewer / auditor | 稿件 + `paper_data` + `claims_grounding` + validation | 只读 JSON 反馈 | 不能改稿、不能要求新实验 |

写作输出建议不再要求单轮返回庞大 JSON，而是：

1. 先返回策略（小 JSON）。
2. Paper writer 直接输出受控 LaTeX 文件内容（一次或按 section 分块），同时输出结构化元数据（title/section/claim_ids）。工程上可以分节调用，降低单次响应长度和 JSON 破损概率；每节生成后立即做轻量 schema/引用/数字检查，最后再整篇校验。
3. 所有工具调用和 token 成本计入现有 `ResearchChat` 预算账本；修复轮数有硬上限。

---

## 6. 数字、引用与证据校验的调整

这是融合中最需要谨慎的部分。

### 6.1 保留的硬规则

- 所有实验数字的唯一事实来源仍是 `result_claims.jsonl` / `paper_data.json`。
- 只允许引用 `writer_input.json` 登记的文献 citation id / bib key。
- `WRITE-NUMBER-TRACE`、`WRITE-CLAIM-REGISTRY`、`WRITE-NO-NEW-CLAIM` 等核心语义保留。
- 确定性 `paper.template.tex` / fallback 永远可生成，且不依赖 LLM。

### 6.2 改进方式：从“全文数字白名单”改为“事实主张 grounding”

当前问题不是白名单本身，而是把叙述性文字里的所有数字（年份、百分比表述、指标数量等）都按实验数字拦截，导致正常学术表达被迫绕路。建议拆开检查：

1. **事实数字层**：`result_claims`、Result 表格、图、摘要中的实验结果必须逐字来自 `paper_data` 的 `display_numbers`；未经登记的新实验数字直接 fail。
2. **上下文数字层**：文献年份、样本规模说明、方法名中的数字，必须来自 `paper_data` 的 `context_numbers` 或来源文件（如 protocol 中登记的预算/数据集规模），并在 `claims_grounding.json` 中有来源；不能推导出新结论。
3. **禁止换算**：仍禁止模型自行把小数转百分比、做差值、重算 CI；只能使用 `paper_data` 里已经格式化好的值。
4. **失败反馈可修复**：把未通过项写成 `validation_feedback.json`（错误类型 + 具体句子 + 允许值/允许 source_ids），送回 writer 修复 1–2 轮，而不是立刻回退确定性报告。

### 6.3 引用与 LaTeX 安全

- 只接受模板允许的 LaTeX 命令白名单（section/subsection/paragraph、列表、表格/图 include、`\cite`、公式等），拒绝 `\input`、`\write18`、任意文件读取等注入。
- 引用键必须能在 `refs.bib` 解析；BibTeX 与 provenance 保持同步。
- 可见文本中禁止内部元词：`stats.json`、`experiment/runs`、`run_id`、`worker_`、`pipeline` 等。
- 图中文字、caption、附录同样参与校验。

---

## 7. 图表与排版

### 7.1 确定性图表

- 表格与图继续由代码从 `paper_data` 生成，保留现有 `tables/`、`figures/` 产物；LLM 只负责在正文中引用和解释。
- 新增强制 `figure_manifest.json`（借鉴 v3）：
  - `figure_id` / 文件路径 / 来源 source_ids
  - generator（`matplotlib` / `deterministic` / 后续可选 `concept`）
  - 数据来源文件 / 生成脚本路径
  - placement / 建议宽度 / 可读性元数据
- 可读性预算先做最小版：限制每个图的面板数、系列数、类别数与最小字号；校验不通过给 warn 或让 writer 改引用方式，不阻塞基本论文产物。
- 图表必须与正文数字一致；caption 不得引入正文没有的来源之外的结论。

### 7.2 输出格式与模板

- 原生 `paper.tex` 成为核心产物；`paper.md` 继续生成（由同一结构化内容导出可读版本），保证现有测试、Web 文件浏览和旧 Reader 兼容。
- 模板配置：
  - `ctexart`：中文课程/学位/报告排版，默认沿用
  - `article`：英文通用
  - `iclr` / `acl` 等：作为后续可选模板，遵守许可证，不直接拷贝未许可样式文件进仓库
- 仍保留 `paper.template.tex` 作为确定性基线。
- 编译检查：
  - 优先探测本机 `xelatex`/`tectonic`；不可用时记录 warn 而不是让离线环境失败。
  - 有编译器时执行结构检查 + 编译 + 必要渲染检查（例如缺少引用、空 Appendix、模板占位符残留）。

---

## 8. Paper-level Review / Repair 闭环

参考 v3 `review-paper` + `evidence_audit`，但适配本项目：

### 8.1 内部校验修复（默认开启，成本可控）

触发：第 [4] 步确定性校验失败。

- 输出 `paper/validation_feedback.json`：
  - `hard_errors`: 结构缺失、未注册引用、未 grounding 的数字、claim 状态冲突、LaTeX 注入
  - `soft_warnings`: 可读性、缺少图注、风格建议
- Writer 只修复稿件，不新增实验、不新增分析、不修改 `paper_data`。
- 默认最多 2 轮；仍失败则：
  - 若只是软问题：保留当前稿件并记录 warn
  - 若是硬错误：回退确定性 `_verified_result_report` + `paper.template.tex`，并把失败写进 `checklist.md` / `validation_report.json`

### 8.2 Paper Reviewer（可选，默认 0 轮）

- 独立角色，只输出 `paper/review.json`：
  - `status`: pass / revise
  - `major_comments`: 最多 4 条，必须带 artifact-backed evidence 和具体 requested_change
  - `minor_comments`
- 不允许要求新实验/新 rerun；只能要求收窄、删除、补充 caveat、改结构/表达/图表说明。
- `review_rounds` 由配置控制（例如 0 或 1）。如果开启，review 后回到 writer 修复，再重新校验。

### 8.3 Evidence Audit（可选）

- 检查可见正文/摘要/附录/图表文字是否超出 `claims_grounding` 和 `paper_data` 支持范围。
- 输出 `paper_evidence_audit.json`，带 `verdict`、`findings`、输入文件 hash，保证审计结果与当前稿件版本绑定。
- 任何最终展示都明确哪些检查是通过、哪些是 warn/跳过（无编译器、未启用 reviewer）。

---

## 9. 配置与成本控制

建议在任务 `writing` 配置或环境变量中暴露：

```yaml
writing:
  generate_academic_paper: true
  writer_engine: research_v3        # legacy | research_v3
  paper_profile: standalone        # standalone | detailed
  paper_format: ctexart            # ctexart | article | iclr
  writer_strategy: true            # 是否先做 paper_strategy
  writer_max_repair_rounds: 2      # 内部校验修复轮数
  writer_review_rounds: 0          # paper reviewer 轮数
  writer_evidence_audit: false     # 是否启用只读证据审计
  writer_sectioned: true           # 是否分节生成
```

对应环境变量可作为临时覆盖（例如 `SCIENTIST_WRITER_ENGINE`、`SCIENTIST_PAPER_FORMAT`、`SCIENTIST_WRITER_REVIEW_ROUNDS`），遵循现有运行时配置机制。

成本约束：

- 所有写作/策略/审查/修复调用继续走 `ResearchChat`，计入 `research/llm_budget.json`
- 单次论文生成有最大调用次数/token 预算；耗尽按现有 `BudgetExhausted` 处理，不无限重试
- 默认 `writer_review_rounds=0`、`writer_evidence_audit=false`，先把主流程质量做好；需要更高保证时再打开
- 校验和表格/图生成完全本地确定性，不消耗模型调用

---

## 10. 对现有代码的改动映射（明天实施顺序）

### 阶段 A：数据结构与确定性地基（先做，低风险）

- 新增 `src/scientist_core/research/paper_data.py`
  - 从 `WriterInputPackage` + verified sources 构建 `paper/paper_data.json`
  - 输出稳定格式的显示数字、source ids、claim registry、文献 provenance
  - 加 sha256 绑定，单元测试覆盖哈希/来源限制
- 扩展 `src/scientist_core/research/writer.py`
  - `write_research_report` 增加 `engine` 参数或拆出 `write_research_report_v3`
  - 保留 `build_writer_input`、`result_claims`、`_verified_result_report` 完全兼容
- 新增 `src/scientist_core/research/paper_strategy.py`
  - deterministic strategy + LLM strategy（可选）
  - strategy 校验只能引用 paper_data ids

### 阶段 B：写作器与校验器

- 新增 `src/scientist_core/research/paper_writer.py`
  - Strategy prompt / Paper writer prompt
  - 原生 LaTeX 模板与受控命令校验
  - 分节生成；每节失败回退到该节的确定性文本
  - 输出 `paper.tex`、`paper.md`（同步导出）、`claims_grounding.json`、`narration.json`
- 新增 `src/scientist_core/research/paper_validator.py`
  - 结构、引用/BibTeX、claim grounding、数字 grounding、registry 状态、内部术语、LaTeX 安全、图表 manifest
  - 产出 `paper/validation_report.json`、`validation_feedback.json`
- 新增 `src/scientist_core/research/paper_review.py`
  - 可选 review + evidence audit，只读反馈
- 更新 `src/scientist_core/research/paper_artifacts.py`
  - 确定性表格/图/构建文件保留
  - 不再强行用简单 Markdown→LaTeX 覆盖 `paper.tex`，而是消费新 `paper.tex` 并补齐确定性附录/资源
  - 继续生成 `paper.template.tex` 作为回退基线
- 更新 `src/scientist_core/stages/research_write.py`
  - 按 `writer_engine` 选择新/旧路径
  - 新路径失败时捕获并回退确定性报告
  - artifacts/check 列表补充新产物与检查项
- 更新 `skills/paper-writing/SKILL.md`
- 新增 `src/scientist_core/research/paper_templates/` 或 `assets/paper_templates/`（ctexart/article 模板）

### 阶段 C：测试与离线评估

- 单测：
  - `paper_data` 只包含 verified 来源；provenance/hash 稳定
  - strategy 禁止使用未验证 id
  - 数字 grounding：合法数字通过、换算/新数字/未注册引用 fail
  - `CONTRADICTED`/`INCONCLUSIVE` 不能被写成 confirmatory
  - 分节失败时单节/整篇回退
  - `writer_review_rounds` 有限、超预算回退
  - `paper_artifacts` 兼容现有 `tests/test_research_writer.py`
- 用已完成的 `runs/2026-12-21-001` 做离线 WRITE 重生成评估（不重跑 PLAN/EXP）：
  - 检查中心论点、写作连贯性、所有数字与 claims 一致、Limitations 是否覆盖、表格/图/引用可编译
  - 至少用一组模型做对照（如 `gpt-6.1-sol` 与 `gpt-5.6-luna`），记录 token/费用、修复轮数、通过率
- 回归：`tests/test_web.py`、`tests/test_research_writer.py`、`tests/test_research_cli.py`，不宣称全量通过除非实际跑完

---

## 11. 预期产物布局

```text
paper/
├── writer_input.json              # 原样保留：哈希冻结输入
├── paper_data.json                # 新增：论文唯一事实数据包
├── paper_strategy.json            # 新增：中心论点/章节计划
├── paper.tex                      # 最终原生 LaTeX
├── paper.pdf                      # 可选：本机编译成功时
├── paper.md                       # 兼容的可读视图
├── paper.template.tex             # 始终保留的确定性回退稿
├── claims.jsonl                   # 既有 claims 契约
├── result_claims.jsonl            # 既有确定性结果 claim
├── claims_grounding.json          # 新增：可见主张→source ids
├── refs.bib / references_provenance.json
├── tables/                        # 确定性表格
├── figures/                       # 确定性图
├── figure_manifest.json           # 新增：图来源/生成器/布局
├── narration.json                 # 新增：各 section 生成/修复/回退记录
├── validation_report.json         # 新增：校验结果
├── validation_feedback.json       # 新增：修复轮输入（存在时）
├── review.json                    # 可选：paper reviewer
├── paper_evidence_audit.json      # 可选：证据审计
├── checklist.md                   # 门禁 + 校验摘要
├── README.md / Makefile / build.ps1
```

---

## 12. 风险与对策

| 风险 | 影响 | 对策 |
|---|---|---|
| 放宽数字校验导致幻觉数字 | 学术不端风险 | 实验数字仍由 `paper_data`/`result_claims` 锁定；上下文数字也需 source；validator 强制 grounding + 失败回退 |
| LLM 输出 LaTeX 注入/破坏编译 | 产物不可用 | 命令白名单、转义、结构化渲染、编译 smoke；失败回退 `paper.template.tex` |
| 分节生成导致全文不连贯 | 写作质量下降 | 先有全局 `paper_strategy`，每节带前文摘要与必须覆盖的 claim/图；最后做整体 review/rewrite pass |
| 成本上升 | 预算超限 | 策略/分节/修复轮全部走预算账本；默认 review 0 轮；限制修复 2 轮；校验本地完成 |
| 旧测试/Web 依赖 `paper.md` | 兼容性回归 | 同步导出 `paper.md`；保留 legacy engine；现有 artifacts 名称不变 |
| 与 `paper_writing` 分支直接合并冲突 | 破坏研究架构 | 不 merge，按模块移植设计 |
| LaTeX 环境缺失 | 无法编译检查 | 自动探测；缺失时记 warn，不阻断 Markdown/LaTeX 源产出 |
| 论文"讲故事"过度美化负面结果 | 违反科研规范 | strategy 与 validator 强制负面/探索性状态一致；paper review 不得要求新实验；证据审计兜底 |

---

## 13. 待确认的小决策（明天开工前定即可）

1. **默认模板**：继续默认 `ctexart`（中文报告）还是优先英文 `article`？建议保留 `ctexart` 默认，配置可切。
2. **Strategy 是否默认开启**：建议默认开启 1 次轻量策略调用；模型最低配置可用 `gpt-5.6-luna` 之类低成本模型先试。
3. **Review 轮数**：建议第一版默认 0，先靠 validator repair loop；评估后再决定是否开启 1 轮 paper review。
4. **paper.md 定位**：建议保留自动导出的可读视图，不作为唯一事实来源。
5. **是否允许在同一 run 中重跑 WRITE**：评估阶段需要支持对已完成 run 只重跑 WRITE（不重跑 PLAN/EXP），建议做成 CLI 或测试入口（如 `scientist_core write --run ...` 或专用评估脚本）。

---

## 14. 结论

融合的最佳组合不是复制某个项目，而是：

- **v3 的论文级流程**：结构化事实数据 → 中心论点策略 → 原生 LaTeX → grounding 校验 → review/repair → 编译与渲染检查
- **paper_writing 分支的双层保险**：确定性模板/图表永远保留，LLM 分节叙述，失败按节/整篇回退，`narration.json` 留痕
- **xrw_test 的科研安全边界**：`WriterInputPackage` 哈希绑定、只有 VERIFIED 来源、Claim Registry、`result_claims` 唯一事实源、负面/探索性结果强制披露

按这个方案改造后，预期能把当前“确定性证据报告”提升为连贯、可读、接近论文写作水准的稿件，同时保持所有数字可审计、引用可追溯、失败可回退。
