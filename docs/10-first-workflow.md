# 首轮可行性研究

## 角色与边界

| 角色或模块 | 职责 |
| --- | --- |
| Planner | 组织查询，综合文献，提出 H1–H5 候选，给出科学推荐，设计实验，并分析 Supervisor 核验后的结果。不同模式共用同一个 DeepSeek/OpenAI-compatible endpoint 和 API key。 |
| Paper Enrichment | 调用现有全文深读模块，为方法、baseline、数据集和指标保留逐字段原文引句与章节或页码；字段未知时标出缺项。它是服务模块，不是独立 Agent。 |
| Manager | 作为确定性程序维护 Research Tree、候选状态、预算、Run 和终止规则。Manager 自己不调用模型，也不替 Planner 判断科学价值。 |
| Worker | 用同一模型 endpoint 为预先登记的实验生成两组 KNN 模型构造代码，源码限定为当前登记 sklearn 构造器，经 AST 白名单和方法参数核验后训练。训练目录只有训练标签与评估特征，没有评估标签。 |
| Supervisor | 通过本地 SupervisorSystem 的 ToolGateway、PolicyEngine、登记 Evaluator、ArtifactGate 和 Ledger 执行评价、批准或隔离结果。 |

正常流程为研究问题和预算 → LIT 检索 → Paper Enrichment → Planner 综合与提出假设 → Manager 筛选并选择单一活跃假设 → Planner 设计 Pilot → Manager 预留资源 → Worker 训练基线与候选 → Supervisor 可信评价并批准产物 → Planner 评估 → Manager 更新进展树。Pilot 有达到预设效果阈值的信号时，系统申请预留确认集上的确认实验。确认结果足够积极则以 FEASIBILITY_COMPLETE 结束。没有候选、依据或预算时系统记录 INCONCLUSIVE 或 BUDGET_EXHAUSTED，不会伪造成功。

Paper Writer、论文和图表、自进化以及跨任务经验记忆不属于本轮毕业设计交付范围。

## 当前可执行实验

V1 研究 Worker 注册了 sklearn.iris 的三分类模板、knn.raw 基线、标准化、距离加权和两者组合。Primary 与 secondary metrics 为 accuracy 和 macro_f1。监督端复用现有 builtin.classification.v1。

这条路径可测通研究计划、假设、配对实验、真实训练、可信评价、审计和进展树。Iris 上的方法比较只是端到端系统测试。完成运行不证明特定研究方法有普适创新。新增数据集或算法前，需要按相同调用契约添加固定 Worker 适配并由 Supervisor 核验。

未安装 Docker。Worker 只运行登记分类模板、受限的模型构造表达式和有时间上限的子进程，不执行任意命令。此配置没有容器级 CPU、内存、文件系统与网络隔离能力。

确认实验固定留出一部分数据，然后在该集合上重复不同训练划分。结果是限定 Iris 数据集和本次拆分的可行性证据，不能代替多数据集验证。预算耗尽前若未满足晋升条件，会明确报告不确定结论。

## 环境和 API

从项目根目录激活复用的 Conda 环境，按需安装研究实验依赖，并为项目创建私有配置副本。

~~~powershell
conda activate AIScientist
python -m pip install -e ".[research]"
Copy-Item .env.example .env
Copy-Item configs/feasibility_task.yaml runs/my-feasibility-task.yaml
$env:SCIENTIST_SUPERVISOR_ROOT = "E:\本科毕设\SupervisorSystem"
~~~

如果项目根目录的 .env 已存在，编辑现有文件即可。运行 Planner、摘要/全文抽取和 Worker 的模型调用共用以下三个变量。真实密钥只写入这个被 Git 忽略的文件。

~~~dotenv
SCIENTIST_LLM_BASE_URL=
SCIENTIST_LLM_MODEL=
SCIENTIST_LLM_API_KEY=
~~~

填写研究问题、领域、预算和数据约束。远程 API 需要填写当前模型的最高适用单价，单位为每百万输入或输出 token 的美元。

~~~dotenv
SCIENTIST_LLM_INPUT_USD_PER_MILLION=
SCIENTIST_LLM_OUTPUT_USD_PER_MILLION=
~~~

有连接配置但没有远程 API key 时，系统不会向 HTTPS 远程端点发请求。本地 HTTP 服务允许不配置 key。任务模板明确把 no_paid_apis 和 must_use_local_model 设为 false，研究的限额仍取自任务 YAML。

## 启动与恢复

~~~powershell
python -m scientist_core init --task runs/my-feasibility-task.yaml --runs-root runs
$run = "runs\这里替换为 init 输出的目录名"
python -m scientist_core run --research --verbose --run $run
python -m scientist_core inspect $run
python -m scientist_core validate --run $run
~~~

若终端提示 WAITING_HUMAN，先查看当前 gates 下的检查结果。修正密钥、服务或项目路径后执行 resume --run $run，再运行 run --research --verbose --run $run。任务问题和预算以 init 时的快照为准，调整后请创建新运行。已核验实验可以通过审计哈希检查点恢复。未完成的监督调用会被视为失败，Manager 在额度允许时为重试生成新的实验节点和运行 ID，并保留旧产物。

研究命令只有在可行性条件满足并写出 FEASIBILITY_COMPLETE 时返回成功。出现 INCONCLUSIVE、BUDGET_EXHAUSTED、缺少 Supervisor 或 API 配置、全文字段不足等情况时，会保留可检查的状态并以非零状态提示。

## 重要产物

- literature/paper_evidence.jsonl 保存带引文和位置的 PaperEvidence。无法确认的字段保留为 unknown。
- plan/literature_synthesis.json、hypothesis_pool.jsonl 与 recommendation.json 保存 Planner 的文献综合、候选假设和科学推荐。
- research/tree.json 保存活跃假设、预算、实验节点、核验结果、Planner 分析和状态转换事件。
- research/llm_budget.json 保存跨 Planner 和 Worker 模式共用的模型调用数与保守费用预留。
- experiment/runs/ 保存研究方案快照、Runtime Protocol、数据/代码哈希、预测、EvaluationRecord、ArtifactGate 回执、监督审计和实验环境。
- research/feasibility.md 汇总核验结果、终止原因、有限的适用范围与局限。
- DIAG、WRITE、EVOLVE、MEM 不包含在本次研究运行中。

集成测试用固定的文献输入和模型响应驱动 CLI，同时执行真实的 CPU Iris 训练，并调用 SupervisorSystem 的分类 Evaluator、ArtifactGate 与 Ledger。

~~~powershell
python -m unittest discover -s tests -t .
~~~
