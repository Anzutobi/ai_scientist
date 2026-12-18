# AI Scientist 功能说明与上手指南

> **执行范围**：本文开头描述当前 `python -m scientist_core study` 研究路线。较早章节里的扁平 `experiment/` 演示仅作 legacy `run` 调试参考；科研事实与阶段入口以 `schemas/`、README 和本文当前工作流为准。

本文面向首次运行项目的同学，概括当前已接通的研究流程、输入与产物位置，以及不使用 Conda 的安装方式。它描述的是可运行的早期原型，不代表任意领域、任意模型和任意研究问题都已自动化。

## 1. 当前能做什么

`python -m scientist_core study` 从研究问题和资源预算开始，串起以下研究主线：

1. 检索 OpenAlex 和 arXiv 文献，整理摘要和证据。需要方法细节时尝试获取开放全文。
2. Planner 判断用户意图。创新探索综合证据并生成 3–5 条 Idea，对每条检索相关工作，最多根据审查意见修订两次。`ACCEPT` 仅表示当前检索证据下未发现明显重复，不证明绝对原创。通过初筛的 Idea 按可行性排序，只探测前三条的数据来源，随后冻结一个方向。
3. Manager 检查数据、指标、实验能力和预算，维护假设分支与运行状态。生成式实验的开放数据候选在推荐前进行可访问性和容量探测。
4. 协议管理流程验证可执行规则，并请独立审稿模式检查实验设计。需要修改时记录字段和意见，审核通过后才绑定新协议版本。
5. 创新探索在 PLAN 下载并冻结首选 Idea 的数据。DA Worker 在隔离环境中统计数据质量，Supervisor 核验审计产物。Planner 确认可用后，EXP 才设计 Pilot，随后进入协议审核与配对训练。确认实验沿用 Pilot 的数据和审核回执。无可用来源时转到文献知识报告，不启动 EXP。直接实验和登记式实验继续使用原有流程。
6. 仓库内置 Supervisor 独立计算指标、检查提交和审计实验产物。Planner 根据核验结果和[诊断报告](04-error-analysis.md)决定继续确认、切换假设或结束研究。

预实验目标为完整实验训练和评价样本数的 20%，分类抽样保留各类覆盖，样本不足会扩大预实验并记录原因。两组共享划分，正式测试集独立预留。Planner 会结合方法依据、样本规模、训练与核验记录决定是否做确认实验。打平或小幅落后也可以继续，正式结论仍以确认实验和原先约定的标准为准。

当前较成熟的可复现路径是 CPU 分类和回归实验。预登记实验目录见 [catalog.py](../src/scientist_core/research/catalog.py)。通用 Worker 当前面向受限的分类、回归和结构化预测契约，自定义数值指标也受限于执行器支持的安全配方。运行结束后会生成中文总览、假设状态、实验协议、训练记录和 Supervisor 核验记录。

项目尚未提供专门的长文本生成训练与故事质量评估流程。特别是“预训练模型经微调后，哪种模型生成的武侠或网文故事最好”需要生成任务数据、可复用的文本生成训练器和经过验证的文本质量评估协议。目前不能把通用 Worker 描述理解成该研究已经可端到端执行。

V1 也不能保证每个研究问题都能找到合适且开放的文献、数据或指标。证据门禁、数据约束、调用服务错误或资源预算都可能令某个分支停在待处理状态。失败运行本身是系统能力边界的记录，不代表科学假设已被否定。

## 2. 输入与配置

新任务通过访谈提供研究问题、领域、可选背景、最长运行时间、模型 API 费用上限和结果目录。也可以用 `--data` 选择本地 CSV、JSON 或 JSONL 数据。文件会复制到本次运行目录并记录 SHA-256，恢复运行时不依赖原文件路径。

开放数据支持 CSV、JSON 记录数组和 JSONL。自动检索使用 Hugging Face Hub 的公开仓库和关联文献中的文件链接，也支持用户提供白名单平台的直接下载链接。归档和 Parquet 未接入当前实验格式。候选来源集中写入 `plan/dataset_sources.json`，只有选中的数据才下载并在 `resources/manifest.json` 记录来源、大小、SHA-256 和时间。质量统计检查最多前 10,000 条记录，覆盖字段类型、缺失、标签分布、重复和明显的目标泄漏。总览链接到审核结果及 Planner 理由。

首次设置模型端点时，从 `.env.example` 复制项目根目录的 `.env`，填写：

```dotenv
SCIENTIST_LLM_BASE_URL=https://你的模型服务/v1
SCIENTIST_LLM_MODEL=模型名称
SCIENTIST_LLM_API_KEY=你的密钥
SCIENTIST_LLM_INPUT_USD_PER_MILLION=输入单价
SCIENTIST_LLM_OUTPUT_USD_PER_MILLION=输出单价
```

本地 HTTP 模型服务通常不需要 API key。费用单价按服务商公布的美元/百万 token 填写。真实密钥只保存在本地 `.env`，不要提交到 Git。

交互访谈提供任务级运行时间和费用上限。详细检索轮次、论文数量、训练单元和 Worker 修复次数可在 [feasibility_task.yaml](../configs/feasibility_task.yaml) 中调整。每个任务启动时都会保存不可变的 `task.yaml` 快照。改变研究问题或预算时应创建新任务。

## 3. 不使用 Conda 的安装方式

推荐使用 Python 3.12。AI Scientist 在 `pyproject.toml` 中声明支持 Python 3.10 及以上。

在 Windows PowerShell 的项目根目录执行：

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
python -m pip install -e .
```

若系统没有 `py` 启动器，可用 Python 3.12 的完整路径替换 `py -3.12`。PowerShell 执行策略阻止激活脚本时，不必更改系统策略，直接调用虚拟环境解释器：

```powershell
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pip install -e .
```

Linux 或 macOS 可使用：

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
python -m pip install -e .
```

`requirements.txt` 包含本项目与 SupervisorSystem 运行时共用的 Python 依赖范围。独立开发或修改 SupervisorSystem 时，它自己的 `requirements-lock.txt` 和 `environment.yml` 才是精确锁定环境的来源。安装依赖不会安装 PyTorch、Transformers 等大型训练框架。本地执行模式会先复用满足实验依赖的已有 Python 环境；确需新依赖时，在项目根目录统一的 `environments/` 中构建并冻结独立虚拟环境。使用 Docker 执行模式时再把协议允许的依赖装进训练镜像。主运行环境负责调度、准备资源和调用 Supervisor。

### 通用 Worker 运行环境

`configs/runtime.yaml` 默认使用 `worker_execution: local`。系统会先探测当前项目已有环境以及 `environments/` 中已经准备好的环境；现有环境满足导入和版本要求时直接复用。只有确有缺失且任务允许安装时，才在该统一目录下新建虚拟环境，并保存 `requirements.txt`、`requirements.lock.txt`、`environment.json` 和根目录的 `index.json`，方便查看、编辑和清理。离线任务不会联网安装依赖。

使用本机 Docker 的 Linux 容器模式。下面的 PowerShell 示例为 NumPy 和 SciPy 实验准备镜像，训练时使用已经准备好的本地镜像。

```powershell
@'
FROM python:3.12-slim
RUN pip install --no-cache-dir numpy scipy
'@ | docker build --tag scientist-worker:numerical -
$env:SCIENTIST_WORKER_IMAGE = "scientist-worker:numerical"
python -m scientist_core demo generated
```

镜像需提供 `python` 以及协议声明的依赖。运行时记录本地镜像 ID，确认实验要求同一环境。每组训练只挂载冻结的输入和授权资产，禁用网络并限制 CPU、内存、进程数和临时目录空间。镜像缺失时，通用实验记录执行条件不足。登记的 sklearn 后端使用原有 Python 环境。

聚类的 `target` 是可选的外部参考标签列，Worker 只收特征和种子。无标签实验可用 silhouette。有参考标签时也可使用 ARI 或 NMI。协议可冻结距离和是否按训练集统计量标准化。要比较的方法需预先定义簇数选择规则，以及如何为留出样本分配簇。

实验默认使用仓库内置的 Supervisor 和评价器。需要自有评价器时，可设置目录，其中包含 `registry/evaluators.yaml` 和 `src/evaluators/`。

```powershell
$env:SCIENTIST_SUPERVISOR_ROOT = "D:\项目\SupervisorSystem"
```

这个连接组件目前是源码目录集成，不是通过 PyPI 安装的包。

## 4. 启动、查看和恢复

确认虚拟环境已经激活、依赖安装完成，并配置了 `.env` 后，在项目根目录启动：

```powershell
python -m scientist_core study
```

访谈时先描述具体、可测量的问题。若有现成 CSV、JSON 或 JSONL 数据，可直接指定：

```powershell
python -m scientist_core study --data "D:\数据\samples.csv"
```

系统会打印本次运行文件夹。如果任务暂停，复制终端显示的继续命令，或运行：

```powershell
python -m scientist_core study --resume "D:\项目\ai_scientist\runs\完整任务目录名"
```

只查看状态和门禁时使用 `inspect`，校验已有产物时使用 `validate`：

```powershell
python -m scientist_core inspect "runs\完整任务目录名"
python -m scientist_core validate --run "runs\完整任务目录名"
```

试跑不需要联网检索的本地核验路径：

```powershell
python -m scientist_core demo iris
python -m scientist_core demo diabetes
```

这些演示使用固定假设和已登记评价器，适合检查本机 Worker、Supervisor 和审计链路，不等同于 Planner 发现新研究结论。

### 指标生命周期

Planner 先对照已登记指标的构念、适用条件和数据要求。需要新指标时，提交 MetricNeed 及带有全文原句的 MetricDefinitionProposal。Definition Reviewer 单独批准科学定义和数据采集要求。此时共享 Registry 显示该定义已批准，尚无可运行的绑定。

Pilot 按已冻结的数据要求运行。执行器对齐 Worker 预测与独立参考值，并在每个实验单元保存指标产物清单。Adapter 按字段语义和格式生成标准化输入，Evaluator 对每个种子和实验臂返回一个有限数值。随后按原方案比较配对种子的结果。

系统优先复用相同版本的实现。需要新增时，Builder 生成计算代码，Validator 对照科学定义、真实产物清单和 Adapter 独立审查。Implementation Reviewer 再审核登记内容。通过实际输入的隔离运行后，Registry 发布 READY 绑定，记录独立版本、摘要和审核引用。`LLM_REVIEWED` 表示定义和代码一致性审查。独立差分和性质测试可在此链路上扩展。

指标准备失败时，运行停在 `METRIC_PREPARATION_PENDING`，保留训练产物与具体原因。恢复时复用产物。缺少数值的测量保持待完成。Confirmation 冻结 Pilot 已核验的定义、计算实现和适配器，启动时再次核验。Supervisor 回执按实验单元保存实际分数、原始产物、Manifest 摘要、版本和验证等级。

动态 Python 指标沿用当前 Worker 执行环境（本地模式复用已有环境或 `environments/` 中冻结的虚拟环境，Docker 模式使用 `SCIENTIST_WORKER_IMAGE`）。新指标的原始观测可由 Worker 保存为 JSON、CSV、NumPy 或 Parquet 文件，经通用 Observation Manifest 进入 Builder 与 Adapter；不再限定为固定的几种内置字段。控制器仍会提供样本 ID、预测、参考值、概率、留出特征等已有评价输入。

## 5. 结果在哪里

默认根目录为项目内 `runs/`。每个 `study` 有一个独立目录，名称包含日期、序号和任务短标题：

```text
runs/
└── <日期编号>_<任务标题>/
    ├── 总览.md
    ├── task.yaml
    ├── gates/
    ├── literature/
    ├── plan/
    ├── resources/              # 创新方向选定后冻结的数据和来源清单
    ├── analysis/dataset_audit/ # PLAN 阶段 DA Worker 审计与 Supervisor 回执
    ├── research/
    │   ├── tree.json
    │   ├── llm_budget.json
    │   └── protocols/
    ├── H1/
    │   ├── 假设.md
    │   ├── protocols/
    │   └── runs/<实验运行编号>/
    └── H2/
```

建议先从任务根目录的 `总览.md` 查看推荐、状态、核验成绩和终止原因。`literature/` 保存检索与全文证据，`plan/` 保存文献综合、Idea 审查、数据来源候选、假设和推荐，`resources/` 与 `analysis/dataset_audit/` 保存创新方向在 Pilot 设计前冻结的数据及 DA Worker 审核，`research/tree.json` 保存分支状态及事件。`H*/protocols/` 保存审核意见和版本，`H*/runs/` 保存实验方案、Worker 代码、数据资源清单、预测、EvaluationRecord、ArtifactGate 回执和审计记录。失败或待处理原因还会写入相应 gate、审核 JSON 和总览。

本机数据、模型下载和任务结果位于 `runs/`，默认由 `.gitignore` 排除，不会跟随代码提交。

## 6. 运行状态如何解释

`FEASIBILITY_COMPLETE` 表示当前适用范围内已有可核验的确认性支持。`INCONCLUSIVE` 表示各研究分支结束后证据不足。`CONDITIONS_LIMITED` 表示候选受当前方法/数据执行能力限制。`BUDGET_PAUSED` 保留预算受限候选和原树，可在研究者确认追加时间、费用或实验单元后续跑。`COMPONENT_PAUSED` 保留已经 Supervisor 核验的结果；修复组件后恢复时只重试缺失的诊断或 Planner 判断，不重跑 VERIFIED Worker。`SUPERVISION_BLOCKED` 表示策略、协议或产物 hash 有违规，不能按普通重试继续。`WAITING_HUMAN` 表示等待研究者确认备选切换、派生假设或其他门禁。

恢复示例：

```powershell
python -m scientist_core study --resume "D:\研究结果\<run_id>" --decision approve
python -m scientist_core study --resume "D:\研究结果\<run_id>" --decision stop
python -m scientist_core study --resume "D:\研究结果\<run_id>" --add-minutes 30 --add-cost-usd 0.5 --add-cells 6
```

`approve` 只确认 Research Tree 中当前待批准的切换/派生决策，Manager 还会重验目标状态、预算和来源。附加预算作为增量与冻结 `task.yaml` hash 一起记录，原任务文件不改写。全局 `WAITING_HUMAN` 后未指定决策时，CLI 展示具体待处理项和可执行入口并保持暂停。

每个实验 run 的确定性 `analysis/analysis.json`、结构化 `analysis/dossier.json` 和人工优先 `analysis/report.md` 构成单次运行审查入口。当前 ArtifactGate 兼容期仍保留 `error_analysis/stats.json` 和若干 JSONL，Gate 与 `read_approved_analysis()` 会共同绑定 hash；这些迁移文件不是另一份科学事实源。整个研究可写作终态会生成 `paper/writer_input.json` 并进入 WRITE。

暂停后先打开总览和 `gates/`，再检查对应的 `literature/`、`plan/` 或 `H*/protocols/` 文件。系统会保留已核验结果和失败原因。任务输入快照固定后不能原位改问题或预算。

## 7. 当前限制与建议改进

- **文献检索和全文访问。** OpenAlex、arXiv、出版方 PDF 和模型 API 可能返回限流、访问拒绝、HTML 错误页或不兼容响应。当前会保留可用证据和失败状态，但没有统一的人机复核工作台，也没有针对争议文献的多来源人工确认界面。
- **审核与人工介入。** 候选协议暂停时在终端按字段复核。无交互终端时保留检查点；使用 `study --resume "运行目录"` 可续填，或把与复核表单同构的答复写成 JSON，用 `study --resume "运行目录" --protocol-answers answers.json` 提交。研究者可输入意见、采用标为可选的推荐值，或终止单个候选。提交后保留原话及来源，由 Reviewer 规范化意见、重新排序，再审核修订草案。
- **环境隔离和复现。** Worker 运行于本机进程，生成代码的执行依赖本机账户权限。默认没有容器级 CPU、内存、文件和网络隔离，也没有完整锁定 CUDA、驱动和跨平台依赖。受限任务应使用独立虚拟环境或容器，并记录模型、数据和依赖版本。
- **研究任务类型。** 当前主要面向机器学习分类、回归和有限结构化预测。故事生成、偏好评估、生物实验、物理仿真等任务需要专用 Worker、Evaluator、数据契约和领域审核策略。
- **科学结论质量。** Planner 提出和评价假设仍依赖模型判断。需要通过领域专家标注、基准任务、统计审查和多数据集复现，测量假设质量、审稿一致性、错误放行率及确认实验可靠性。
- **后续阶段。** 当前 `study` 交付到 EXP 和研究总览。通用编排器中的 DIAG、WRITE、EVOLVE、MEM 仍未形成此研究主线的完整交付流程。
- **调度与成本。** 当前单个活跃假设串行推进，费用按模型用量估算并记录。并行资源调度、精确的 GPU 费用计量和跨机器任务恢复仍待扩展。

项目架构和角色边界见 [README.md](../README.md) 与 [总体架构说明](../AI_Scientist_平台现有总体架构与开发实施文档.md)。文件组织、模块状态和通用编排器实现顺序见 [src/README.md](../src/README.md)。门禁、状态机和预算原则见 [docs/00-overview.md](00-overview.md)。字段和运行产物契约见 [docs/07-contracts.md](07-contracts.md)。协议审查、修订上限及 Amendment 机制见 [Protocol_Management_Design_v1.1.md](../Protocol_Management_Design_v1.1.md)。

## 8. 开发验证

在已安装依赖的环境中运行项目测试：

```powershell
python -m unittest discover -s tests -t .
```

测试覆盖状态机、Schema、检索和深读、研究树调度、协议审核、Worker 和 Supervisor 集成。通过自动化测试说明预设场景满足代码契约，不代表任意新领域的科研结论都已验证。
