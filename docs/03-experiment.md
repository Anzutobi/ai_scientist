# 03 · 实验模块（EXP）

## 1. 目标与边界

**目标**：严格按 `protocol.json` 执行实验，产出**可复现、可追溯**的原始记录。

**不做什么**：

- 不替 `PLAN` 改方案；
- 不替 `DIAG` 下结论；
- 不做「重跑到结果好看为止」；
- 不在没有记录的情况下静默降级（换模型、换数据、少跑 seed）。

> **临时适配器（非正式实现）**：`SCIENTIST_EXP_BACKEND=opencode` 时，`OpencodeExpStage`
> 校验 `plan.sha1` 后启动 `opencode run`，只接受 `experiment/` 下的
> `manifest.json`、`raw/*.jsonl`、`env.lock`，并在前后比对 `task.yaml` / `plan/` 的哈希。
> 默认不加 `--auto`。它只做启动与产物校验，不写 gate、不改协议、不替 DIAG 下结论。
> 正式实现到位后删除 `stages/temp_opencode_exp.py` 即可。

---

## 2. 输入

| 来源 | 内容 |
|---|---|
| `plan/protocol.json` | 实验矩阵、变量、种子、停止规则 |
| `memory/lessons.jsonl` | 已知环境坑与可复用配方（仅参考，不替代校验） |
| `plan/plan.sha1` | 预注册哈希，执行前后都要核对 |
| `task.yaml` | 预算、允许的模型与工具 |
| 数据 | 协议中指定的数据集（本地路径或可下载地址） |

---

## 3. 输出

```text
experiment/
├── env.lock           依赖版本、镜像/解释器、硬件、驱动
├── manifest.json      本次执行的完整身份（见下）
├── raw/<cell>.jsonl   每个 cell 一行一条 run 的**原始**输出
├── logs/<cell>.log    标准输出/错误（截断到上限，但保留关键段）
├── artifacts/         模型、图表、中间数据（大文件只存引用/校验和）
├── deviations.md      与协议的偏离及原因（没有则写「无」）
├── blockers.md        不可执行的阻塞点（没有则不生成）
└── checksums.sha256   所有产物的校验和
```

`manifest.json` 最小字段：

```json
{
  "run_id": "2026-11-24-001",
  "protocol_sha1": "…",
  "protocol_match": true,
  "harness": "direct",
  "model": {"id": "ling/ling-3.0-tiny", "revision": "…"},
  "environment": {"python": "3.13", "packages_sha1": "…", "hardware": "…"},
  "data": [{"name": "…", "sha256": "…", "split": "…"}],
  "cells": [
    {"cell_id": "c01", "params": {"lr": 0.01}, "seed": 0, "status": "ok", "n_runs": 3}
  ],
  "started_at": "…",
  "finished_at": "…",
  "cost": {"tokens_in": 0, "tokens_out": 0, "wall_seconds": 0}
}
```

---

## 4. 流程

```text
核对协议哈希 → 环境准备与锁定 → 数据获取与校验
   → 生成/复用实验代码 → 冒烟测试（1 个 cell）
   → 执行矩阵（带并发上限）→ 记录 raw/logs
   → 完整性自检 → 写 checksums → 门禁
```

**4.1 环境锁定**

- 记录解释器版本、包及版本、CUDA/驱动、硬件型号；
- 优先容器或 venv；无法容器化时至少生成 `env.lock`；
- 装包失败 → `blockers.md`，不要偷偷换成另一个版本。

**4.2 数据校验**

- 下载后计算 sha256，与协议中的 `checksum` 比对；
- 检查行数、类别分布、缺失率、标签范围；
- 校验失败 → 停，不许「先跑跑看」。

**4.3 冒烟测试**

- 先用 1 个 cell、1 个 seed、1 个 epoch（或最小配置）跑通；
- 冒烟测试的产物不进 `raw/`，单独 `logs/smoke.log`；
- 冒烟失败按失败分类处理（见 §6）。

**4.4 执行矩阵**

- 严格按协议展开 `cells × seeds`；
- 并发不超过本机资源与模型服务的槽位；
- 每个 cell 独立记录开始/结束时间、退出码、异常栈；
- 支持中断续跑：已完成 cell 跳过，但必须在 `manifest.json` 标注 `resumed`。

**4.5 完整性自检**

- 期望 run 数 vs 实际 run 数；
- 空输出、超时、非零退出码的比例；
- 每个 run 是否都有 id、参数、seed、原始输出。

---

## 5. 门禁

| ID | 检查 | 失败级别 |
|---|---|---|
| `EXP-HASH` | 执行前 `protocol_sha1` 一致 | fail |
| `EXP-ENV` | `env.lock` 完整（解释器/包/硬件） | fail |
| `EXP-DATA` | 数据校验和与协议一致 | fail |
| `EXP-COMPLETE` | 实际 run 数 = 协议期望数（或已记录偏离） | fail |
| `EXP-RAW` | 每个 run 都有原始输出，不只是聚合值 | fail |
| `EXP-EMPTY` | 空输出比例 = 0，或已记录并排除 | fail |
| `EXP-NO-SILENT-RETRY` | 每次重试都单独记录 | fail |
| `EXP-MANIFEST` | manifest 字段齐全且可解析 | fail |
| `EXP-COST` | 实际成本 ≤ 预算（超了要写原因） | warn |

---

## 6. 统一失败分类（贯穿 EXP 与 DIAG）

不再使用混合的 `E0–E4`、`S1`、`N1/N2` 编码。每个问题同时记录四项：

| 字段 | 含义 | 可选值 |
|---|---|---|
| `root_cause` | 最直接的根因 | `environment / data / code / configuration / service / analysis / scientific` |
| `retryable` | **同一协议、同一环境重跑**能否解决（修复、换方案不算） | `true / false` |
| `learnable` | 是否值得作为跨 run 改进候选（判定规则见下） | `true / false` |
| `scientific_outcome` | 仅当 `root_cause=scientific` 时填写 | `negative / inconclusive` |

`learnable=true` 必须同时满足：

1. 能指出具体改动目标（`skill` / `prompt` / `retrieval` / `config` / `code_template` 之一）；
2. 该改动能在 `evals/tasks` 上做 A/B；
3. 不触碰 `06` 的红线（评估口径、门禁阈值、数据划分、统计检验）。

任一条不满足 → `false`，只做修复或重跑，不进迭代。
`scientific_outcome` 与记忆条目的 `outcome`（worked/failed）不是同一字段，不要混用。

> 这里定义的是**问题（issue）级**分类。DIAG 的**因子（factor）**使用同一个
> `level` 枚举（`environment / data / code / configuration / service / analysis / scientific`），
> 不另造第二套分类。issue 回答「哪里有可判定的问题」，factor 回答「为什么」，
> 两者不得混写。四层口径（issue / case / factor / feedback）见 `04-error-analysis.md` §1.1。

判定示例：

| 情形 | root_cause | retryable | learnable | scientific_outcome |
|---|---|---:|---:|---|
| 依赖无法安装、CUDA 不匹配 | environment | 是 | 否 | — |
| 校验和不符、列缺失、标签越界 | data | 否 | 否 | — |
| 异常栈指向自己的代码 | code | 是 | 否（除非同类 bug 反复出现且可模板化） | — |
| 参数越界、路径或模型名错误 | configuration | 是 | 否 | — |
| API 超时、限流、服务宕机 | service | 是 | 否 | — |
| 前提未满足、校正或样本量口径错误 | analysis | 是 | 否（除非能写成可回归的检查规则） | — |
| 工程与数据均正常，结果不支持假设 | scientific | 否 | 否 | negative |
| 方差过大、样本不足、指标不明确 | scientific | 否（补跑由新 revision 决定） | 否 | inconclusive |

> 关键：科学负结果不是工程错误，不能重跑到显著。门禁 `EXP-NO-SILENT-RETRY` 与 DIAG 的归因检查共同防止这一问题。

---

## 7. 反模式

| 反模式 | 后果 | 对策 |
|---|---|---|
| 静默换模型/版本 | 与历史不可比 | manifest + 白名单 |
| 只存聚合指标 | 无法复核、无法重算统计 | 原始输出逐 run 落盘 |
| 吞异常后重跑 | 失败率被隐藏 | 每次尝试单独记录 |
| 少跑 seed 凑数 | 方差被低估 | `EXP-COMPLETE` 对账 |
| 冒烟通过就全量跑 | 小概率 bug 放大 | 冒烟 + 首个 cell 人工/自动抽检 |
| 大文件塞进 run 目录 | 仓库膨胀 | 只存校验和 + 外部路径 |

---

## 8. 交给 DIAG 的契约

`DIAG` 只基于以下内容做分析，不得引入未记录的运行：

- `raw/*.jsonl` 的逐 run 原始输出；
- `manifest.json` 的执行身份与成本；
- `env.lock` 与 `checksums.sha256`；
- `deviations.md` 与 `blockers.md`。

`DIAG` 在同一批冻结产物上产出四层记录：问题（`issues.jsonl`）、案例
（`cases.jsonl`，坏例/好例）、因子（`factors.jsonl`，含反馈提议）与人工确认记录
（`confirmations.md`，由人填写）。`DIAG` 不得改 `task.yaml`、`plan/`、`data/`、
`experiment/` 或代码；反馈未经人工确认不得进入新 revision。

若 `DIAG` 发现必要数据缺失 → 回 `EXP` 补跑；若发现协议本身有问题 → 回 `PLAN` 开新 revision。

---

## 9. 指标

| 指标 | 定义 | 用途 |
|---|---|---|
| 成功率 | 状态 `ok` 的 run / 期望 run | 反映稳定性 |
| 重试率 | 重试次数 / 总 run | 反映环境/代码质量 |
| 偏离数 | `deviations.md` 条目 | 反映协议可执行性 |
| 复现一致率 | 同 cell 不同 seed 的结果一致性 | 反映鲁棒性 |
| 单位成本 | 每 cell 的 token/时长 | 预算估算依据 |
