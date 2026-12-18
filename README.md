# AI Scientist（可恢复科研闭环）

当前实证路线从研究问题和预算出发，经过文献检索、候选假设、预实验及确认实验，交付有核验依据的可行性报告。创新型选题的最近邻工作挑战与有界迭代仍是后续设计，[总体架构与开发实施文档](AI_Scientist_平台现有总体架构与开发实施文档.md)。架构参考 OpenScience 的薄运行时思路。[OpenScience](https://github.com/synthetic-sciences/openscience)

## 启动可行性研究

在项目根目录配置好 Python 环境和模型 API 后，启动研究只需运行这一条命令。首次安装和不使用 Conda 的 venv 步骤见[功能说明与上手指南](docs/10-first-workflow.md)。

~~~powershell
python -m scientist_core study
~~~

终端会先请你描述研究问题，再询问可选背景、时间预算、API 费用上限和结果保存位置。可选项按回车使用默认值。确认后，程序会自动创建本次研究文件夹，保存初始任务协议并检索文献，再由 Planner 路由到知识综合、实验优化、创新探索、论文复现、直接实验或数据探索。知识问题生成带出处的 `LITERATURE_ONLY` 报告。验证和复现任务沿用现有协议、Pilot 与 Confirmation 流程。创新探索会生成 3–5 条有文献引用的 Idea，对每条执行新颖性检索，最多修订两次，找不到足以判断重复的原文时保留候选，并注明新颖性待验证。系统对可行候选按顺序探测数据源。Planner 冻结首选方向后，系统先下载并审核数据，Supervisor 批准数据审计且 Planner 判为适用后，才设计 Pilot。首选方向的数据审核或协议修订失败时，系统尝试其余可执行候选。每个候选单独核验数据，同一协议字段最多自动退修四次。若没有合适数据源，实验分支转为基于文献的知识综合，不启动实验。模式和理由保存在 `plan/research_mode.json`，审查进度与来源记录保存在 `plan/innovation_discovery.json` 和 `plan/dataset_sources.json`，恢复时复用。

实验优化适合“在这个数据上尝试现有方法，找一个表现较好的方案”。Planner 设计多个候选及基线。系统用开发集比较预算内的 Pilot，为独立确认预留资源，再冻结一个候选。报告给出主要指标、与基线的差异和适用范围。候选沿用实验协议与科学主张核验，跳过新颖性审查。

研究预算按最长运行时间和 API 费用执行，模型调用次数保留在预算账本中供复核。训练单元数仍可在 `configs/feasibility_task.yaml` 中调整。

候选协议需要人工复核时，交互终端会列出待审候选。输入 `c` 填写该候选的意见，或输入 `x` 结束该候选。必填字段请亲自输入；标有“回车采用推荐”的字段可以采用显示的建议。输入 `/pause` 暂存退出。全部填完后输入 `y` 提交，或输入候选编号重填。在交互终端运行 `python -m scientist_core study --resume "运行目录"` 可以继续填写。无交互终端（批处理或评测脚本）时，可把与复核表单同构的答复写成 JSON，用 `--protocol-answers` 提交：`python -m scientist_core study --resume "运行目录" --protocol-answers answers.json`。草稿和提交记录保存在 `research/tree.json`，`总览.md` 供查看。Reviewer 把人工意见转换成结构化补丁，Manager 校验后直接更新表单绑定的草案。每轮复审都使用最新版本，具体的新问题可以继续提交人工决定。各轮草案、补丁和审核结果保存在候选的 `protocols/` 目录，协议批准后才进入实验。恢复时沿用已保存的修改；旧表单需有可核验的草案版本。

新建研究时默认允许 900 分钟、10 美元和 48 个实验单元，可在访谈中调小时间与费用。预计下一步超过余额时，交互终端显示所缺的时间、费用与单元数。输入 `y` 按显示的增量恢复，输入 `n` 终止；回车或无交互终端会保留检查点。每次需要再增加预算时会重新确认。

创新研究可自动尝试同一题目下已筛查的后备候选。提出新的派生分支或其他需要用户决定的路线时，研究会停在 `WAITING_HUMAN`。检查 `总览.md` 与 `research/tree.json` 后，用 `study --resume` 和 `--decision approve|stop` 确认。预算不足时，原 `task.yaml` 不变，使用 `--add-minutes`、`--add-cost-usd`、`--add-cells` 追加已确认预算，例如：

```powershell
python -m scientist_core study --resume "D:\研究结果\<run_id>" --add-minutes 30 --add-cost-usd 0.5 --add-cells 6
```

Supervisor 完整性/策略阻断不能用普通重试解除。完成人工复核和修复后，可通过 `--decision supervision-reviewed` 明确确认复核，再从保留的研究树继续。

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

审稿意见与草案版本保存在 `research/protocols/` 和各分支的 `H*/protocols/`。确定性检查验证数据、预算、指标定义和已批准评价器是否能执行；独立审稿判断评价方式是否适合假设。新指标先独立审核科学定义和原始数据要求。Pilot 采集真实产物后，Builder 准备适配器及计算实现，Validator 独立审查，Implementation Reviewer 批准后发布可执行绑定。确认实验启动前冻结 Pilot 已核验的绑定。历史公式按原注册摘要复用。详见[指标生命周期](docs/10-first-workflow.md#指标生命周期)。协议生成阶段同一协议位置最多自动修订两次，不同位置分别计数，意见未解决时该分支待处理，不判假设失败。Planner 和 Worker 均可提出有字段位置、原因和建议值的变更请求，经 Validator 批准后由 Manager 建立新版本；运行阶段相同字段原值到建议值的请求最多两次，第三次拒绝。结果开放后修改主要指标、数据或判定标准需人工处理。受阻分支的原因会写入总览，其他分支可以继续。正式运行绑定确定的协议版本和哈希。聚类可使用留出特征计算 silhouette，有参考标签时可以计算 ARI 或 NMI。

### 运行目录外的 Python 实验

正式 `study` 入口支持 `python.generated.v1`。输入一个可实证的问题，Planner 会根据证据和预算提出 3–5 个候选假设，并给出相应的公开数据、基线、算法、模型文件和评价规则。可以在背景里补充数据链接、目标列、官方划分或预算约束。系统保存下载记录和哈希，Worker 写出实际训练代码，预实验中每组训练代码失败后，默认根据运行日志最多修复 5 次。单次模型请求对可恢复错误最多重试五次，不可重试的 HTTP 错误会记录失败类别；候选因不可追加的资源条件受限会标为不可行，task 级时间、费用或实验单元预算耗尽会保留 ResearchTree 检查点并等待明确追加预算。Supervisor 的评价、暂存和提交会生成审计事件，不做自动重放。监督端用留出参考值独立计算指标，评价器、模型代码、Dossier 和评分记录都可以从本次运行的 `总览.md` 追溯。

可直接试跑公开 UCI 数据上的 NumPy 回归。这个示例使用已配置的模型编写代码，上限 1 美元。实际支出由端点单价和用量决定。

~~~powershell
python -m scientist_core demo generated
~~~

`demo pretrained` 演示公开小型 BERT 权重的冻结对照与微调，要求训练解释器安装 PyTorch、Transformers 和 safetensors。聚类与其他自定义方法使用通用 Python 后端。本地执行模式会优先复用满足依赖要求的已有环境，缺失依赖时在项目统一的 `environments/` 中准备并冻结虚拟环境；使用 Docker 执行模式时仍需先按[通用 Worker 运行环境](docs/10-first-workflow.md#通用-worker-运行环境)准备含所需依赖的本地镜像。

~~~powershell
$env:SCIENTIST_WORKER_IMAGE = "你的本地训练镜像名或 ID"
python -m scientist_core demo pretrained
~~~

内置数据由加载器按登记 ID 准备，如 `builtin:sklearn.digits`。公开数据可以提供标准 ID、名称或文件直链。系统查询独立数据目录及 UCI、OpenML、Hugging Face、Zenodo，按身份、许可和文件格式筛选。DA Worker 审核冻结的字段和文件，Supervisor 核验审核产物后进入 Pilot。数据格式、离线复用及真实网络验收见[数据集发现与下载](docs/11-dataset-discovery.md)。

```powershell
python -m scientist_core study --data "D:\我的数据\samples.csv"
```

在研究背景补充目标列和特征含义。平台把数据副本存到这次运行的 `inputs/dataset`，任务协议用校验和标识输入，Planner 用 `input:dataset` 引用。移动完整运行目录时保留该副本，继续运行无需原文件路径。旧的 `local:相对路径` 用法仍支持，路径需由用户在背景中声明，授权目录由各自的 `SCIENTIST_RESOURCE_ROOT` 提供。

新指标可以用执行器支持的评价配方、经过多组样例验证的数值公式，或由科学定义、数据采集要求与 Metric Builder 组成的通用指标生命周期生成。定义通过审核后，系统按输入契约汇总观测：已有评价输入由控制器提供，新观测由 Worker 保存到 `observations/`（JSON、CSV、NumPy、Parquet），控制器据此生成带路径、摘要、分组和种子的 `observation_manifest.json`，Builder 再依据实际产物生成 Adapter 与实现。指标实现继续经过独立 Validator 和 Implementation Reviewer。通用 Worker 可编写任意数量实验组的自定义 Python 实现，确认实验复用通过核验的源码、资源和环境。控制器保留源码、依赖版本、环境摘要、训练日志和预测哈希。独立 Supervisor 在宿主环境核验结果。

### 首次配置

依赖范围见根目录 `requirements.txt`。可使用已有 Conda 环境，也可按[上手指南](docs/10-first-workflow.md#3-不使用-conda-的安装方式)创建 Python 3.12 `venv`。

已有 `.env` 时直接编辑。首次配置时复制 `.env.example` 为项目根目录的 `.env`，填写接口地址、模型名及 `SCIENTIST_LLM_API_KEY`。文献提取、Planner 和 Worker 共用这一组模型配置。远程端点还需要在同一文件配置每百万输入和输出 token 的美元单价，供程序核对任务预算。本地零费用端点可以在访谈中把 API 预算填为 `0`。

应用默认使用仓库内置 Supervisor。需要自有评价器登记表时，可以设置 `SCIENTIST_SUPERVISOR_ROOT` 指向它的目录。分析组件的工作流见[分析指南](docs/04-error-analysis.md)。

### Planner、Worker 与 Manager 如何协作

- **Planner** 从带原文位置的文献证据提出候选、设计评估条件，结合本实验的指标方向、基线、可比 benchmark 和已核验数据判断下一步。
- **Worker** 在内置路线训练登记模型。在通用路线读取冻结的数据和资产，按协议为任意数量的实验组编写完整 Python 训练代码，可产出新的科研观测文件并在实际失败后按日志修复。系统优先复用满足依赖要求的已有 Python 环境；确需新环境时在统一目录 `environments/` 中构建独立虚拟环境并冻结版本。确认实验复用通过核验的源码、资源和环境。
- **Supervisor** 负责可信评价、产物核验和审计。确认实验沿用预实验的模型代码，在预留数据上重复验证。
- **Manager** 筛选可执行候选、分配预算和维护研究树。每个 VERIFIED run 依次产生 RunAssessment 和 ResearchDecision；Manager 校验目标、证据、预算与协议，再执行当前分支续跑或结束。跨方向切换和衍生假设进入 `WAITING_HUMAN` 后才可启动。

单次实验的人工入口是 `H*/runs/<run_id>/analysis/report.md`，系统恢复读取 `dossier.json`，确定性诊断事实位于 `analysis/error_analysis/analysis.json`。底层 Gate 与哈希审计继续保留。全树使用 `研究总览.md`、`research/tree.json` 和本次实验 Dossier。Writer 在可写作终态核对 `paper/writer_input.json` 所列源文件 hash 后写入草稿、claims 和 checklist。Markdown 是默认交付；标准化 LaTeX 在 `configs/feasibility_task.yaml` 开启后生成，`paper.template.tex` 是由核验来源确定性生成、不经过模型的审计基线，PDF 需在 `paper/` 内单独构建。

以下各节介绍项目架构与开发接口。

---

## 1. 这个框架要回答什么

不是「让模型写出一篇像论文的东西」，而是回答三个工程问题：

1. **可执行**：在预算和人工确认约束下，系统能否辅助完成文献检索、方案生成、实验执行、分析和报告？
2. **可核查**：报告里的每个结论/数字，能否沿着 `claim → 统计量 → 原始 run → 命令 → 环境` 一路追回去？
3. **可改进**：一次运行的失败能否变成下一次运行的具体改动，并且改动有评估、有回滚？

---

## 2. 阶段与当前实现边界

| 阶段 | 当前状态 | 主要行为与产物 |
|---|---|---|
| `LIT` | 已接入 | OpenAlex/arXiv 文献、深读与证据来源 |
| `PLAN` | 已接入 | Planner 路由、文献综合、创新 Idea 有界新颖性/可行性筛查、Top-K 来源探测、冻结并审计首选数据，生成唯一可执行分支 |
| `EXP` | 已接入 | Manager/ResearchTree、ProtocolManagement、Pilot/Confirmation、Supervisor、ErrorAnalysis 和 ResearchDecision |
| `DIAG` | EXP 内运行 | VERIFIED 后确定性 ErrorAnalysis 和 Planner 批准的受控 DA Worker 补充探索；不是独立 Agent 阶段 |
| `WRITE` | 已接入 | 哈希约束的 WriterInputPackage、Claim Registry 判定、证据约束报告、claims 和 checklist；可选 LaTeX 基线与最终稿 |
| `EVOLVE` | 占位 | 自进化和回归 A/B 尚未接入 |
| `MEM` | 占位 | 跨任务记忆读写尚未接入 |

`MEM` 和 `EVOLVE` 的设计文档保留在仓库中，但当前仍是占位阶段，不能描述为已经接入的执行路径。

各阶段的科研方法与领域经验以 Skill 形式沉淀在 `skills/`，运行时按阶段、任务领域和用途动态加载多个 Skill；编排层把「阶段契约 + 技能 + 本次输入路径」拼成一次调用，见 [skills/README.md](skills/README.md) 与总体架构文档第 24 章。

阶段与子服务之间用文件契约持久化检查点；同一 Manager 调用中的服务也可以使用类型化 Python 对象。持久化状态、原始运行和 Supervisor 回执仍通过 Schema 与 hash 复核，具体契约见 [schemas/](schemas/) 和 [docs/07-contracts.md](docs/07-contracts.md)。

---

## 3. 一次运行的主线

```text
task.yaml → LIT
             → PLAN intent routing
                ├─ KNOWLEDGE_SYNTHESIS → literature-only report
                ├─ INNOVATION_DISCOVERY → Innovation Frame → 2–4 张 Idea Card → 评分
                │                        → 展开当前首选 → 新颖性审查（最多两次实质修订）
                │                        → 可行性 → 来源验证 → 数据审计 → EXP
                ├─ SOLUTION_OPTIMIZATION → 2–4 张 Idea Card → 可行性初审 → 展开首选 → EXP
                ├─ EXPERIMENTAL_VALIDATION → Idea Card → 验证路径初审 → 展开首选 → EXP
                ├─ REPRODUCTION → 1–4 张 Idea Card → 复现初审 → 展开与忠实性审核 → EXP
                ├─ DIRECT_EXPERIMENT → 冻结用户指定的单一比较 → EXP
                └─ DATA_EXPLORATION → explicit human-input gate

EXP → reserve approved protocol → Worker → Supervisor VERIFIED
                               → ErrorAnalysis → optional approved DA Worker exploration
                               → RunAssessment → ResearchDecision
                               → Manager validates and applies within budget/protocol
                               → Pilot / Confirmation / next candidate / human decision

reportable tree terminal → hashed WriterInputPackage → evidence/number/claim gates → DONE
budget/component/supervision stop → resumable or approval-gated checkpoint
```

每次研究落在 `runs/<run_id>/`，阶段状态写在 `state.json`，Research Tree 和 Decision 事件写在 `research/tree.json`。每个失败有确定性 FailureTriage 分类。`BUDGET_PAUSED`、`COMPONENT_PAUSED` 保留 VERIFIED 结果，可在补预算或修复组件后恢复同一树；Supervisor policy/quarantine 违规会阻断。跨候选切换、派生研究方向必须用 `--decision approve|stop` 明确确认。门禁和产物路径见 [docs/10-first-workflow.md](docs/10-first-workflow.md) 与 [docs/04-error-analysis.md](docs/04-error-analysis.md)。

优化任务在 `plan/idea_pool.jsonl` 保存轻量方向，在 `plan/recommendation.json` 保存初审和推荐。`FEASIBLE` 优先于 `CONDITIONAL`，同档由 Reviewer 综合预计收益、成本和风险。全部受阻时以 `NO_FEASIBLE_IDEA` 暂停在 PLAN，具体原因见 `plan/hypotheses.md`。

首选方向展开并通过完整假设与科学主张校验后写入 `plan/hypothesis_pool.jsonl`，接着核验数据源并保存正式计划。恢复时复用已有检查点。已有完整假设或计划的旧任务继续沿用之前的产物。EXP 的 Pilot 与独立确认基于实际运行的候选，卡片初审分数只用于规划。

实验验证和论文复现沿用卡片池与推荐路径，初审分别检查原验证目标或复现忠实性，以及实验能否执行。创新任务把初审评分、已展开候选、审查和失败原因写入 `plan/innovation_discovery.json`，并以哈希关联卡片池。最高分候选失败后再展开下一张合格卡片，完成独立新颖性审查、来源验证及数据审计后，才将获选假设写入正式计划。

---

## 4. 相对 OpenScience 的取舍

| 维度 | OpenScience | 本框架 | 理由 |
|---|---|---|---|
| 运行时 | Hono server + Electron + SolidJS 工作台 | 单进程 CLI / Python 包 | 毕设不需要 UI 与多端，复核用文件即可 |
| Agent | 1 个 lead + Explore/Execute 子 agent | 1 个 lead，阶段内串行 | 先验证「流水线」是否成立，再谈并行 |
| 工具 | shell / LSP / MCP / 54 项科学能力 | shell、Python、HTTP 检索、文件 | 能力少但每个都记 provenance |
| 技能 | 数百个 skill 包 | 通用+领域 Skill 包 | 方法沉淀为 Skill，按阶段/领域/用途动态加载多个 |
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
├── skills/                    科研方法 Skill（通用实验设计/机器学习/预实验/论文方法抽取等）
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

首轮研究闭环现包含 LIT、PLAN、EXP 与基于证据包的 WRITE。DIAG 作为 EXP 内的验证后分析运行。跨任务记忆和自进化仍是后续扩展，不能视为已接通能力。

跨任务提交与推送按当前 Git 分支手动审查。失败分成科学结果、工程/组件、数据质量、预算与 Supervisor 策略边界。`TERMINATE_BRANCH` 会保留研究树并评估剩余候选，跨方向或衍生假设需用户批准。预算恢复可使用 `--resume` 加 `--add-minutes`、`--add-cost-usd` 和 `--add-cells`，追加额会单独 hash 绑定原始任务快照。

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

LIT 的 query planner / claim extraction 注入 `literature-review`，Deep Read 注入
`paper-method-extraction`；Planner 的假设生成与实验设计、ProtocolManagement 的实验审稿
按任务 domain 与用途加载通用 `experiment-design`、`machine-learning-experiment-design`
和 `pilot-experiment`。没有技能目录或没有匹配的领域 Skill 时自动跳过，不影响调用。

强制只用规则：`--planner rules`（或 `SCIENTIST_PLANNER=rules`）。

普通 run 与 run --offline 是面向开发和调试的兼容入口。日常可行性研究通过本页开头的交互命令启动。


想从任意目录运行，先在 `ai_scientist/` 下执行一次：

```bash
py -m pip install -e .
```
