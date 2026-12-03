# 08 · 记忆模块（MEM）

## 1. 为什么需要它

没有记忆，自迭代会断在三处：

1. **重复踩坑**：上一轮已经确认「这个数据集缺列」，下一轮又从下载开始；
2. **无法比较**：上一轮试过的改动与结果没留下，`EVOLVE` 只能凭感觉再试一遍；
3. **无法积累**：每次运行都从零开始，流程本身不会变好。

所以记忆在这里的定位很朴素：**让下一次运行少走弯路**。它不是知识库，不是模型参数，也不是结论来源。

---

## 2. 边界

| 记忆是 | 记忆不是 |
|---|---|
| 过去运行的事实摘要（做了什么、结果如何、卡在哪） | 当前实验的证据（证据只认 `experiment/raw`） |
| 有出处、有适用范围的参考 | 可以覆盖协议与统计口径的权威 |
| 给检索/方案/复盘的先验 | 自动写进论文的结论 |
| 可淘汰、可废弃的工程资产 | 永久正确的知识 |

三条硬规则：

1. **记忆进入 prompt 必须带出处**（`source_runs` + `evidence`），以「参考」语气呈现，不得写成断言。
2. **记忆不得覆盖当前任务的反证**：当前 run 的数据与文献优先，冲突时以当前证据为准，并把记忆标记为 `deprecated` 或收窄 `scope`。
3. **记忆不得改裁判**：不能影响 `evals/`、门禁阈值、统计口径（与 `06` 的红线一致）。

---

## 3. 三层结构

```text
memory/
├── episodic.jsonl           运行记忆：每次 run 一条，记录任务、方案、结果、失败、成本
├── lessons.jsonl            经验条目：跨 run 复用的小结论（带 scope 与出处）
├── patterns/                可复用片段：检索式、环境配方、统计脚本片段（可选）
└── index.json               检索索引与统计（条数、最近使用、命中率）
```

| 层 | 生命周期 | 谁写 | 谁读 |
|---|---|---|---|
| `scratch`（仅位于 `runs/<run_id>/memory/scratch.md`） | 单次 run | 各阶段 | 同 run 的后续阶段，不参与跨 run 检索 |
| `episodic` | 长期，按容量淘汰 | `MEM`（run 结束时） | `LIT`、`PLAN`、`EVOLVE` |
| `lessons` | 长期，需人工或回归确认后才可升级为「默认做法」 | `MEM` + `EVOLVE` | `LIT`、`PLAN`、`EXP`、`DIAG` |
| `patterns` | 长期，可版本化 | `MEM` | `EXP`、`DIAG` |

---

## 4. 数据结构

见 `schemas/memory.schema.json`，核心字段：

```json
{
  "memory_id": "m-0007",
  "kind": "episode",
  "title": "breast_cancer + MLP：lr=0.01 在 5 个种子里 2 次发散",
  "body": "……（客观描述：配置、观察、结果、成本）",
  "scope": {
    "domain": "machine-learning",
    "task_tags": ["tabular", "mlp", "training-stability"],
    "dataset": "sklearn/breast_cancer",
    "model": "MLP(2x64)",
    "applies_when": "batch_size=128 且未做梯度裁剪"
  },
  "provenance": {
    "source_runs": ["2026-11-24-001"],
    "evidence": ["2026-11-24-001/experiment/raw/c01.jsonl"]
  },
  "outcome": "worked",
  "status": "active",
  "supersedes": [],
  "created_at": "2026-11-24T12:00:00Z",
  "last_used_at": null,
  "use_count": 0
}
```

`kind` 取值：

| kind | 内容 | 例子 |
|---|---|---|
| `episode` | 一次 run 的客观摘要 | 任务、协议 rev、结果、失败分布、成本 |
| `lesson` | 有范围的结论 | 「该数据集上标准化提升约 2pp」 |
| `pitfall` | 已踩过的坑 | 「这个 API 需要先 commit 才能读到新数据」 |
| `pattern` | 可复用片段 | 检索式模板、环境安装序列 |

---

## 5. 写入

**5.1 时机**

- run 结束时由 `MEM` 生成 1 条 `episode`；
- `EVOLVE` 采纳/拒绝提案后**提交候选**，由 `MEM` 写入 `lesson` 或 `pitfall`（`EVOLVE` 不直接写 `memory/`）；
- `DIAG` 发现可复用的失败信号（如某类 NaN 的排查顺序）时，提交 `pitfall` **候选**，由 `MEM` 审核后写入；
  候选应引用对应的 `factor_id`（`analysis/factors.jsonl`），并注明该因子是否已人工确认。

**5.2 去重与合并**

- 先按 `title` 归一化 + `scope` 相似度查重；
- 命中则合并 `source_runs`、更新 `outcome`、必要时收窄 `scope`；
- 同一 scope 下结论相反 → 保留两条，各自标注条件，并在 `body` 写明分歧。

**5.3 质量要求**

- 只写**发生过**的事，不写推测；推测放 `body` 的 `hypothesis:` 段落并标明未验证；
- 必须能指回 run 与文件路径；
- 单条 `body` ≤ 400 字，长内容留在 run 目录，用路径引用。

---

## 6. 读取

**6.1 检索方式（先简单后复杂）**

```text
scope 过滤（domain / task_tags / dataset / model）
  → 关键词匹配（BM25 或简单包含）
  → 新近性与使用效果加权
  → top-k（默认 5）+ 字符预算（默认 2000）
```

向量检索作为可选升级，不引入外部服务；索引元数据写 `memory/index.json`。

**6.2 注入格式**

```text
【历史参考｜非当前证据】
- (m-0007, 来自 2026-11-24-001, worked)
  标题：breast_cancer + MLP：lr=0.01 在 5 个种子里 2 次发散
  适用：batch_size=128 且未做梯度裁剪
  要点：……
  ⚠ 仅作参考；若与当前数据/文献冲突，以当前证据为准。
```

**6.3 各阶段用法**

| 阶段 | 读什么 | 用来做什么 | 禁止 |
|---|---|---|---|
| `LIT` | 历史检索式、已读文献 id | 少走弯路、避免重复检索 | 用记忆代替新检索 |
| `PLAN` | 历史参数、失败配置、成本 | 选基线、避开已知坑 | 用记忆当证据引用 |
| `EXP` | `pitfall`、环境配方 | 提前规避环境问题 | 因记忆而跳过校验 |
| `DIAG` | 失败信号与排查顺序 | 加速归因 | 用历史结论代替本次统计 |
| `WRITE` | 写作模式（可选） | 结构参考 | 引用记忆当文献 |
| `EVOLVE` | 已试过的改动与结果 | 避免重复提案 | 用记忆代替回归验证 |

---

## 7. 生命周期

```text
candidate ──写入──► active ──连续 3 次未被检索到──► cold（仍可被 scope 命中）
                      │                                   │
                      ├──被当前证据反驳──► deprecated ◄────┘（容量不足时优先淘汰 cold/deprecated）
                      └──被新 run 复现──► use_count+1, last_used_at 更新
```

- **容量**：默认 `lessons ≤ 500`、`episodic ≤ 200`，超限按「cold → 低使用 → 最旧」淘汰，但**不删 evidence 指针**；
- **过期**：`scope` 里的环境/版本变化时，标记 `stale: true`，下次使用时提示复核；
- **审计**：每次写入/废弃都追加一行 `memory/audit.jsonl`（谁、何时、为什么）。

---

## 8. 门禁

| ID | 检查 | 失败级别 |
|---|---|---|
| `MEM-PROVENANCE` | 每条记忆都有 `source_runs` 且路径存在 | fail |
| `MEM-SCOPE` | `scope` 至少给出 domain + 一条适用条件 | fail |
| `MEM-NO-SPECULATION` | 未验证内容已显式标注 | fail |
| `MEM-DEDUPE` | 写入前查重，合并而非重复追加 | warn |
| `MEM-CAP` | 条数未超上限，淘汰有记录 | warn |
| `MEM-INJECT-FORMAT` | 注入时带出处与「非当前证据」声明 | fail |
| `MEM-CONFLICT` | 冲突条目有分歧说明或已收窄 scope | fail |

`MEM-*` 检查独立落成 `gates/07_memory.json`（在 `EVOLVE` 的 `06_evolve.json` 之后写入），
不并入 `06_evolve.json`，避免 gate 在 MEM 运行前就被判定。

---

## 9. 指标

| 指标 | 定义 | 用途 |
|---|---|---|
| 命中率 | 被检索且被下游实际引用的记忆 / 被检索数 | 衡量相关性 |
| 复用率 | 使用后避免重复工作的 run 占比 | 衡量价值 |
| 过时率 | `stale`/`deprecated` 占比 | 衡量维护质量 |
| 冲突率 | 同一 scope 下矛盾条目占比 | 过高说明 scope 太宽 |
| 注入成本 | 记忆注入的字符数 / 总 prompt 字符数 | 控制在 5% 以内 |
| 污染事件 | 记忆导致错误决策的次数 | 应 = 0，出现即回滚相关条目 |
