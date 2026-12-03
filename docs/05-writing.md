# 05 · 文章产出与结论模块（WRITE）

## 1. 目标与边界

**目标**：把 `LIT + PLAN + EXP + DIAG` 的产物组装成一份**可复核**的研究报告/论文草稿，
让每个数字、每条结论都能追到证据。

**不做什么**：

- 不新增实验、不新增统计（要新数据就回 `EXP`）；
- 不发明引用（引用只能来自 `literature/evidence.jsonl`）；
- 不把探索性结果写成确认性结论；
- 不为了叙事流畅而隐藏负结果、失败 cell 与不确定性。

---

## 2. 输入

| 来源 | 内容 |
|---|---|
| `literature/evidence.jsonl` | 只能从这里取引用 |
| `memory/patterns/` | 写作结构参考（可选；不得作为引用） |
| `literature/synthesis.md`、`gap.md` | 研究背景与动机 |
| `plan/plan.md`、`protocol.json` | 方法、假设、预注册内容 |
| `analysis/stats.json`、`report.md`、`issues.jsonl` | 所有数字与结论 |
| `analysis/cases.jsonl`、`factors.jsonl` | 误差分析小节的坏例/好例与因子（如实标注 exploratory） |
| `experiment/manifest.json` | 执行身份、版本、成本 |
| `experiment/deviations.md` | 必须披露的偏离 |

---

## 3. 输出

```text
paper/
├── paper.md        报告/论文草稿（结构见下）
├── claims.jsonl    一条结论一行，绑定证据
├── figures/        图 + 生成脚本的引用（脚本本体在 experiment/ 或 analysis/）
└── checklist.md    交付前自检表（门禁的可读版）
```

`paper.md` 结构（可按会议/课程要求裁剪，但顺序不变）：

```text
Abstract
1. Introduction       问题、动机、贡献（3 条以内）
2. Related Work       只引用 evidence.jsonl；按主题分组，不按时间罗列
3. Method             协议的可读版：假设、变量、基线、统计
4. Experimental Setup 数据、环境、预算、评价指标
5. Results            主表 + 主图 + 效应量/CI；负结果单独小节
6. Analysis           误差来源、敏感性、失败 cell、坏例/好例、因子
7. Limitations        数据/规模/外推/成本
8. Reproducibility    命令、版本、校验和、运行时长
Appendix              逐 run 复核表、完整统计、偏离记录
```

`claims.jsonl` 字段：

```json
{
  "claim_id": "c-001",
  "text": "方法 A 在 Dataset X 上比基线 B 高 3.2 个百分点（95% CI [1.1, 5.3]）",
  "type": "confirmatory | exploratory",
  "supports": ["H1"],
  "evidence": [
    {"kind": "stats", "ref": "analysis/stats.json#/H1"},
    {"kind": "run", "ref": "experiment/raw/c01.jsonl"},
    {"kind": "literature", "ref": "evidence:ev-007"}
  ],
  "uncertainty": "单数据集、3 seeds；未验证跨数据集可迁移",
  "section": "5.1"
}
```

---

## 4. 流程

```text
列 claim 清单（来自 stats/issues）→ 逐条绑定证据 → 写 Results
   → 写 Method/Setup（对齐 protocol）→ 写 Intro/Related（只用证据库）
   → 写 Limitations/Reproducibility → 数字对账 → 自检 → 门禁
```

**4.1 claim 先行**

先写 `claims.jsonl`，再写正文。正文里的每个结论句都必须能映射到某条 claim，
不能映射的句子要么删，要么补证据（补不了就降级为「推测」并显式标注）。

**4.2 数字对账**

- 正文中的数字只能来自 `stats.json` 或 `manifest.json`；
- 小数位统一（如统一 1 位或 2 位），四舍五入规则写进 `checklist.md`；
- 表格与正文数字必须一致；不一致时以 `stats.json` 为准并回改正文。

**4.3 引用**

- 只引用 `evidence.jsonl` 里的条目，格式统一（作者-年份或编号）；
- `Related Work` 的每一句都要能落到某个 `evidence_id`；
- 不引用摘要里没读过的内容；不引用「二手综述」当一手证据。

**4.4 负结果与不确定性**

- 不支持的假设必须有独立小节说明「观察到了什么、为什么不足以支持、下一步需要什么」；
- 每个主结论都写 `uncertainty`（样本、seed、数据集数量、外推范围）；
- 失败 cell / 偏离 / 敏感性翻转必须写进 `Analysis` 或 `Appendix`。

**4.5 可复现性**

- 给出从零复现的最短命令序列（环境、数据校验、执行、统计）；
- 引用 `env.lock` 与 `checksums.sha256`；
- 报告实际成本与时长（分开：LLM / 计算 / 人工）。

---

## 5. 门禁

| ID | 检查 | 失败级别 |
|---|---|---|
| `WRITE-CLAIM-EVIDENCE` | 每条 claim 至少 1 个证据引用 | fail |
| `WRITE-NUMBER-TRACE` | 正文数字都能在 `stats.json`/`manifest.json` 找到 | fail |
| `WRITE-CITATION` | 所有引用都在 `evidence.jsonl` 中 | fail |
| `WRITE-NO-NEW-CLAIM` | 没有超出 `stats.json` 范围的新结论 | fail |
| `WRITE-LIMITATIONS` | 有 Limitations 且覆盖数据/规模/外推/成本 | fail |
| `WRITE-UNCERTAINTY` | 每条主结论有不确定性说明 | fail |
| `WRITE-NEGATIVE` | 负结果被如实呈现 | fail |
| `WRITE-EXPLORATORY` | 探索性结论标注清楚，未混入主结论 | fail |
| `WRITE-REPRO` | 有可执行的最短复现步骤 | warn |
| `WRITE-CONSISTENCY` | 表格/正文/摘要数字一致 | fail |

---

## 6. 反模式

| 反模式 | 后果 | 对策 |
|---|---|---|
| 先写故事再找数据 | 结论先行 | claim 先行 + 证据绑定 |
| 摘要比正文乐观 | 过度概括 | 摘要数字必须来自 claims |
| 引用幻觉 | 学术不端风险 | 引用只来自证据库 + 可解析校验 |
| 隐藏失败 cell | 不可复现 | Appendix 逐 run 复核表 |
| 「显著」当「重要」 | 误导 | 必须同时报效应量与 CI |
| 把探索性写成确认性 | HARKing | `type` 字段 + 门禁 |
| 把 proposed 反馈写成已实施 | 夸大改动 | 只引用 `confirmations.md` 中已确认的因子 |

---

## 7. 交给 EVOLVE 的契约

`WRITE` 完成后，`EVOLVE` 可以读取：

- `paper/checklist.md`：哪些门禁曾经 `WARN`/`FAIL`；
- `analysis/issues.jsonl`：问题类型分布；
- `analysis/cases.jsonl`、`analysis/factors.jsonl`：坏例/好例与因子分布（优先看人工确认过的因子）；
- `state.json` 的 `history`：回退发生在哪、为什么；
- `manifest.json` 的成本与时长。

`EVOLVE` **不得**直接修改 `paper/` 下的任何文件；它只能提出建议，改动落在下一轮运行的配置/skill 里。

---

## 8. 指标

| 指标 | 定义 | 用途 |
|---|---|---|
| claim 支撑率 | 有 ≥1 证据的 claim 占比 | 应 = 100% |
| 数字可追溯率 | 能在 stats/manifest 中找到的正文数字占比 | 应 = 100% |
| 引用有效率 | 可解析且在证据库中的引用占比 | 应 = 100% |
| 不确定性覆盖率 | 有 `uncertainty` 的主结论占比 | 应 = 100% |
| 负结果披露率 | 被如实写入的负结果 / 实际负结果 | 应 = 100% |
| 复核耗时 | 人工按 Appendix 复核一遍所需时间 | 衡量可核查性 |
