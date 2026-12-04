# AI Scientist（简化骨架）

当前实证路线从研究问题和预算出发，经过文献检索、候选假设、预实验及确认实验，交付有核验依据的可行性报告。创新型选题的最近邻工作挑战与有界迭代仍是后续设计，[总体架构与开发实施文档](AI_Scientist_平台现有总体架构与开发实施文档.md)。架构参考 OpenScience 的薄运行时思路。[OpenScience](https://github.com/synthetic-sciences/openscience)

## 启动可行性研究

在项目根目录配置好 Python 环境和模型 API 后，启动研究只需运行这一条命令。首次安装和不使用 Conda 的 venv 步骤见[功能说明与上手指南](docs/10-first-workflow.md)。

~~~powershell
python -m scientist_core study
~~~

终端会先请你描述研究问题，再询问可选背景、时间预算、API 费用上限和结果保存位置。可选项按回车使用默认值。确认后，程序会自动创建本次研究文件夹，保存初始任务协议并检索文献，再由 Planner 路由到知识综合、创新探索、论文复现、直接实验或数据探索。知识问题生成带出处的 `LITERATURE_ONLY` 报告。验证和复现任务沿用现有协议、Pilot 与 Confirmation 流程。创新探索会生成 3–5 条有文献引用的 Idea，对每条执行新颖性检索，最多修订两次，再评估可行性；仅对前三条可行 Idea 探测数据源。Planner 冻结首选方向后，系统先下载并审核数据，Supervisor 批准数据审计且 Planner 判为适用后，才设计 Pilot。若没有合适数据源，实验分支转为基于文献的知识综合，不启动实验。模式和理由保存在 `plan/research_mode.json`，审查进度与来源记录保存在 `plan/innovation_discovery.json` 和 `plan/dataset_sources.json`，恢复时复用。

研究预算按最长运行时间和 API 费用执行，模型调用次数保留在预算账本中供复核。训练单元数仍可在 `configs/feasibility_task.yaml` 中调整。

知识综合完成后，可使用 `python -m scientist_core study --from-knowledge "<知识研究目录>"` 提出相关的实测问题。新研究沿用文献证据，从 PLAN 开始，并独立审核实验条件。可同时通过 `--data` 指定新研究的数据文件。

终端会打印研究目录和根目录的 `总览.md`。默认在项目的 `runs` 下按「日期编号_任务短标题」归档。短标题由已配置的模型生成，计入本次模型预算，无法生成时取研究问题的前段。编号用于区分同名任务，恢复时传完整研究目录。

~~~text
runs/
└── <日期编号>_<任务短标题>/
    ├── 总览.md
    ├── task.yaml
    ├── literature/
    ├── plan/
    ├── research/tree.json
    ├── H1/
    │   ├── 假设.md
    │   └── runs/
    │       ├── <预实验运行编号>/
    │       └── <确认实验运行编号>/
    └── H2/
        └── 假设.md
~~~

在 `总览.md` 可查看推荐、进展、批准回执和成绩，并按假设跳转。每个 `假设.md` 指向对应实验的协议和产物。每个 run 的预实验或确认实验类型也写在协议和总览中。旧任务继续使用原有路径 `research/feasibility.md` 和 `experiment/runs/`。

如果研究暂停，终端会显示原因和完整的继续命令。解决问题后复制该命令即可从原文件夹继续。已结束的运行也可以用同一命令查看摘要。

### 直接试跑本地训练

在项目根目录激活 `AIScientist` 环境后，从下面选一条命令。两种示例都在 CPU 上运行，由仓库内置 Supervisor 计算指标并核验提交。

~~~powershell
python -m scientist_core demo iris
python -m scientist_core demo diabetes
~~~

Iris 示例对比 KNN 与随机森林、标准化逻辑回归。Diabetes 示例对比岭回归与随机森林、决策树。示例使用预置假设和规则，省略在线检索和模型调用，可以直接检查训练及核验链路。结果默认保存在 `runs/demo` 下，终端会打印任务根目录下 `总览.md` 的完整路径。

当前预登记数据如下。项目通过安装在 Conda 环境中的 scikit-learn 加载数据，不会把这些数据复制到项目目录。

| 数据集 | 任务 | 基线 | 评价器 | 指标 |
| --- | --- | --- | --- | --- |
| Iris、Wine、Breast Cancer、Digits | 分类 | Iris 用 KNN，其余用逻辑回归 | `builtin.classification.v1` | Accuracy、Macro F1 |
| Diabetes | 回归 | 岭回归 | `builtin.regression.v1` | MAE、RMSE |

数据集、基线、候选方法和指标的登记表位于 [catalog.py](src/scientist_core/research/catalog.py)。监督平台的批准评价器清单位于 `src/scientist_core/supervisor/evaluators.yaml`，评价实现位于 `src/scientist_core/supervisor/evaluators/`。Iris 等内置小数据文件位于当前 Conda 环境的 `Lib/site-packages/sklearn/datasets/data/`。

### 实验协议如何审核

研究任务先锁定问题、预算和数据使用边界。每个候选进入调度前审核数据来源和评价规范，实验草案在拨付训练预算前审核对照、变量、划分与判定条件。确定性检查负责执行能力和已知指标定义，独立审稿模式负责判断实验是否能回答假设。审稿人可以向 OpenAlex 和 arXiv 查询独立文献，二者无结果时尝试 Crossref。查询遵循任务联网约束，审稿使用同一个模型预算。

审稿意见与草案版本保存在 `research/protocols/` 和各分支的 `H*/protocols/`。确定性检查验证数据、预算、指标定义和已批准评价器是否能执行；独立审稿判断评价方式是否适合假设。新指标可以由 Planner 用已支持的安全公式和预期样例定义，Rule Checker 重新计算样例，Review Agent 核对预期值的推导依据；无法核实时转人工处理。需要新算法或全局统计的指标，须先实现、测试并登记可信评价器。协议生成阶段同一协议位置最多自动修订两次，不同位置分别计数，意见未解决时该分支待处理，不判假设失败。Planner 和 Worker 均可提出有字段位置、原因和建议值的变更请求，经 Validator 批准后由 Manager 建立新版本；运行阶段相同字段原值到建议值的请求最多两次，第三次拒绝。结果开放后修改主要指标、数据或判定标准需人工处理。受阻分支的原因会写入总览，其他分支可以继续。正式运行绑定确定的协议版本和哈希。聚类可使用留出特征计算 silhouette，有参考标签时可以计算 ARI 或 NMI。

### 运行目录外的 Python 实验

正式 `study` 入口支持 `python.generated.v1`。输入一个可实证的问题，Planner 会根据证据和预算提出 3–5 个候选假设，并给出相应的公开数据、基线、算法、模型文件和评价规则。可以在背景里补充数据链接、目标列、官方划分或预算约束。系统保存下载记录和哈希，Worker 写出实际训练代码，预实验中每组训练代码失败后，默认根据运行日志最多修复 5 次。单次模型请求对可恢复错误最多重试五次，不可重试的 HTTP 错误会直接记录失败条件；重试耗尽时结束受影响方向。资源预估超出预算也会作为该方向不可行记录。Supervisor 的评价、暂存和提交会生成审计事件，不做自动重放。监督端用留出参考值独立计算指标，评价器、模型代码和评分记录都可以从本次运行的 `总览.md` 追溯。

可直接试跑公开 UCI 数据上的 NumPy 回归。这个示例使用已配置的模型编写代码，上限 1 美元。实际支出由端点单价和用量决定。

~~~powershell
python -m scientist_core demo generated
~~~

`demo pretrained` 演示公开小型 BERT 权重的冻结对照与微调，要求训练解释器安装 PyTorch、Transformers 和 safetensors。聚类与其他自定义方法使用通用 Python 后端。先按[通用 Worker 运行环境](docs/10-first-workflow.md#通用-worker-运行环境)准备含所需依赖的本地 Docker 镜像。

~~~powershell
$env:SCIENTIST_WORKER_IMAGE = "你的本地训练镜像名或 ID"
python -m scientist_core demo pretrained
~~~

内置数据由加载器按登记 ID 准备，如 `builtin:sklearn.digits`。公开数据可以在访谈背景中提供数据集名称或受支持平台的 HTTPS 文件直链，并注明目标列。Planner 在推荐前利用相关文献和 Hugging Face Hub 查找并探测候选文件。选中后，DA Worker 审计本次冻结的数据，Supervisor 核验审计产物，Planner 判断数据能否支撑预实验。每位成员也可以通过同一个命令选取各自的本地 CSV、JSON 或 JSONL 文件。

```powershell
python -m scientist_core study --data "D:\我的数据\samples.csv"
```

在研究背景补充目标列和特征含义。平台把数据副本存到这次运行的 `inputs/dataset`，任务协议用校验和标识输入，Planner 用 `input:dataset` 引用。移动完整运行目录时保留该副本，继续运行无需原文件路径。旧的 `local:相对路径` 用法仍支持，路径需由用户在背景中声明，授权目录由各自的 `SCIENTIST_RESOURCE_ROOT` 提供。

新指标可以用执行器支持的评价配方或经过多组样例验证的数值公式。当前公式仅适用于逐样本公式求均值；新算法、全局统计或需要额外标签的指标须接入经过测试和登记的可信 Evaluator。通用 Worker 在只读、禁网络的容器内运行，只可读取本组输入和冻结资产。控制器保留源码、依赖版本、镜像 ID、训练日志和预测哈希。独立 Supervisor 在宿主环境核验结果。

### 首次配置

依赖范围见根目录 `requirements.txt`。可使用已有 Conda 环境，也可按[上手指南](docs/10-first-workflow.md#3-不使用-conda-的安装方式)创建 Python 3.12 `venv`。

已有 `.env` 时直接编辑。首次配置时复制 `.env.example` 为项目根目录的 `.env`，填写接口地址、模型名及 `SCIENTIST_LLM_API_KEY`。文献提取、Planner 和 Worker 共用这一组模型配置。远程端点还需要在同一文件配置每百万输入和输出 token 的美元单价，供程序核对任务预算。本地零费用端点可以在访谈中把 API 预算填为 `0`。

应用默认使用仓库内置 Supervisor。需要自有评价器登记表时，可以设置 `SCIENTIST_SUPERVISOR_ROOT` 指向它的目录。分析组件的工作流见[分析指南](docs/04-error-analysis.md)。

### Planner、Worker 与 Manager 如何协作

- **Planner** 从带原文位置的文献证据提出候选、设计评估条件，结合本实验的指标方向、基线、可比 benchmark 和已核验数据判断下一步。
- **Worker** 在内置路线训练登记模型。在通用路线读取冻结的数据和资产，编写基线与候选的完整 Python 训练代码，执行并按日志修复。确认实验复用通过核验的源码、资源和依赖版本。
- **Supervisor** 负责可信评价、产物核验和审计。确认实验沿用预实验的模型代码，在预留数据上重复验证。
- **Manager** 筛选可执行候选、分配预算和维护研究树。科学判断默认由 Planner 提供，Manager 通过可替换的决策接口校验核验引用、实验阶段和状态迁移，再执行晋升、切换或终止。

以下各节介绍项目架构与开发接口。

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
7. 想运行可行性研究，见本页的[启动可行性研究](#启动可行性研究)。

## 7. 后续阶段

首轮完整可行性工作流包含 LIT、PLAN 和 EXP。DIAG、Paper Writer、跨任务记忆和自进化属于后续扩展。

### 开发调试与独立文献检索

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

普通 run 与 run --offline 是面向开发和调试的兼容入口。日常可行性研究通过本页开头的交互命令启动。


想从任意目录运行，先在 `ai_scientist/` 下执行一次：

```bash
py -m pip install -e .
```
