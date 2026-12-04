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

## 何时使用

- 进入 `WRITE` 阶段；
- 用户要求把结果整理成报告/论文初稿、写 Method/Results/Discussion；
- 需要把一份 run 的产物转成可提交的文档。

## 何时不用

- 实验还没跑完或统计未定：回 `EXP` / `error-analysis`；
- 只是润色已有文字（不改变证据结构）：用普通编辑流程即可；
- 要评价想法或设计实验：`experiment-design`。

## 能力检查

- **输入完整性**：`stats.json`、`issues.jsonl`、`cases.jsonl`、`factors.jsonl`、`manifest.json`、`evidence.jsonl` 必须可读；
- **引用**：只能引用 `evidence.jsonl` 中的条目，不能联网补引用；
- **记忆**：可参考 `memory/patterns/` 的结构写法，但记忆不是引用来源。

## 流程

### Step 1 先写 claim

建立 `claims.jsonl`，每条包含：

```json
{
  "claim_id": "c-001",
  "text": "方法 A 比基线 B 高 3.2 个百分点（95% CI [1.1, 5.3]）",
  "type": "confirmatory | exploratory",
  "supports": ["H1"],
  "evidence": [
    {"kind": "stats", "ref": "analysis/stats.json#/H1"},
    {"kind": "run", "ref": "experiment/raw/c01.jsonl"},
    {"kind": "literature", "ref": "evidence:ev-007"}
  ],
  "uncertainty": "单数据集、3 seeds；未验证跨数据集迁移",
  "section": "5.1"
}
```

正文里的每个结论句都必须能映射到一条 claim；映射不上的句子删掉或补证据。

### Step 2 数字对账

- `claims.jsonl`、表格与确定性模板的数字必须来自 `stats.json` 或 `manifest.json`；
- 小数位统一，四舍五入规则写进 `checklist.md`；
- LLM 叙述允许引入相关上下文数字，不做硬拦截；`narration.json` 记录
  `numbers_verified=false`，提交前人工复核；
- 表格/模板与 `stats.json` 不一致时以 `stats.json` 为准。

### Step 3 写正文

固定结构：Abstract / Introduction / Related Work / Method / Experimental Setup /
Results / Discussion / Limitations / Conclusion / Reproducibility / Appendix A-C。

- Related Work 只引用证据库，按主题综合方法、结论与摘要层面的局限；
- Method 对齐 `protocol.json`，偏离写进 Discussion 或 Appendix；
- Introduction 从具体张力切入，最后给出主要发现；
- Discussion 权衡方法设计、数据/测量与随机性三类解释，不能只归因于种子；
- Limitations 优先写真正威胁结论的问题，覆盖方法/设计、数据、统计、构念与成本，
  不机械枚举固定小节；方法层面的单一模型/数据集/指标/窄干预等必须能出现；
- Results 报效应量与 CI，不解释原因；解释放 Discussion/Analysis。

### Step 4 负结果与不确定性

- 不支持的假设单独小节：观察到什么、为什么不足以支持、下一步需要什么；
- 每条主结论写 `uncertainty`（样本、seed、数据集数量、外推范围）；
- 失败 cell、偏离、敏感性翻转写进 Analysis 或 Appendix；
- Analysis 的误差分析按「坏例/好例 → 因子 → 反馈」写，`exploratory` 因子必须标注，
  `proposed` 反馈只能写成「建议/待确认」，不得写成已实施。

### Step 5 可复现性

给出从零复现的最短命令序列，引用 `env.lock` 与 `checksums.sha256`，
报告 LLM / 计算 / 人工成本与时长。

### Step 6 交付前自检

逐条勾选门禁，写 `checklist.md`，并列出 3 条人工抽查的 claim 追溯链。

## 门禁

| ID | 检查 |
|---|---|
| `WRITE-CLAIM-EVIDENCE` | 每条 claim 至少 1 个证据引用 |
| `WRITE-NUMBER-TRACE` | `claims.jsonl` 的数字能在 stats/manifest 找到 |
| `WRITE-CITATION` | 所有引用都在证据库 |
| `WRITE-NO-NEW-CLAIM` | 没有超出统计范围的新结论 |
| `WRITE-LIMITATIONS` | 覆盖数据/规模/外推，并包含方法或统计限制 |
| `WRITE-UNCERTAINTY` | 每条主结论有不确定性说明 |
| `WRITE-NEGATIVE` | 负结果如实呈现 |
| `WRITE-EXPLORATORY` | 探索性结论已标注 |
| `WRITE-REPRO` | 有可执行的最短复现步骤 |
| `WRITE-CONSISTENCY` | `stats.json` 的效应量出现在正文中 |

## 输出契约

```text
paper/paper.tex       LaTeX 论文（默认 ctexart，xelatex 编译）
paper/paper.md        可读 Markdown 版
paper/claims.jsonl    每行一条 claim（字段见上，过 claim schema）
paper/refs.bib        BibTeX 导出（可选）
paper/tables/         booktabs 表格
paper/figures/        matplotlib 生成的 PDF/PNG
paper/README.md       编译与模板切换说明
paper/checklist.md    门禁自检表
```

正文只使用 `\section`、`\input`、`booktabs`、`graphicx` 等标准命令，便于迁移到
ACL/NeurIPS/中文论文模板；切换模板只替换 preamble，保留 `tables/` 与 `figures/`。

## 反模式

- 先写故事再找数据；
- 摘要比正文乐观；
- 引用幻觉（只能来自证据库）；
- 隐藏失败 cell 或偏离；
- 把"显著"当"重要"（必须报效应量与 CI）；
- 把探索性写成确认性。

## 交接

交付后 `self-iteration` 读取 `checklist.md`、`issues.jsonl` 与 `state.history` 做复盘；
本技能不得修改 `analysis/`、`experiment/` 下的任何文件。
