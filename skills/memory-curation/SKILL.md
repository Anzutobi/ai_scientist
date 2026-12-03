---
name: memory-curation
description: >-
  在每次运行结束后，把结果压缩成一条运行记忆与少量可复用经验，带出处与适用范围
  地写入记忆库，并处理去重、冲突、淘汰与审计。当任务进入 MEM 阶段，或用户要求
  整理经验、更新记忆、避免重复踩坑时使用。
---

# Memory Curation（记忆整理）

## 概览

记忆不是事实来源，只是"有出处的参考"。你只写发生过的事，每条都能指回 run 与文件。
记忆不得覆盖当前证据，也不得影响评估口径。

规范文档：`../../docs/08-memory.md`。

## 何时使用

- 一次 run 结束后（编排层在 EVOLVE 之后触发）；
- 用户要求"把这次的经验记下来 / 更新记忆 / 上次那个坑记一下"；
- 需要给下一次运行准备检索条目。

## 何时不用

- 运行尚未结束或产物不全：先等 `WRITE` 完成；
- 要改实验方案或写论文：不属于记忆；
- 想用记忆替代检索或统计：不允许。

## 能力检查

- **输入**：`state.json`、`gates/`、`issues.jsonl`、`factors.jsonl`、`manifest.json`、`evolution/applied.md` 可读；
- **记忆库**：`memory/episodic.jsonl`、`memory/lessons.jsonl` 可写；
- **检索**：至少能按 scope + 关键词过滤；无向量检索时用关键词即可。

## 流程

### Step 1 写运行记忆（episode）

每次 run 必须有且只有一条 `episode`：

```json
{
  "memory_id": "m-0007",
  "kind": "episode",
  "title": "breast_cancer + MLP：lr=0.01 在 5 个种子里 2 次发散",
  "body": "配置、观察、结果、成本；推测内容以 hypothesis: 开头并标注未验证",
  "scope": {"domain": "machine-learning", "task_tags": ["tabular"], "dataset": "sklearn/breast_cancer", "model": "MLP(2x64)", "applies_when": "batch_size=128"},
  "provenance": {"source_runs": ["2026-11-24-001"], "evidence": ["2026-11-24-001/experiment/raw/c01.jsonl"]},
  "outcome": "worked",
  "status": "active",
  "created_at": "2026-11-24T12:00:00Z"
}
```

### Step 2 提取经验（0–3 条）

从 `issues.jsonl`（只取 `learnable=true`）、`factors.jsonl`（只取人工确认过的因子）、
`gates/`、`applied.md` 中挑可跨 run 复用的内容：

| 情形 | kind |
|---|---|
| 成功的做法 | `lesson` |
| 踩过的坑 | `pitfall` |
| 可复制的检索式/环境序列 | `pattern` |

没有可复用内容就不写，不要凑数。

### Step 3 查重与合并

- `title` 归一化 + `scope` 相似度查重；
- 命中则合并 `source_runs`、更新 `outcome`、必要时收窄 `scope`；
- 同一 scope 下结论相反：两条都保留，各自写条件，并在 `body` 写明分歧。

### Step 4 补齐出处与范围

- `source_runs` 至少一个，路径必须存在；
- `scope` 至少给 domain + 一条适用条件；
- `body` ≤ 400 字，长内容留在 run 目录，用路径引用；
- 未验证内容以 `hypothesis:` 开头。

### Step 5 生命周期

```text
candidate → active → cold（连续 3 次未被检索）
                    → deprecated（被当前证据反驳）
```

- 容量：`lessons ≤ 500`、`episodic ≤ 200`；超限按 cold → 低使用 → 最旧淘汰，保留 evidence 指针；
- 环境/版本变化时标 `stale: true`；
- 每次写入/废弃追加 `memory/audit.jsonl`。

### Step 6 更新索引

更新 `memory/index.json`：条数、最近使用、命中统计；不得写入原文以外的敏感信息。

## 门禁

写入 `gates/07_memory.json`（在 `06_evolve.json` 之后）：

| ID | 检查 |
|---|---|
| `MEM-PROVENANCE` | 每条有 `source_runs` 且路径存在 |
| `MEM-SCOPE` | 有 domain + 至少一条适用条件 |
| `MEM-NO-SPECULATION` | 未验证内容已标注 |
| `MEM-DEDUPE` | 写入前查重并合并 |
| `MEM-CAP` | 未超上限，淘汰有记录 |
| `MEM-INJECT-FORMAT` | 注入带出处与「非当前证据」声明 |
| `MEM-CONFLICT` | 冲突有说明或已收窄 scope |

## 输出契约

```text
memory/episodic.jsonl   追加 1 行
memory/lessons.jsonl    追加 0–3 行（lesson / pitfall / pattern）
memory/index.json
memory/audit.jsonl
```

## 反模式

- 把推测写成事实；
- 写没有出处的条目；
- 从记忆里引用文献（文献只认 evidence.jsonl）；
- 用记忆覆盖协议或统计口径；
- 同一条重复追加；
- 超容量不记录淘汰。

## 注入格式

```text
【历史参考｜非当前证据】
- (m-0007, 来自 2026-11-24-001, worked)
  标题：……
  适用：……
  要点：……
  ⚠ 仅作参考；若与当前数据/文献冲突，以当前证据为准。
```

## 交接

`LIT / PLAN / EXP / DIAG` 在开始时按 scope 检索 top-k（默认 5，2000 字符预算）；
`self-iteration` 提案前必须查记忆，避免重复提案。
