# AI Scientist（简化骨架）

> 参考 [OpenScience](https://github.com/synthetic-sciences/openscience) 的「薄运行时（thin runtime）」思路，
> 为本科毕设设计的半自动、六阶段科研流水线。
>
> **当前状态：第 1–4 步 + DIAG 误差分析 + WRITE 论文模块（LaTeX/claims/图表）
> + 基础技能加载器 + 本地 Web 控制台。正式方案生成仍是 noop 占位；PLAN/EXP 另有可删除的
> 临时适配器（LLM 协议 / opencode 执行），见 `src/README.md` §3.2 与
> [docs/10-web-console.md](docs/10-web-console.md)。**
> 记忆只作为「有出处的参考」服务于检索与自迭代，不参与评分，也不进论文结论。
> 本系统不追求完全自主发现；关键方案变更、红线变更和最终交付由人工确认。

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
| 4 | `DIAG` | 误差分析 | 区分「实现错误 / 统计错误 / 科学负结果」，用坏例/好例归纳因子并给出只可提议的反馈 | `analysis/report.md`、`analysis/issues.jsonl`、`analysis/cases.jsonl`、`analysis/factors.jsonl` |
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
[DIAG] 完整性 → 描述统计 → 假设检验 → 敏感性 → 坏例/好例 → 因子 → 反馈提议
   │   issues.jsonl / cases.jsonl / factors.jsonl / stats.json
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
| 运行时 | Hono server + Electron + SolidJS 工作台 | 单进程 CLI / Python 包 + 本地只读控制台 | 不做远程工作台；浏览器只用于观察和触发本机 run |
| Agent | 1 个 lead + Explore/Execute 子 agent | 1 个 lead，阶段内串行 | 先验证「流水线」是否成立，再谈并行 |
| 工具 | shell / LSP / MCP / 54 项科学能力 | shell、Python、HTTP 检索、文件 | 能力少但每个都记 provenance |
| 技能 | 数百个 skill 包 | 7 个技能包 | 全部阶段方法沉淀为技能，按需加载 |
| 计算 | 本地 + SSH/Slurm/Modal | 本地进程（可选单机 GPU） | 复现优先，不做调度器 |
| 模型 | 75+ provider | 1 个 OpenAI 兼容端点 + 本地模型 | 白名单硬校验，避免静默换模型 |
| 评审 | 人工在工作台里看 | 门禁 + 5 类人工确认点（连续失败 / 付费或受限资源 / 协议修订 / 评估口径变更 / 最终交付） | 把「人看什么」固化成检查项 |
| 迭代 | 会话内自我修正 | 跨 run 的复盘 + 回归验证 | 改动可归因、可回滚 |

**明确不做**：多 agent 辩论、自动投稿、插件生态、远程集群、多租户/远程 Web 工作台、
付费全文抓取、在线学习/参数微调。Web 控制台只服务本机单人观察。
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
│   ├── 09-thin-runtime.md     薄运行时：定义与 OpenScience 的落点
│   └── 10-web-console.md      本地 Web 控制台：页面、API、安全边界
├── schemas/                   JSON Schema（task / evidence / plan / run / issue / proposal / memory）
├── skills/                    可执行技能（文献/方案/执行/分析/写作/迭代/记忆）
├── configs/example_task.yaml  任务配置示例
├── evals/tasks/               自迭代回归用的固定任务集
├── evals/exp_pilot/           EXP/DIAG 受控试点：小协议 + 固定脚本 + 验证脚本
├── runs/                      每次运行的产物（当前为空）
├── memory/                    跨 run 记忆库（episodic / lessons / patterns）
├── src/scientist_core/        状态机 / schema / 检索 / PLAN / 临时适配器 / CLI / Web 控制台
└── tests/                     契约、状态机、LIT、PLAN、临时适配器与 Web API 的单测
```

---

## 6. 阅读顺序

1. 想先看全貌：[docs/00-overview.md](docs/00-overview.md)
2. 想直接实现某个模块：读对应 `docs/0X-*.md` + `docs/07-contracts.md`
3. 想写论文的方法章节：`00` 的取舍表 + `07` 的指标定义 + `06` 的迭代协议
4. 想搞清「薄运行时」是什么、OpenScience 怎么体现：[docs/09-thin-runtime.md](docs/09-thin-runtime.md)
5. 想用浏览器看 run、门禁和产物：[docs/10-web-console.md](docs/10-web-console.md)
6. 想改记忆：先读 [docs/08-memory.md](docs/08-memory.md) 的三条硬规则
7. 想改方法或加技能：[skills/README.md](skills/README.md)

## 7. 下一步（按依赖顺序）

1. ✅ `task.yaml` → `state.json` 的骨架跑通（无模型调用，纯状态机）
2. ✅ 完整 schema 校验（jsonschema）+ 各 id 生成
3. ✅ `LIT` 接 OpenAlex + arXiv（检索阶段；交叉核对与 gap 综合待补）
4. ✅ `PLAN` 证据充分性 + 定向阅读 + 深度阅读（正式方案生成/预注册待做）
5. `EXP` 的 manifest/env.lock 与失败分类（临时 opencode 骨架已可切换）
6. ✅ `DIAG` 的统计、坏例/好例、因子与反馈（`SCIENTIST_DIAG_BACKEND=rules`，可选 LLM 叙述）
7. ✅ `WRITE` 的 claim 绑定、LaTeX 论文与图表（可选 `SCIENTIST_WRITE_NARRATOR=llm` 受约束润色）
8. `EVOLVE` 的复盘与回归验证——最后做，因为它依赖前五个阶段的产物质量

### 快速验证（第 1–4 步）

```bash
cd src
py -m scientist_core search --query "图神经网络如何提升节点分类" --limit 5
py -m scientist_core search --query "retrieval augmented generation" --limit 5 --translator none
py -m scientist_core init --task ../configs/example_task.yaml --runs-root ../runs
py -m scientist_core run --verbose --run ../runs/<run_id>   # run_id 用 init 的输出
py -m scientist_core validate --run ../runs/<run_id>
py -m scientist_core inspect ../runs/<run_id>
py -m scientist_core serve --runs-root ../runs --port 8800 --open

cd ..
py -m unittest discover -s tests -t .
```

浏览器打开 `http://127.0.0.1:8800` 后，可以看 run 列表、阶段门禁、历史、任务预算和
`experiment/` 产物；也可以从模板/粘贴 YAML 新建运行，后台运行或人审后继续。
左下角「配置」可以直接切换 PLAN/EXP/DIAG 后端、填写 LLM/OpenCode 参数（保存到
`configs/runtime.local.json`，已 gitignore），下一次运行生效；run 列表悬停或顶部垃圾桶
可以删除运行记录（运行中的 job 会拒绝删除）。环境变量仍可在启动前设置，两者等价。

`run` 现在会让 LIT 联网检索；没有网络或想只看状态机时用 `run --offline`。
中文问题会在检索前自动翻译成英文（Google → MyMemory），可用 `--translator none`
或 `SCIENTIST_TRANSLATOR=none` 关闭。

如果配置了本地 LLM，LIT 会先用它把口语问题整理成检索计划（专业术语、关键词、
子问题、各源查询式），失败则回退规则：

```powershell
$env:SCIENTIST_LLM_BASE_URL = "http://127.0.0.1:8080/v1"
$env:SCIENTIST_LLM_MODEL = "C:\models\Ling-3.0-tiny-q4_k_m.gguf"
$env:SCIENTIST_LLM_TIMEOUT = "180"
# 远程 OpenAI 兼容 API 时额外设置：
# $env:SCIENTIST_LLM_API_KEY = "<your-key>"
# 或从文件读取，避免 key 进 shell 历史：
# $env:SCIENTIST_LLM_API_KEY_FILE = "C:\path\to\scientist.key"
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

正式 PLAN / EXP 还在由其他人实现。需要先跑通 DIAG 时，可用临时适配器：

```powershell
$env:SCIENTIST_PLAN_BACKEND = "llm"       # 规则评估通过后，LLM 生成 protocol.json
$env:SCIENTIST_EXP_BACKEND  = "opencode"  # 校验协议哈希后启动 opencode
$env:SCIENTIST_OPENCODE_AGENT = "scientist-exp"
$env:SCIENTIST_OPENCODE_MODEL = "scientist-remote/chat"
$env:SCIENTIST_LLM_PLAN_MAX_TOKENS = "4096"  # 协议 JSON 输出预算，太小会截断
# $env:SCIENTIST_OPENCODE_AUTO = "true"   # 默认关闭；不要随手打开
```

PLAN 的 LLM 路径不是“无条件调用”：先由规则层判断 `search_sufficient + decision_ready`，
没有待处理阅读请求时才生成协议；失败只加 `PLAN-LLM` warn，保留占位产物。
实测：5 条证据、`decision_ready=true` 时 DeepSeek 生成 `protocol.json` + `plan.sha1`，PLAN PASS。

临时适配器仍遵守原有边界：协议过 schema、`evidence_refs` 必须存在、EXP 不能改
`task.yaml` / `plan/`，只写 `experiment/`，并把 opencode 输出存到
`experiment/agent_trace.json`。用法与门禁见 [src/README.md](src/README.md#32-临时-plan--exp-适配器可删除)。

### EXP 为什么默认是 `stub`？怎么接 LLM

`SCIENTIST_EXP_BACKEND` 只有两个值：

| 值 | 行为 |
|---|---|
| `stub`（默认） | 空实现：返回 PASS、不写 `experiment/`；用于离线/CI 跑通状态机 |
| `opencode` | 真正的 LLM 执行路径：由 opencode 调模型（DeepSeek / 本地 Ling 均可）在 run 目录里执行协议 |

没有“纯 chat 的 EXP”后端，因为 EXP 必须**真的执行代码并留下 raw**；让 LLM 直接返回
`manifest`/数字会把结果变成编造。opencode 提供工具循环与权限边界，外层 stage 只校验产物。

**最稳的试法：受控试点**（固定脚本 + 窄 prompt + 专用 `scientist-exp` agent）：

```powershell
$env:SCIENTIST_LLM_API_KEY = "<your-key>"
py evals\exp_pilot\run_pilot.py --trials 1 --timeout 240
py evals\exp_pilot\run_diag.py
```

预期：EXP 约 10 秒 PASS（raw 3 行 + manifest + env.lock），DIAG 15 项门禁 PASS。

**主流水线**需要模型 provider 和受限 agent。本机全局配置
`~/.config/opencode/opencode.jsonc` 已加入：

```text
provider scientist-remote/chat → https://api.deepseek.com/v1, modelID deepseek-flash
agent    scientist-exp         → 只读协议/任务，只写 experiment/，只运行 py experiment/*
```

切换方式（重启 `scientist_core serve` 后生效，Web 左下角会显示 `EXP opencode`）：

```powershell
$env:SCIENTIST_EXP_BACKEND   = "opencode"
$env:SCIENTIST_OPENCODE_AGENT = "scientist-exp"
$env:SCIENTIST_OPENCODE_MODEL = "scientist-remote/chat"
$env:SCIENTIST_LLM_API_KEY   = "<your-key>"   # 也可以用 SCIENTIST_LLM_API_KEY_FILE
$env:SCIENTIST_OPENCODE_TIMEOUT = "300"
```

注意：主流水线还需要 `plan/protocol.json`（`SCIENTIST_PLAN_BACKEND=llm` 或外部生成）、
run 目录里有数据，以及一条**明确的固定命令**；否则 agent 会把步数花在探索上。
因此当前推荐先用试点验证 LLM 执行链路，主流水线的固定命令支持（`SCIENTIST_EXP_COMMAND`）
是下一步。

强制只用规则：`--planner rules`（或 `SCIENTIST_PLANNER=rules`）。

预期：`run --verbose` 里 `LIT` 为 `WARN`（交叉核对/gap 待办），`PLAN` 为 `WARN`（方案生成仍是占位，
或证据不足触发 `[plan] insufficient evidence -> targeted reading round 1`），其余阶段 `PASS`；
`validate` 输出 `task 1 item(s)`、`evidence N item(s)` 与 `schema validation: OK`；测试全部通过。

## 8. 如何验证误差分析（DIAG）

DIAG 的验收分两层：**门禁/契约**（可自动跑）与**内容合理性**（需要人看）。
下面从最快到最细。

### 8.1 一键验收（推荐先跑）

```powershell
# 在 ai_scientist/ 下
py evals/exp_pilot/verify_diag.py

# 连同 LLM 因子叙述一起验（需要已配置 SCIENTIST_LLM_*）
py evals/exp_pilot/verify_diag.py --llm
```

脚本会把 `evals/exp_pilot/` 的 `task.yaml`、`plan/`、`experiment/` 复制到**临时目录**，
不改动试点本身，然后跑 `DiagStage` 并检查 10 项；加 `--llm` 时多一项叙述检查
（默认 10/10，加 `--llm` 为 11/11）。预期输出（`--llm`）：

```text
DIAG verification

[ok  ] fixture           pilot inputs copied to a temp run
[ok  ] verdict           PASS
[ok  ] gates             15 checks
[ok  ] artifacts         all present
[ok  ] schemas           issue/case/factor valid
[ok  ] cases             bad=3, good=3
[ok  ] factors/feedback  1 factor(s), proposal-only
[ok  ] frozen inputs     experiment/ and plan/ unchanged
[ok  ] confirmations     human edit preserved
[ok  ] negative result   scientific=negative, not rerun
[ok  ] llm narration     {"used": true, "changed_fields": 6}

11/11 checks passed
```

每项检查证明什么：

| 检查 | 证明什么 |
|---|---|
| `verdict` | 15 项 DIAG 门禁全部通过，`derive_verdict` 返回 `PASS` |
| `gates` | 不是空跑：门禁数量与 `docs/04` 一致 |
| `artifacts` | `report/stats/issues/cases/factors/confirmations` 都落盘 |
| `schemas` | `issues/cases/factors` 每行都过 `schemas/*.schema.json` |
| `cases` | 坏例与好例都存在，且都有可复现的 `selection_rule` 与证据路径 |
| `factors/feedback` | 每个因子有 `supports + controls + falsification`；状态是 `exploratory`；反馈是 `proposed/no_action`；`human_confirmed=false` |
| `frozen inputs` | `experiment/` 与 `plan/` 的字节内容前后完全一致（DIAG 没有越界写入） |
| `confirmations` | 人工写过的 `confirmations.md` 不会被重跑覆盖 |
| `negative result` | 人为把指标改到基线以下时，产出 `scientific + negative`，且 `retryable=false`、`needs_rerun=false` |
| `llm narration` | LLM 可用时只改措辞、不改状态；不可用时跳过或软回退 |

### 8.2 看实际产物

```powershell
py evals\exp_pilot\run_diag.py
```

产物在 `evals/exp_pilot/analysis/`（该目录已加入 `.gitignore`，可随时删除重跑）：

| 文件 | 重点看什么 |
|---|---|
| `report.md` | 10 个小节：数据质量 → 描述统计 → 前提 → 主检验 → 敏感性 → 坏例/好例 → 因子 → 反馈 → 问题 → 说明 |
| `stats.json` | `primary_metric`、`completeness.ok`、`assumptions[0].test/fallback`、`hypotheses[].effect_size/ci95/p_value/outcome`、`correction.ok`、`sensitivity.stable`、`narrative.used` |
| `cases.jsonl` | `kind` 必须是 `bad`/`good`；`source` 能定位到 cell/seed/raw 行；`selection_rule` 可复现；`exploratory=true` |
| `factors.jsonl` | 每个因子有 `supports`（坏例）和 `controls`（好例）、`falsification`；`status=exploratory`；`feedback.status` 只能是 `proposed/no_action`；`requires_plan_revision` 是否合理 |
| `issues.jsonl` | `root_cause` 是问题级分类；`scientific` 必须带 `negative/inconclusive`；`needs_rerun=true` 必须带 `rerun_cells` |
| `confirmations.md` | 空表；这是给人填的，DIAG 不自动写 |

快速抽查：

```powershell
Get-Content evals\exp_pilot\analysis\stats.json -Raw | ConvertFrom-Json |
  Select-Object primary_metric, @{n='hypotheses';e={$_.hypotheses | Select-Object id,outcome,p_value}},
                @{n='narrative';e={$_.narrative}}
Get-Content evals\exp_pilot\analysis\factors.jsonl | Select-Object -First 1
```

### 8.3 验证「负结果不会被重跑到显著」

`verify_diag.py` 已包含这项检查。手动做法：

1. 复制试点到一个临时目录（不要改原目录）；
2. 把 `experiment/raw/c01.jsonl` 的 `metrics.macro_f1` 改成低于 `baseline_metrics.macro_f1`；
3. 跑 `DiagStage`（或 `run_diag.py` 指向该目录）；
4. 预期：`issues.jsonl` 出现 `root_cause=scientific`、`scientific_outcome=negative`、
   `retryable=false`、`needs_rerun=false`；`stats.json` 的 `outcome=not_supported`；
   `report.md` 如实写负结果，不出现「再跑一次直到显著」的建议。

### 8.4 验证 LLM 因子叙述

```powershell
$env:SCIENTIST_LLM_BASE_URL = "https://api.deepseek.com/v1"
$env:SCIENTIST_LLM_MODEL    = "deepseek-chat"
$env:SCIENTIST_LLM_API_KEY  = "<your-key>"
# 或 $env:SCIENTIST_LLM_API_KEY_FILE = "C:\path\to\scientist.key"

py evals\exp_pilot\verify_diag.py --llm
```

检查三件事：

1. `stats.json#/narrative.used` 为 `true`，并给出 `changed_fields`；
2. `factors.jsonl` 的 `statement/mechanism/falsification` 被改写，但
   `status/supports/controls/confidence/human_confirmed` 不变；
3. 关掉 LLM 环境变量再跑，`narrative.used` 为 `false`，因子文本回退到确定性版本，
   **门禁仍然 PASS**。

保护规则：改写文本如果丢失原文数字（如 `3/3`、`28%`），该字段会被拒绝并回退；
LLM 返回 `adopted`、`confirmatory` 等越权字段会被忽略。

### 8.5 验证 Web「分析」页

```powershell
py -m scientist_core serve --runs-root runs --port 8800 --open
```

打开一个已经跑到 `DIAG` 的 run，点「分析」，或直接访问：

```text
http://127.0.0.1:8800/#analysis
```

页面应显示：统计卡（主指标/坏例好例/因子/问题）、主检验表、坏例/好例表、
因子与反馈卡片、问题表、可折叠的 `report.md`。没有 `analysis/` 时显示空状态，不报错。

### 8.6 PASS 的含义与边界

- 门禁 PASS 只证明**流程与契约**成立：有输入、统计量、证据链、坏例/好例、因子、反馈，
  且没有越界写入；它**不证明**科学结论为真。
- 试点 3 个 seed 的指标完全相同（零方差），所以配对 t 不可用，DIAG 回退符号检验，
  `p=0.25`，如实报 `inconclusive`。这正是预期行为，不是失败。
- 想看「supported」路径，用 `tests/test_diag.py` 里 5 个 seed、差异有波动的 fixture，
  或换一份真实有波动的 raw。

### 8.7 常见失败与处理

| 现象 | 原因 | 处理 |
|---|---|---|
| `DIAG-COMPLETE=false` | manifest/raw 缺失、run 数与 manifest 不一致、协议哈希不匹配 | 回 `EXP` 补跑或修 manifest |
| `DIAG-CASES=false` | 没有好例、或 raw 没有逐样本记录 | 在实验脚本里记录 `y_true/y_pred/score` |
| `DIAG-EFFECT=false` | 没有假设、缺效应量或 CI | 检查 `protocol.hypotheses` 与统计回退 |
| `DIAG-CORRECTION=false` | 多个假设但 protocol 没写校正方法 | 在 `statistics.correction` 写 `holm`/`bh` 或说明为何不需要 |
| `DIAG-FACTORS=false` | 有坏例但没有对照好例 | 补好例；不要用同一案例冒充对照 |
| `narrative.used=false` | LLM 未配置、超时、返回非法 JSON、数字被改写 | 看 `stats.json#/narrative.reason`，修环境或忽略（不影响门禁） |

## 想从任意目录运行

先在 `ai_scientist/` 下执行一次：

```bash
py -m pip install -e .
```
