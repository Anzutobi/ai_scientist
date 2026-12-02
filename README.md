# AI Scientist（简化骨架）

> 参考 [OpenScience](https://github.com/synthetic-sciences/openscience) 的「薄运行时（thin runtime）」思路，
> 默认保留既有文件契约科研流水线，研究模式聚焦一次可行性实验闭环。
> 项目在现有 LIT/PLAN 框架内增加 Planner、确定性 Manager、受限 Worker 和 Supervisor 监督的首轮可行性实验流程。
> 首轮只交付到可行性研究结论，Paper Writer、自我进化和跨任务记忆留给后续开发。

> 研究模式只在预算、全文证据、模型配置、资源路径或执行核验未通过时暂停；人类提供问题、预算和硬约束。

---

## 1. 这个框架要回答什么

不是「让模型写出一篇像论文的东西」，而是回答三个工程问题：

1. **可执行**：在预算和人工确认约束下，系统能否辅助完成文献检索、方案生成、实验执行、分析和报告？
2. **可核查**：报告里的每个结论/数字，能否沿着 `claim → 统计量 → 原始 run → 命令 → 环境` 一路追回去？
3. **可改进**：一次运行的失败能否变成下一次运行的具体改动，并且改动有评估、有回滚？

---

## 2. 六个阶段 + 一个横切记忆

| # | 阶段 ID | 模块 | 一句话职责 | 主产物 |
|---|---|---|---|---|
| 1 | `LIT` | 查找文献与搜索 | 找到能**改变方案**的证据，而不是搬运摘要 | `literature/evidence.jsonl`、`literature/gap.md` |
| 2 | `PLAN` | 方案 | 把问题变成**可证伪、可执行、预算内**的实验方案 | `plan/protocol.json`、`plan/plan.md` |
| 3 | `EXP` | 实验 | 在锁定环境中执行方案，保留**原始**记录 | `experiment/manifest.json`、`experiment/raw/*.jsonl` |
| 4 | `DIAG` | 误差分析 | 区分「实现错误 / 统计错误 / 科学负结果」并给出可执行反馈 | `analysis/report.md`、`analysis/issues.jsonl` |
| 5 | `WRITE` | 文章产出与结论 | 让每条 claim 绑定证据，写出**可复核**的报告 | `paper/paper.md`、`paper/claims.jsonl` |
| 6 | `EVOLVE` | 自迭代 | 复盘本次运行，提出改进并**用回归任务验证**，无效则回滚 | `evolution/retro.md`、`evolution/proposals.jsonl` |
| — | `MEM` | 记忆（横切） | 把每次运行压缩成可复用条目，供检索/方案/复盘**参考** | `memory/episodic.jsonl`、`memory/lessons.jsonl` |

`MEM` 不是第 7 个阶段：它由编排层在一次 run 结束时触发，写入发生在 `EVOLVE` 之后，读取发生在 `LIT / PLAN / EXP / DIAG` 开始前。
设计见 [docs/08-memory.md](docs/08-memory.md)。

所有阶段的可执行方法都在 `skills/`；运行时不再有单独的提示词文件，编排层把
「阶段契约 + 技能 + 本次输入路径」拼成一次调用，见 [skills/README.md](skills/README.md)。

模块之间**只通过文件契约通信**（见 [docs/07-contracts.md](docs/07-contracts.md)），不共享内存状态。
这样每个模块可以单独替换、单独评估，也方便在论文里做消融。

---

## 3. 一次运行的主线

```text
task.yaml
   │
   ▼
[LIT]  检索 → 去重 → 结构化抽取 → 证据分级 → gap
   │   evidence.jsonl / gap.md
   ▼
[PLAN] 假设 + 证伪条件 + 基线 + 变量 + 统计检验 + 预算 → 预注册(plan.sha1)
   │   protocol.json
   ▼
[EXP]  环境锁定 → 数据校验 → 执行矩阵 → 记录 manifest + raw
   │   raw/*.jsonl / env.lock / manifest.json
   ▼
[DIAG] 完整性 → 描述统计 → 假设检验 → 敏感性 → 归因 → 可执行反馈
   │   issues.jsonl / stats.json
   ▼
[WRITE] claim ↔ evidence 绑定 → 草稿 → 自检（数字可回溯、局限必写）
   │   paper.md / claims.jsonl
   ▼
[EVOLVE] 复盘 → 提出改动 → 回归任务 A/B → 采纳或回滚 → 记录
   │
   ▼
[MEM]   写 episodic（1 条）+ lessons（0–3 条）→ 更新索引与审计
```

每次运行落在 `runs/<run_id>/`，阶段状态写在 `state.json`，每个阶段产出 `gates/<stage>.json`。
门禁失败按固定矩阵回退（见 [docs/00-overview.md](docs/00-overview.md#6-门禁与回退)），不允许「静默重试直到看起来成功」。

---

## 4. 相对 OpenScience 的取舍

| 维度 | OpenScience | 本框架 | 理由 |
|---|---|---|---|
| 运行时 | Hono server + Electron + SolidJS 工作台 | 单进程 CLI / Python 包 | 毕设不需要 UI 与多端，复核用文件即可 |
| Agent | 1 个 lead + Explore/Execute 子 agent | 1 个 lead，阶段内串行 | 先验证「流水线」是否成立，再谈并行 |
| 工具 | shell / LSP / MCP / 54 项科学能力 | shell、Python、HTTP 检索、文件 | 能力少但每个都记 provenance |
| 技能 | 数百个 skill 包 | 7 个技能包 | 全部阶段方法沉淀为技能，按需加载 |
| 计算 | 本地 + SSH/Slurm/Modal | 本地进程（可选单机 GPU） | 复现优先，不做调度器 |
| 模型 | 75+ provider | 1 个 OpenAI 兼容端点 + 本地模型 | 白名单硬校验，避免静默换模型 |
| 评审 | 人工在工作台里看 | 门禁 + 5 类人工确认点（连续失败 / 付费或受限资源 / 协议修订 / 评估口径变更 / 最终交付） | 把「人看什么」固化成检查项 |
| 迭代 | 会话内自我修正 | 跨 run 的复盘 + 回归验证 | 改动可归因、可回滚 |

**明确不做**：多 agent 辩论、自动投稿、插件生态、远程集群、Web UI、付费全文抓取、在线学习/参数微调。
记忆只做**文件级检索**，不做向量数据库服务、不做自动知识图谱。

---

## 5. 目录

```text
ai_scientist/
├── README.md                  本文件：定位、模块表、取舍
├── docs/
│   ├── 00-overview.md         架构、数据流、状态机、门禁、预算
│   ├── 01-literature.md       文献与搜索
│   ├── 02-plan.md             方案与预注册
│   ├── 03-experiment.md       实验执行与记录
│   ├── 04-error-analysis.md   误差分析与归因
│   ├── 05-writing.md          文章产出与结论
│   ├── 06-self-iteration.md   自迭代与回归验证
│   ├── 07-contracts.md        产物契约、目录规范、指标定义
│   ├── 08-memory.md           记忆：三层结构、写入/检索/淘汰
│   └── 09-thin-runtime.md     薄运行时：定义与 OpenScience 的落点
├── schemas/                   JSON Schema（task / evidence / plan / run / issue / proposal / memory）
├── skills/                    可执行技能（文献/方案/执行/分析/写作/迭代/记忆）
├── configs/example_task.yaml  任务配置示例
├── evals/tasks/               自迭代回归用的固定任务集
├── runs/                      每次运行的产物（当前为空）
├── memory/                    跨 run 记忆库（episodic / lessons / patterns）
├── src/scientist_core/        第 1–3 步：状态机 / schema / 检索 / CLI
└── tests/                     状态机与 init 的单测
```

---

## 6. 阅读顺序

1. 想先看全貌：[docs/00-overview.md](docs/00-overview.md)
2. 想直接实现某个模块：读对应 `docs/0X-*.md` + `docs/07-contracts.md`
3. 想写论文的方法章节：`00` 的取舍表 + `07` 的指标定义 + `06` 的迭代协议
4. 想搞清「薄运行时」是什么、OpenScience 怎么体现：[docs/09-thin-runtime.md](docs/09-thin-runtime.md)
5. 想改记忆：先读 [docs/08-memory.md](docs/08-memory.md) 的三条硬规则
6. 想改方法或加技能：[skills/README.md](skills/README.md)
7. 想运行可行性研究：[docs/10-first-workflow.md](docs/10-first-workflow.md)

## 7. 后续阶段

首轮完整可行性工作流包含 LIT、PLAN 和 EXP。DIAG、Paper Writer、跨任务记忆和自进化属于后续扩展。

### 兼容模式及基础检索

```bash
cd src
py -m scientist_core search --query "图神经网络如何提升节点分类" --limit 5
py -m scientist_core search --query "retrieval augmented generation" --limit 5 --translator none
py -m scientist_core init --task ../configs/example_task.yaml --runs-root ../runs
py -m scientist_core run --verbose --run ../runs/<run_id>   # run_id 用 init 的输出
py -m scientist_core validate --run ../runs/<run_id>
py -m scientist_core inspect ../runs/<run_id>

cd ..
py -m unittest discover -s tests -t .
```

`run` 现在会让 LIT 联网检索；没有网络或想只看状态机时用 `run --offline`。
中文问题会在检索前自动翻译成英文（Google → MyMemory），可用 `--translator none`
或 `SCIENTIST_TRANSLATOR=none` 关闭。

如果配置了本地 LLM，LIT 会先用它把口语问题整理成检索计划（专业术语、关键词、
子问题、各源查询式），失败则回退规则：

```powershell
$env:SCIENTIST_LLM_BASE_URL = "http://127.0.0.1:8080/v1"
$env:SCIENTIST_LLM_MODEL = "C:\models\Ling-3.0-tiny-q4_k_m.gguf"
$env:SCIENTIST_LLM_TIMEOUT = "180"
py -m scientist_core search --query "图神经网络如何提升节点分类" --limit 5
```

`SCIENTIST_LLM_MODEL` 用 llama-server `/v1/models` 返回的 id（通常是 gguf 路径）。
`SCIENTIST_LLM_MAX_TOKENS` 默认 1024；Ling 这类思考模型会以 `enable_thinking=false` 调用，
避免思考内容占满输出。

检索会跑 2–4 组查询，按 DOI/标题合并去重，再用关键词 IDF 覆盖度二次排序。
配置 LLM 后，LIT 还会用它从摘要生成 claim；`quality` 按同行评审/预印本/撤稿分级，
DOI + 摘要不再自动算 high。

证据数量足够后，PLAN 会检查“能不能支撑方案决策”，而不是只看文献数量：
至少一条支持/反驳证据，且 baseline / method / data / metric 全部覆盖。
不满足时会对 `max_deep_reads` 篇候选做深度阅读（默认 2）：
抓取 arXiv HTML / PDF 或 OA PDF，抽取 methods / baselines / datasets / metrics /
experimental_design / useful_methods / limitations。
只有 `status=ok` 的深读才算完成；失败会保留 `partial/unavailable` 并继续尝试其他候选，
仍不足则标注风险或请求人工，不会把“请求被处理”当作“深读成功”。

技能已经接入加载器，不再只是文档：

```powershell
py -m scientist_core skills list
py -m scientist_core skills show literature-review
```

LIT 的 query planner / claim extraction 会注入 `literature-review`，深度阅读注入
`experiment-design`；没有技能目录时自动跳过，不影响调用。

强制只用规则：`--planner rules`（或 `SCIENTIST_PLANNER=rules`）。

普通 run 与 run --offline 保留兼容行为。一次完整可行性研究需使用 --research，并通过 HypothesisPool 和研究树门禁核验。


想从任意目录运行，先在 `ai_scientist/` 下执行一次：

```bash
py -m pip install -e .
```
