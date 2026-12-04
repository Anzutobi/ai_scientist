# AI Scientist 平台现有总体架构与开发实施文档

> **文档版本：** V1.1
> **设计基准日期：** 2026-12-04
> **代码现状核查：** scientist_first_workflow，截至 c7b809b。创新型选题流程是目标设计，尚未接入运行代码。
> **目标：** 在现有 `ai_scientist` 文献检索/方案评估平台和 `SupervisorSystem` 运行时监督原型的基础上，逐步建设一个高度自主、优先追求科学发现并保留实证验证能力的 AI Scientist 平台。
> **设计原则：** 少量 Agent、明确的数据契约、由 Manager 管理研究进展树、由 Planner 负责科学决策、由 Supervisor 控制可信执行。

---

## 0. 文档阅读说明与现状边界

本文分为三类内容：

- **现有能力：** 按上述代码基线核对 ai_scientist 源码、Schema 和测试。SupervisorSystem 的实现以其对应版本源码为准。
- **目标设计：** 本文为后续平台提出的整体架构、职责、数据结构和运行流程。
- **待开发项：** 当前未实现或仅有 Schema、占位代码和设计意图的功能。

文中明确区分现状和目标。架构方案、建议的状态、产物与验收项不得误读为已经实现。

### 0.1 最终系统定位

系统的输入尽量简化为：

1. 人类提出一个研究领域问题或研究目标；
2. 人类给出资源预算和不可违反的外部限制；
3. 系统自主完成文献分析、假设提出、研究方向选择、实验设计、实验执行、结果核验、后续研究决策和论文生成。

系统目标不是保证每次都能得到性能提升或发表级论文，而是：

- 尽可能找到有价值且可执行的研究方向；
- 对明确要求创新研究的问题，先通过相关工作检索、相似工作挑战和有界迭代形成有证据支撑的暂定新颖方向，再进入数据与实验准备；
- 在预算范围内高效检验研究假设；
- 对性能提升进行公平、重复和可追溯的验证；
- 即使性能没有提升，也尽可能保留有价值的负面结果、机制证据和适用边界；
- 确保进入后续研究和论文的结果来自可追溯、经过核验的实验产物。

### 0.2 核心架构决策

本版本正式采用以下设计：

1. **Research Planner 是唯一的科学决策 Agent。** 它在不同工作模式下承担文献综合、假设生成、实验设计、实验结果分析和后续研究建议，不另设独立 Result Analyst。
2. **Experiment Manager 是程序化的研究控制器。** 它维护 Research Tree、状态、预算、队列、重试、晋升、回退和终止条件，不承担自由形式的科学推理。
3. **Worker 是实验实现 Agent。** 它根据 ExperimentSpec 编写代码、执行实验、查看日志并提交产物。
4. **Supervisor 是独立的可信执行与结果准入层。** 它复用现有 `SupervisorSystem` 的 ToolGateway、PolicyEngine、Evaluator、ArtifactGate、Ledger 等组件；不成为第二个科研编排器。
5. **Paper Writer 只在研究任务进入终止/收尾状态后启动。** 它依据获批实验产物、EvaluationRecord、FindingRecord 和文献证据撰写论文，并核对主张与证据。
6. **不设置独立 PilotValidator Agent。** 预实验设计由 Planner 生成；Manager 做预算和状态检查；Supervisor 做协议和运行时策略检查；Executor 做确定性的工程 Preflight。它们都是程序模块或现有角色的职责，不新增 Agent。
7. **预实验只保留一个 Pilot 阶段。** Pilot 内部既可做工程 Preflight，也可执行有限预算的科学对照实验，但不将它们拆成两个 Agent 或两个完整研究阶段。
8. **默认单活跃假设、单 GPU 实验串行执行。** 可保留多个文本候选假设，但默认只激活一个研究分支；后续根据资源能力扩展有限并行。
9. **现有 `ai_scientist` 是主平台和唯一科研编排器。** `SupervisorSystem` 作为运行时监督依赖/适配服务接入，不再另建一套并行 Orchestrator。

10. **创新型研究先通过有证据支撑的选题门禁。** IdeaCandidate 的最近邻挑战、暂定新颖性与预算评估完成后，再筛查数据来源。Manager 选定候选后，系统才冻结正式数据并启动实验。

---

# 1. 两个现有项目的能力盘点

## 1.1 `ai_scientist` 当前实现

截至 2026-12-04 的代码基线，当前平台已经能够：

- 将研究问题转换为检索查询；
- 使用 OpenAlex 和 arXiv 等来源检索候选论文；
- 对候选论文去重、排序并保存元数据；
- 从标题或摘要抽取文献论断（claim），保留出处和质量等级；
- 评估文献检索是否充分，以及是否具备下一步方案决策所需的信息；
- 在证据缺口存在时请求补充检索；
- 对可访问的 HTML、arXiv HTML 或开放 PDF 进行全文深读；
- 在深读结果中抽取 methods、baselines、datasets、metrics、experimental_design、useful_methods 和 limitations；
- 使用 CLI、run state、阶段门禁、运行历史和 Schema 校验推进任务；
- 在 PLAN 由 Planner 将请求分类为知识综合、探索分析或实验验证，并为知识综合生成带文献引用的 LITERATURE_ONLY 报告；
- 在受控实验路线中由 Manager 建立候选研究树，审查协议，安排 Pilot/Confirmation，并通过 Supervisor 核验。

当前阶段接入情况：

| 阶段 | 当前状态 | 当前实际行为 |
|---|---|---|
| LIT | 已接入 | 多源检索、候选排序、claim 抽取、证据整理、补查和全文深读 |
| PLAN | 部分接入 | Planner 意图分类、知识报告或实验假设规划、补查/深读与部分协议审核；没有相似工作挑战和候选点子新颖性迭代。探索分析模式目前暂停等待，未接入分析 Worker |
| EXP | 已接入研究闭环 | Manager 初始化研究树，按候选进行资源/评价审核，运行登记式或生成式 Worker，支持 Pilot、Confirmation 和 Supervisor 核验；不是创新度审查器 |
| DIAG | 部分/占位 | 实验结果分析主要在 EXP 的 Manager/Planner 闭环内；独立 DIAG 尚未接入标准误差分析 |
| WRITE | 部分接入 | 知识综合路线可写知识报告；实验论文草稿和完整 Claim-to-Evidence 写作尚未实现，正式实验研究目前在 EXP 结束 |
| EVOLVE | 占位 | 自我改进、回归 A/B 和回滚尚未实现 |
| MEM | 占位 | 跨次研究记忆的读写尚未接入 |

当前没有 NOVELTY_DRIVEN_DISCOVERY 研究模式。实验路线的 HypothesisSpec 有 novelty_gap 和文献引用字段，但这些字段是 Planner 生成的主张，不等于系统已经检索最近邻工作、核验重叠或迭代修订选题。候选规划会较早绑定具体 generated_plan 数据与指标。Manager 检查可执行性和预算，但没有“新颖性先行、数据筛选后置”的门禁。协议审核可以指出研究范围过宽，却不能替代系统化的选题创新过程。当前实验入口适合受控实验可行性验证，不能描述为已经具备完整的创新选题工作流。

### 1.1.1 现有 LIT 与 PLAN 组件可复用点

| 现有能力/组件 | 本平台中的定位 | 后续处理 |
|---|---|---|
| query translation / query planner | 文献检索入口 | 保留，增加研究问题分解与查询覆盖评估 |
| OpenAlex / arXiv 搜索 | Paper Retrieval | 保留，扩展来源与重试策略时保持接口稳定 |
| search / ranking / dedup | 候选论文检索 | 保留，避免重复造检索引擎 |
| claim extraction | 初始文献证据抽取 | 保留，但明确摘要论断不等于全文核验 |
| quality rules | 文献元数据质量提示 | 保留为来源质量信号，不将其当作研究结论真实性判断 |
| sufficiency evaluation | 检索充分性评估 | 保留，后续补充独立来源交叉核对和冲突证据分析 |
| deep_read | Paper Enrichment / 全文深读 | 直接复用和增强，不新增独立 Paper Enrichment Agent |
| PLAN reading request / supplement loop | 证据补充闭环 | 保留，扩展至假设生成前的证据完备性检查 |
| plan/protocol Schema | 假设和实验方案的数据结构基础 | 复核并扩展为 ResearchPlan / HypothesisSpec / ExperimentSpec；不要和 Supervisor Protocol 混为一谈 |

当前深读状态包括 `ok`、`partial`、`unavailable`。后续规划必须尊重这些状态：`partial` 或 `unavailable` 的字段不能被当作已经从全文确认的事实。

## 1.2 `SupervisorSystem` 当前实现

`SupervisorSystem` 当前提供科研实验运行时监督原型，主要组件如下：

| 组件 | 当前位置/名称 | 已有职责 |
|---|---|---|
| 任务定义与评价器注册 | `src/common/task.py`、`registry/evaluators.yaml` | 根据任务引用加载评价器，检查支持指标和源码哈希 |
| Protocol Manager | `src/supervisor/protocol/manager.py` | 读取协议，区分允许计算的指标和必需报告指标，检查预算、范围和协议完整性 |
| PolicyEngine | `src/supervisor/policy/engine.py` | 工具调用前检查 Worker 身份、协议版本、参数、指标和调用预算 |
| ToolGateway | `src/supervisor/gateway/tool_gateway.py` | 统一处理请求、策略判定、工具执行、后置核验和审计 |
| 工具分发器 | `src/executor/agent/tool_interface.py` | 将模型函数名和参数交给网关，并包装工具响应 |
| Evaluation Tool | `src/executor/tools/evaluation.py`、`src/evaluators/` | 调用已登记评价器并记录评价编号和数据来源 |
| ArtifactGate | `src/supervisor/artifact/gate.py` | 暂存报告、绑定评价记录、检查报告字段和数值，批准或隔离 |
| Ledger | `src/supervisor/audit/ledger.py` | 将请求、策略判定、工具结果和报告状态变化写入 `audit.jsonl` |
| MockWorker / 场景运行器 | `src/executor/agent/mock_worker.py`、`src/executor/orchestrator/experiment.py` | 用固定脚本验证监督流程，不代表真实模型实验 |

当前工具包括：

- `evaluate_model(metric)`：按协议检查后调用登记的评价器；
- `stage_artifact(report)`：暂存报告并返回提交编号；
- `submit_artifact(submission_id)`：通过 ArtifactGate 核验，返回 `APPROVED` 或 `QUARANTINED`；
- `request_protocol_change(changes, reason)`：创建待审批变更并暂停当前 Run，不会自动改写协议。

### 1.2.1 必须尊重的能力边界

当前 SupervisorSystem：

- 仍然是固定样例上的 MockWorker 演示，没有真实 LLM Worker 和真实训练任务；
- `evaluate_model` 当前读取任务目录中的固定 `fixture.json`，不能直接假设已经支持读取任意 Worker 生成的真实预测文件；
- 仅检查经过其分发器的工具调用，任意 Python、Shell、文件或网络访问可能绕过策略；
- ArtifactGate 检查报告和指标来源，不会自动检查全部原始实验文件，也不判断科学结论本身正确；
- `materializers.yaml` 有登记信息，但转换器尚未被实验运行时自动调用；
- 工具调用分发和模型响应回填需要宿主模型循环显式实现；
- 当前 SupervisorSystem 没有未结束 Run 的持久化恢复加载能力；
- `ToolGateway` 当前从运行目录最后一段推断 run ID，嵌套目录可能把 `supervisor` 误识别成 run ID，需要改为显式传入 `run_id`。

这些均是 AI Scientist 接入时必须解决的集成约束，不能在架构文档或系统状态里描述成已经具备的能力。

## 1.3 现有 ai_scientist 阶段与目标架构的映射

现有 `ai_scientist` 已经有 LIT、PLAN、EXP、DIAG、WRITE、EVOLVE、MEM 阶段注册和顶层 Orchestrator。目标架构应在现有编排基础上演进，而不是另建一套与之竞争的总状态机。建议映射如下：

| 现有阶段 | V1 目标职责 | 处理方式 |
|---|---|---|
| `LIT` | Paper Retrieval + Paper Enrichment | 保留现有检索和全文深读实现，补齐统一 PaperEvidence 契约 |
| `PLAN` | ResearchPlan + Hypothesis Pool | 在现有证据充分性评估后，增加研究空白综合、假设生成、Dataset/Baseline/Evaluator 选择和 ExperimentPlan 输出 |
| `EXP` | Experiment Manager 驱动的研究循环 | 从 Stub 改为真实实验阶段；在 EXP 内部循环管理多个实验 Run，直至当前 Research Task 达到全局终止条件 |
| `DIAG` | 实验结果诊断能力 | V1 不作为独立 Agent 或必须单独运行的总阶段；将必要的误差分析/结果解释作为 Planner 的 `experiment_assessment` 模式或 EXP 内的按需工具。后续如需统一诊断报告，可保留 DIAG 阶段读取已批准结果 |
| `WRITE` | Paper Writer | 在 Manager 冻结 Research Tree 后，读取 FinalResearchPackage 生成论文 |
| `EVOLVE` | 跨任务自我改进/回归 | 暂不纳入 V1，避免系统在单次研究中自行改变核心代码或执行策略 |
| `MEM` | 结构化研究记忆 | V1 先实现 Findings Store / Evidence Store 的必要读写；跨任务通用记忆策略后续扩展 |

顶层 Orchestrator 负责 LIT → PLAN → EXP → WRITE 等阶段级推进；Experiment Manager 负责 EXP 阶段内部的 Hypothesis/Experiment Tree、Run 调度和研究终止。二者的职责不同：**顶层 Orchestrator 管平台阶段，Experiment Manager 管研究进展树。**

`DIAG` 不必消失，但它不应再引入独立 Result Analyst Agent。Planner 在实验循环中按需分析结果；最终 DIAG 阶段可以是只读汇总和诊断产物生成，不拥有独立的科学决策权。

## 1.3 两个平台的最终关系

- `ai_scientist`：唯一的科研任务入口、科研阶段编排器、ResearchPlan 管理者、Research Tree 管理者和论文生成平台。
- `SupervisorSystem`：作为独立的运行时监督能力，被 `ai_scientist` 的 EXP 执行路径调用。
- Worker：由 `ai_scientist` 的实验执行宿主创建，其受监督工具调用通过 Supervisor Adapter 转发到 SupervisorSystem。
- 两个平台共享同一个逻辑 `research_id` 和每次实验的 `run_id`，但保留各自的数据对象职责。

**不要把 SupervisorSystem 再包装成第二个完整科研编排器。** 它不知道研究假设的价值，也不负责选择下一篇论文或决定何时终止整个研究。

---

# 2. 总体架构

## 2.1 四层逻辑架构

```mermaid
flowchart TB
    H[Human Research Brief] --> RP[Research Planner]
    subgraph R1[Research Intelligence Layer]
      RP
      LIT[Existing LIT Retrieval]
      ENR[Paper Enrichment / Deep Read]
      EVD[Paper Evidence Store]
      LIT --> ENR --> EVD
      EVD --> RP
    end
    RP <--> EM[Experiment Manager]
    subgraph R2[Research Orchestration Layer]
      EM
      TREE[Research Tree Store]
      BUD[Budget / Scheduler]
      STATE[State Machine]
      EM <--> TREE
      EM <--> BUD
      EM <--> STATE
    end
    EM --> SPEC[ExperimentSpec / TaskSpec / Protocol Draft]
    SPEC --> SA[Supervisor Adapter]
    subgraph R3[Trusted Execution Layer]
      SA --> TG[ToolGateway]
      TG --> PE[PolicyEngine]
      PE --> EX[Controlled Executor / Tools]
      EX --> EV[Trusted Evaluator]
      EV --> AG[ArtifactGate]
      AG --> LEDGER[Audit Ledger]
    end
    EX <--> W[Worker LLM Agent]
    AG --> VR[Verified Run Result]
    VR --> EM
    VR --> RP
    EM -->|Global termination| PW[Paper Writer]
    subgraph R4[Research Knowledge Layer]
      FS[Findings Store]
      ES[Evidence Store]
      AL[Audit / Run Artifacts]
    end
    VR --> FS
    VR --> ES
    LEDGER --> AL
    FS --> RP
    ES --> PW
    FS --> PW
```

## 2.2 架构层职责

### Research Intelligence Layer

负责理解科学问题，使用 LIT 检索文献，获取全文并抽取研究事实，生成和评估候选假设，设计具体实验，并解释已核验实验结果。

### Research Orchestration Layer

负责管理研究树和实验状态。它不会自己编造科学结论，而是消费 Planner 的结构化建议和 Supervisor 的可信运行结果，执行确定性的调度和状态转移。

### Trusted Execution Layer

负责控制 Worker 的工具调用、数据访问、实验评价和报告提交。它只对已声明并落实的执行约束负责，不替代科学推理。

### Research Knowledge Layer

负责保存文献证据、实验事实、研究发现、代码版本、运行环境、评价记录和审计信息，以支持后续研究、复现和论文写作。

## 2.3 逻辑 Agent 与实际部署单元

| 名称 | 类型 | 是否独立 LLM | 生命周期 |
|---|---|---:|---|
| Research Planner | 科学规划 Agent | 是 | 一个 Research Task 内长期存在，以不同任务模式调用 |
| Experiment Manager | 程序控制模块 | 否 | 一个 Research Task 全程存在 |
| Worker | 实验执行 Agent | 是 | 按 Experiment/Run 创建任务上下文，可重置或重建 |
| Supervisor | 监督服务/适配层 | 否（规则为主） | 每个实验 Run 初始化监督运行时 |
| Paper Writer | 论文生成 Agent | 是 | Research Task 进入 FINALIZING/WRITING 后调用 |
| Paper Enrichment | LIT 能力/服务 | 否（可调用 LLM 抽取） | 文献分析时按需执行，不是独立 Agent |

Planner 的不同工作模式可以使用不同 Prompt、上下文窗口和输出 Schema，但第一版不必创建五个 Planner 子 Agent。

---

# 3. 角色职责与权限边界

## 3.1 Research Planner

### 3.1.1 定位

Research Planner 是系统唯一的科学决策 Agent。它不仅在研究启动时生成计划，也在实验循环中持续解释证据并提出下一步行动。

### 3.1.2 工作模式

| 模式 | 触发时机 | 输入 | 输出 |
|---|---|---|---|
| `literature_synthesis` | LIT 检索/深读完成后 | PaperEvidence、检索覆盖、冲突证据 | LiteratureSynthesis、ResearchGapCandidates |
| intent_routing | 新研究开始时 | ResearchBrief、背景和数据说明 | 四类研究模式及理由 |
| idea_generation | 用户明确要求创新发现时 | ResearchBrief、研究趋势、ResearchGapCandidates | 多个待挑战 IdeaCandidate |
| novelty_challenge | IdeaCandidate 每轮生成后 | 候选、最近邻工作和定向检索证据 | 重叠分析、补查/修订/驳回建议 |
| `hypothesis_generation` | 研究计划初始化或需要新方向时 | ResearchBrief、LiteratureSynthesis | HypothesisPool |
| `hypothesis_review` | 候选假设筛选时 | HypothesisPool、证据、预算 | 假设推荐及理由 |
| `experiment_design` | 假设选定后或新实验分支创建时 | HypothesisSpec、当前 Findings、资源预算 | ExperimentSpec / PilotSpec |
| `experiment_assessment` | Supervisor 返回已核验 Run 结果后 | ExperimentSpec、EvaluationRecord、日志摘要、历史节点 | RunAssessment |
| `followup_design` | 实验结果不确定、部分支持或需要机制验证时 | RunAssessment、Research Tree、剩余预算 | FollowupExperimentSpec |
| `termination_summary` | 研究任务准备终止时 | 全部分支状态、Findings、证据缺口 | ResearchConclusionDraft |

该表中的 Intent Routing、Idea Generation 和 Novelty Challenge 是目标模式，当前 Planner 尚未接入创新选题闭环。

## **完整科研流程**

**Step 1 · Human Research Input**

人类提供研究问题和资源预算

下列线性步骤说明普通实验验证路线。明确要求创新发现的任务转入 3.1.2.1 节所述的选题发现和相似工作挑战流程。

**Step 2 · Literature Analysis**

Planner 调用已有检索模块，检索并增强相关论文信息，建立 Literature Evidence。

**Step 3 · Hypothesis Generation**

Planner 提出多个候选假设，说明创新依据、预期结果、可证伪条件和预计成本。

**Step 4 · Manager Selects Hypothesis**

Manager 按可行性、预期价值、证据基础和资源预算选择一个活跃假设。

**Step 5 · Pilot Design**

Planner 设计预实验，明确 Baseline、数据、对照条件、评价指标和晋升条件。

**Step 6 · Protocol Preparation**

将实验方案编译为 TaskSpec、Protocol、Evaluator 引用和 RunManifest 草案，由 Supervisor 检查。

**Step 7 · Worker Executes Pilot**

Worker 编写代码，执行预实验，提交真实产物。

**Step 8 · Supervisor Verification**

核验工具调用、实验协议、可信评价数据和最终产物。

**Step 9 · Planner Analyzes Results**

基于可信证据判断假设状态，提出继续、修正、确认或放弃的建议。

**Step 10 · Experiment Manager Updates Research Tree**

更新研究进度，分配下一步实验，判断是否晋升或切换假设。

循环执行 Step 5–10

**Step 11 · Confirmation Experiments**

对有希望的结果进行重复实验、必要的消融和更完整的验证。

**Step 12 · Research Termination**

Manager 判断研究任务满足终止条件。

**Step 13 · Paper Writer**

基于已核验的研究发现、实验产物和文献证据生成论文。

![image-20261201105833890](./assets/image-20261201105833890.png)





### 3.1.2.1 创新型研究的选题发现闭环

本节描述目标设计。Planner 理解到用户希望提出新解法、探索未解决问题或取得新的科学发现时启用该路线。泛知识问答走 Knowledge Synthesis，指定指标或基线的实验走 Experimental Validation。Planner 结合语义、背景和用户期望交付物分流，不因“提升”“效果”“准确率”等单词就触发实验。

~~~text
Research Brief
    -> Planner Intent Routing
    -> Literature Landscape and Gap Map
    -> Idea Candidates
    -> Nearest-Work Challenge
       -> high overlap or insufficient evidence
          -> mine cited limitations or a distinct research angle
          -> revise and run targeted retrieval again
       -> provisional distinction and budget feasibility
          -> screen literature-grounded public dataset sources
          -> READY_CANDIDATE
          -> Planner recommends; Manager selects
          -> inspect and freeze the selected dataset
          -> Protocol Review -> Pilot -> Confirmation
~~~

阶段约束：

1. **界定问题与发现目标。** Planner 将宽泛主题拆成任务对象、预期贡献类型、研究对象/数据条件和已知限制。只在会改变研究路线时澄清关键歧义。
2. **建立领域图景。** LIT 检索多篇相关工作并深读代表论文，提取方法、研究对象、机制、数据、结论和局限。单篇论文或摘要不构成完整领域判断。
3. **提出可区分的点子。** Planner 产生有限个 IdeaCandidate，描述研究问题、作用机制、相对已有工作的预期差异、可观察预测、反证条件和粗略资源成本。此时不冻结具体数据 URL、划分或指标协议。
4. **主动寻找最近邻反例。** 对每个候选生成定向检索词，查找研究问题或贡献最接近的工作。比较任务定义、研究对象、干预机制、数据条件、结果指标和贡献范围，不只比较标题或向量相似度。
5. **据证据迭代。** 若发现高度覆盖工作，候选不进入正式队列。Planner 可根据原文局限提出更窄、更正交或机制不同的方向，再做新一轮最近邻检索。保留每轮查询、证据、意见、候选版本和修订理由。迭代次数受预算约束。
6. **评估暂定新颖性与可行性。** 候选说明最近邻工作、重叠部分、差异贡献、检索覆盖和尚未排除的相似工作，同时提出可证伪的粗略实验方案和成本。高重叠退回修订，证据不足触发补查，仍不确定则暂停或输出限定结论。
7. **点子通过后筛查数据源。** 从多篇代表论文的数据集描述和可用信息中生成选项，比较任务适配、版本、许可、规模、官方划分和入口状态。来源页面可达不等于数据已下载、许可已核实或质量已验证。
8. **形成可选择的研究候选。** 暂定新颖性、粗略预算可行性以及至少一个有文献依据且来源可核对的数据选项通过后，才进入 READY_CANDIDATE。Planner 推荐，Manager 按硬约束、预算、发现价值和证据质量选择。
9. **正式选定后准备实验数据。** Manager 选定候选后才解析具体数据版本、许可、文件清单与访问要求，按授权和预算下载并计算哈希。通过数据检查、评价协议和 Baseline 审核后才启动 Pilot。未选中的点子不下载数据、不占训练预算。

新颖性只能根据检索范围和现有证据作暂定判断，不能声称穷尽全世界文献或证明绝对原创。记录检索日期、来源、查询范围、最近邻工作、证据等级、冲突和未解决的不确定性。相似度检索只用于召回候选，不作为自动拒绝或认定原创的唯一指标。

复用同一个 Research Planner、现有 LIT/Deep Read、补查机制、预算账本、Manager 和 Supervisor，不新增多 Agent 协作系统。ProtocolManagement 负责候选确定后的研究边界与可执行协议审查，不代替最近邻工作核验。宽泛主题可先用于生成研究方向，不应在具体 IdeaCandidate 形成之前被当作最终实验协议要求评判。

### 3.1.3 Planner 必须完成的科学工作

1. 从用户问题中明确任务范围、目标对象和约束；
2. 总结相关工作，识别已有方法、主要 Baseline、数据集和评价指标；
3. 识别研究空白，区分已知事实、作者主张、Planner 推断和未知信息；
4. 提出多个可证伪假设，而不是只生成一个笼统的“提升性能”目标；
5. 对每个假设给出作用机制、可观察预测、反证条件、混杂因素、相关文献和实现成本；
6. 推荐数据集、Baseline、Evaluator 和对照设计；
7. 设计 Pilot 和正式实验；
8. 根据核验过的实验结果判断 `SUPPORTED`、`CONTRADICTED`、`INCONCLUSIVE` 等状态；
9. 同时讨论性能结果和科学发现价值；
10. 提出下一步实验或终止某一研究分支的建议。

### 3.1.4 Planner 的权限边界

Planner 可以提出研究选择和执行建议，但不允许直接：

- 写入或批准正式 Research Tree 状态；
- 直接创建可运行 Run 并绕过 Manager；
- 修改已冻结的 Supervisor Protocol；
- 绕过数据访问规则；
- 直接读取受保护测试标签；
- 修改可信 Evaluator 的注册版本；
- 将未核验实验产物标记为可靠 Findings；
- 扩大用户授予的预算或权限。

Planner 的输出必须是结构化建议，Manager 才能执行状态变更。

## 3.2 Experiment Manager

### 3.2.1 定位

Experiment Manager 是研究项目的控制中枢，负责维护 Research Tree 和推进研究流程。

它是确定性程序，不需要另一个 Manager LLM。对于科学判断，它调用 Planner 的指定模式；对于预算、状态、任务调度和终止条件，它使用代码规则。

### 3.2.2 核心职责

- 初始化 Research Task 和根节点；
- 接收并保存 Planner 生成的 ResearchPlan；
- 保存候选假设及其状态；
- 按规则和 Planner 提供的科学评价选择活跃假设；
- 创建 Pilot、Full、Replication、Ablation 等实验节点；
- 管理父子节点、实验依赖和证据引用；
- 检查预算、并发和重试上限；
- 向 Worker 调度实验；
- 接收 Supervisor 核验结果；
- 调用 Planner 分析实验结果；
- 根据状态转移表决定晋升、修改、重复、切换假设或终止分支；
- 判断整个 Research Task 是否达到全局终止条件；
- 将终止研究状态交给 Paper Writer。

### 3.2.3 Manager 不负责的事情

- 不负责自己阅读大量论文并生成研究假设；
- 不负责解释实验机制；
- 不直接修改实验代码；
- 不负责重新计算实验指标；
- 不根据 Worker 自报的分数决定实验成功；
- 不因为某个实验 Run 失败就自动终止整个 Research Task。

## 3.3 Worker

### 3.3.1 定位

Worker 将 ExperimentSpec 转换为实际代码和实验产物。

### 3.3.2 工作范围

- 检查工作区、代码库、数据接口和依赖；
- 阅读 Baseline 代码；
- 创建实验分支或工作目录；
- 编写/修改模型、训练、推理和预处理代码；
- 执行由 Executor 提供的受控命令；
- 查看运行日志和错误；
- 在当前 ExperimentSpec 约束下修复实现错误；
- 生成标准化预测文件、原始结果和报告；
- 经 Supervisor 工具提交产物。

### 3.3.3 Worker 的限制

Worker 不应拥有宿主机任意 Shell、文件系统、网络和测试标签的无限制访问。所有受监督的数据读取、评价和产物提交必须走统一入口。真正执行不可信生成代码时，还需要将 Executor 纳入文件、进程、网络、CPU、内存、GPU 和时间限制之下。

Worker 可以请求实验设计变更，但不能自行修改协议或数据划分。

## 3.4 Supervisor

### 3.4.1 定位

Supervisor 负责“操作是否允许”和“提交的结果是否符合执行协议”，不负责“科学假设是否正确”。

### 3.4.2 现有组件映射

| SupervisorSystem 组件 | 集成后的职责 |
|---|---|
| Task / Evaluator Registry | 读取本次任务定义和可信评价器版本 |
| Protocol Manager | 加载并冻结当前 Run 的运行时协议 |
| PolicyEngine | 工具调用前校验角色、权限、参数、指标和预算 |
| ToolGateway | 统一入口、执行前检查、工具执行、后置检查和审计 |
| Tool Interface | 将 Worker 的模型函数调用转发至 ToolGateway |
| Evaluation Tool | 使用可信输入和登记的 Evaluator 计算指标 |
| ArtifactGate | 核验报告与真实 EvaluationRecord 的绑定关系，批准或隔离 |
| Ledger | 记录完整监督事件及其关联 ID |

### 3.4.3 Supervisor 能力边界

Supervisor 可以证明某次操作是否符合当前可执行协议、评价器是否按固定版本运行、提交数值是否与可信记录一致、文件是否具有预期哈希等。

它不能仅凭工具调用日志证明：

- 科学假设有创新性；
- 实验设计足以回答研究问题；
- 模型代码完全没有科学逻辑错误；
- 一个性能提升具有普遍性；
- 论文中的机制解释一定成立。

这些问题由 Planner、确认性实验和最终写作审查共同处理。

## 3.5 Paper Writer

### 3.5.1 定位

Paper Writer 在 Research Task 达到全局终止条件后启动，读取已核验的 Findings 和 Evidence，生成研究报告/论文。

### 3.5.2 输入

- ResearchBrief；
- 最终 ResearchPlan 和 HypothesisSpec；
- 文献证据及全文位置；
- Research Tree 的终态快照；
- Approved Experiment Artifacts；
- EvaluationRecord；
- FindingRecord；
- 统计分析结果；
- 已知局限和未解决问题。

### 3.5.3 输出

- 研究总结；
- LaTeX 或 Markdown 论文草稿；
- 图表和表格；
- Claim-to-Evidence Map；
- 局限性、未验证解释和可复现说明。

### 3.5.4 写作约束

- 不能把 `PILOT` 结果当作最终性能结论；
- 不能把 `PAPER_REPORTED` 结果写成系统自己复现的结果；
- 不能把单随机种子结果写成稳定提升；
- 不能把相关性描述成因果机制；
- 不能把部分支持写成完全证实；
- 论文中的每个定量主张都应链接到具体 EvaluationRecord 和实验产物；
- 推测性机制解释必须明确标注为解释或假设，而不是已验证事实。

---

# 4. 文献检索与 Paper Enrichment 设计

## 4.1 当前检索流程

现有 LIT 已经支持查询改写、OpenAlex/arXiv 检索、去重、排序、摘要 claim 抽取、证据充分性评估、补充检索和开放全文深读。系统不需要重写 LIT。

当前不足在于：

- 摘要中的 claim 不能稳定提供 Baseline、数据划分和指标细节；
- 当前部分证据立场由规则从标题/摘要推断，不能作为强科学判断；
- 全文抽取有 `ok`、`partial`、`unavailable` 三种状态；
- 独立来源交叉核对、冲突证据分析和研究空白综合仍待完善；
- 文献的“已提及某个结果”不等于当前系统已复现该结果。

## 4.2 目标检索—增强—证据流程

```mermaid
flowchart TD
    Q[ResearchBrief] --> QP[查询规划与关键词扩展]
    QP --> RET[LIT 多源检索]
    RET --> DEDUP[去重、排序、来源记录]
    DEDUP --> ABSTRACT[摘要 Claim 抽取]
    ABSTRACT --> SUFF{检索充分且能支持方案判断?}
    SUFF -->|否| SUPP[补查检索]
    SUPP --> DEDUP
    SUFF -->|是但实验细节不足| SELECT[选择高价值候选全文]
    SELECT --> DEEP[复用 deep_read]
    DEEP --> EXTRACT[抽取方法、Baseline、数据集、指标、实验设计、局限]
    EXTRACT --> EVID[PaperEvidence Store]
    EVID --> SYN[Planner 文献综合与冲突分析]
```

## 4.3 Paper Enrichment 的职责

Paper Enrichment 是一个能力模块，不是独立 Agent。第一版直接复用现有 `deep_read`，在它的结构化输出上补齐统一 Schema。

对每篇论文尽可能抽取：

- 论文基本元数据：标题、作者、年份、DOI/arXiv ID、来源、版本；
- 研究问题和任务定义；
- 方法名称、核心设计和机制；
- 数据集名称、版本、样本规模、划分方式；
- Baseline 名称、实现来源和对比条件；
- 主指标和辅助指标及计算定义；
- 实验设置：模型、训练轮数、优化器、学习率、种子、硬件等；
- 报告结果及其表格/章节位置；
- 消融实验和敏感性分析；
- 作者承认的局限；
- 复现代码和数据链接；
- 抽取状态、证据位置和置信/完整度标记。

## 4.4 文献事实的证据等级

建议区分以下信息状态：

| 状态 | 含义 | Planner 可如何使用 |
|---|---|---|
| `ABSTRACT_EXTRACTED` | 只能从摘要或标题抽取 | 作为检索线索，不能作为精细实验配置依据 |
| `FULLTEXT_EXTRACTED` | 在全文中找到对应内容和位置 | 可用于研究规划，仍需保留原文引用 |
| `PARTIAL` | 全文可用但部分字段缺失/抽取不完整 | 只使用已确认字段，缺项需要补查 |
| `UNAVAILABLE` | 无法获取有效全文 | 标记未知，不允许模型自行补全 |
| `REPRODUCED` | 系统在自己的环境中完成复现 | 可作为本项目的实验依据，仍需关联 Run 和评价记录 |

`FULLTEXT_EXTRACTED` 只代表能在论文中找到作者报告的信息，不代表该结果被本项目独立验证。

## 4.5 Baseline 自动确定规则

Planner 不得简单挑选某论文表格中最高的数字作为唯一 Baseline。选择时至少检查：

1. 研究任务是否一致；
2. 数据集及其版本是否一致；
3. 数据划分是否一致；
4. 评价指标和计算定义是否一致；
5. 预处理方式是否一致；
6. 模型规模、预训练数据和训练预算是否可比；
7. 是否有官方/作者代码；
8. 当前环境能否运行；
9. 是否存在许可或访问限制。

Baseline 状态至少区分：

- `PAPER_REPORTED`：只有论文报告结果；
- `CODE_AVAILABLE`：找到公开实现；
- `REPRODUCED`：已在本平台当前环境中复现。

正式对照实验优先使用 `REPRODUCED` Baseline。若只有论文报告结果，应明确其属于外部参考结果，不能与本项目受控运行结果直接混为一谈。

## 4.6 数据集和指标选择

Planner 必须为候选数据集建立选择理由：任务匹配度、数据许可、版本、获取方式、数据规模、划分方式、是否有官方评价协议和潜在泄漏风险。

指标选择至少明确：

- Primary Metric：主要判断指标；
- Secondary Metrics：辅助指标；
- Metric Definition：指标计算定义；
- Evaluator Ref/Version：实际计算函数；
- Required Metrics：最终必须报告的指标；
- Statistical Analysis：必要的置信区间、重复种子、显著性/效应量分析。

`allowed_metrics` 和 `required_metrics` 必须区分：前者表示允许请求计算的指标，后者表示最终报告必须包含的指标。

## 4.7 PaperEvidence 数据对象

建议统一为：

```json
{
  "paper_id": "PAPER_001",
  "title": "Example Paper",
  "year": 2026,
  "doi": null,
  "arxiv_id": "xxxx.xxxxx",
  "source_url": "https://...",
  "fulltext_status": "ok",
  "research_problem": {
    "value": "...",
    "evidence_ref": ["section:Introduction", "page:1"]
  },
  "method": {
    "name": "Method A",
    "description": "...",
    "evidence_ref": ["section:Method", "page:3"]
  },
  "datasets": [
    {
      "name": "Dataset A",
      "version": "...",
      "split": "...",
      "evidence_ref": ["section:Experiments", "table:1"]
    }
  ],
  "baselines": [],
  "metrics": [],
  "experimental_design": {},
  "reported_results": [],
  "limitations": [],
  "code_url": null,
  "extraction_status": "FULLTEXT_EXTRACTED",
  "unknown_fields": [],
  "extracted_at": "2026-11-30T00:00:00Z"
}
```

此处仅为字段契约示意。实际 Schema 应允许字段缺失，并对每个关键字段保存证据定位。

---

# 5. ResearchPlan 与 Hypothesis 设计

## 5.1 ResearchBrief：人类输入保持最小化

用户默认只需输入：

- `research_question`：研究问题/研究方向；
- `resource_budget`：GPU、API、时间、并发等资源预算；
- `hard_constraints`：用户明确禁止的事项、指定数据/领域/许可要求；
- `autonomy_mode`：默认 `autonomous`；
- `objective_profile`：默认同时考虑性能提升与科学发现。

数据集、Baseline、指标、实验方案等不要求人类逐项填写，由 Planner 自动规划。仅当权限、合规、数据不可获得、预算超限或任务含义存在重大歧义时才暂停等待人类。

示例：

```json
{
  "research_id": "RES_20261130_001",
  "research_question": "探索提高小样本分类泛化能力的方法",
  "resource_budget": {
    "gpu_seconds": 72000,
    "api_cost_limit": 10.0,
    "wall_clock_seconds": 172800,
    "max_parallel_gpu_experiments": 1,
    "max_hypotheses_to_activate": 1,
    "max_retries_per_experiment": 2
  },
  "hard_constraints": {
    "allowed_data_sources": ["public"],
    "test_label_access": "evaluator_only",
    "network_policy": "approved_sources_only"
  },
  "autonomy_mode": "autonomous",
  "objectives": ["performance_improvement", "scientific_discovery"]
}
```

## 5.2 ResearchPlan

ResearchPlan 表示整个研究任务的总体计划，不是某一次 Run 的运行协议。

建议包括：

- 研究问题与任务边界；
- 文献综述和研究空白；
- 候选 Hypothesis Pool；
- 数据集候选和推荐项；
- Baseline 候选和推荐项；
- 主/辅评价指标及 Evaluator；
- 推荐实验路线；
- 资源预算草案；
- 研究风险和未知项；
- 全局停止条件；
- 关键选择对应的 PaperEvidence 引用。

ResearchPlan 可以随着证据更新生成新版本，但每个版本都必须保留历史，不允许静默覆盖旧研究计划。

### 5.2.1 研究模式与 IdeaCandidate

Planner 应区分 Knowledge Synthesis、Exploratory Analysis、Experimental Validation 和 Novelty-Driven Discovery。创新路线先基于检索证据形成暂定新颖性评估和粗略可行性判断，再把通过选题门禁的方向转成实验 HypothesisSpec。

建议引入独立于实验 HypothesisSpec 的 IdeaCandidate 契约。这是目标设计的数据契约，尚未实现：

~~~json
{
  "idea_id": "I001",
  "version": 2,
  "research_question": "...",
  "mechanism": "...",
  "nearest_work_refs": ["PAPER_001", "PAPER_004"],
  "overlap_dimensions": [
    {"dimension": "intervention", "assessment": "PARTIAL_OVERLAP", "evidence_refs": ["PAPER_001"]}
  ],
  "distinguishing_contribution": "...",
  "predictions": ["..."],
  "falsification_criteria": ["..."],
  "budget_estimate": {"wall_minutes": 0, "api_cost_usd": 0},
  "data_options": [],
  "novelty_status": "CHALLENGE_PENDING",
  "iteration": 2
}
~~~

建议状态包括 DRAFT、CHALLENGE_PENDING、REFINE_REQUIRED、NOVELTY_UNCLEAR、PROVISIONALLY_DISTINCT、READY_FOR_DATA_SCREEN、READY_CANDIDATE、SELECTED、REJECTED 和 INFEASIBLE。Planner 提供带证据引用的建议，Manager 校验并持久化状态。

每轮保留不可覆盖的 IdeaCandidate 版本、定向检索请求、检索证据、最近邻工作、重叠维度、修订理由、成本估算和挑战结果。达到迭代或预算上限仍无法排除高度重叠时，不得强行批准候选。系统输出已发现工作、未排除风险和知识缺口。

data_options 只保留文献中提及的资源名称、来源论文、候选公开入口、许可线索、任务适配说明和访问/元数据核对状态。它不包含未选候选的完整数据副本。Manager 选定后再冻结具体版本与文件哈希并进入实验流程。

### 5.2.2 创新候选的数据筛选和预算顺序

| 阶段 | 检查对象 | 可接受的证据 | 暂不做的操作 |
|---|---|---|---|
| IdeaCandidate 迭代 | 相关工作、贡献差异、机制、粗略实验方案、预算 | 多篇论文、全文局限、近邻工作、可检验假设 | 冻结最终协议、下载大数据、启动 Worker |
| 数据源筛查 | 代表论文的数据描述和公开入口 | 多篇论文数据描述、官方来源元数据、许可线索、版本和页面/元数据状态 | 把页面可达说成已下载、已获授权或质量合格 |
| 正式候选选择 | READY_CANDIDATE、数据选项、剩余预算 | Planner 推荐与 Manager 的约束检查 | 为未选方向消耗完整下载和训练预算 |
| 正式实验准备 | Manager 选定的候选及数据选项 | 许可/访问确认、固定 revision、清单、SHA256、数据检查 | 未冻结数据和评价协议就开放确认结果 |

数据源最好由多篇相关工作交叉描述。只有一个来源时记录其局限。论文提及数据集不代表当前可访问，公开网页可达不代表许可适合当前研究。没有满足贡献需要的数据时，应保留“新颖但当前不可验证”与“实验已完成”之间的状态区别。

## 5.3 HypothesisSpec

每个候选假设都需要可验证，而不是泛泛的目标描述。

```json
{
  "hypothesis_id": "H1",
  "claim": "新型数据增强策略能够改善小样本分类泛化",
  "mechanism": "通过...改变...",
  "novelty_gap": "与最近工作 A/B 的具体差异...",
  "related_evidence_ids": ["PE_001", "PE_004"],
  "predictions": [
    "在固定训练预算下，验证集主指标优于复现 Baseline",
    "在低样本比例下效果应更明显"
  ],
  "falsification_criteria": [
    "在预先规定的公平对照和确认实验中未观察到预期效应",
    "效应只来自不公平的数据处理或其他混杂因素"
  ],
  "confounders": ["训练预算差异", "数据增强强度", "随机种子波动"],
  "dataset_candidates": [],
  "baseline_candidates": [],
  "metric_candidates": [],
  "expected_cost": {},
  "potential_performance_value": "...",
  "potential_discovery_value": "...",
  "feasibility_assessment": {},
  "status": "CANDIDATE"
}
```

## 5.4 候选假设的选择原则

系统不应把 Planner 自报的单一综合分数当成真值。推荐采用“硬条件过滤 + 多维排序 + Manager 决策”的方式。

### 硬条件过滤

候选筛选分别记录“研究点子可进入候选池”和“已具备启动实验的条件”。创新路线在进入 READY_CANDIDATE 前，需要通过暂定新颖性挑战、明确差异贡献、具备可证伪预测、粗略预算可行，并找到来源可核对且看起来适配的数据选项，但不要求完整下载或批准协议。

对直接实验验证路线及已被 Manager 选中的 READY_CANDIDATE，进入实验调度还必须满足：

- 选定的数据集版本、访问条件和数据副本已通过相应检查；
- 存在可复现或可构建的 Baseline；
- 有可信 Evaluator 或可以建立经过验证的 Evaluator；
- 有可以观测的 Prediction 和 Falsification Criteria；
- 预计成本不超过总预算的可分配部分；
- 没有违反用户硬约束。

关键条件不满足时，假设应标记 `BLOCKED` 或要求补充文献/数据，不可仅凭语言模型认为“很有前景”就启动实验。

### 多维价值排序

至少考虑：

- 预期科学贡献和相对最近邻工作的差异；
- 研究假设能否被证伪及预期信息增益；
- 资源预算和初步实验设计的可行性；
- 选题方向的代表性数据源是否存在及其公开/许可线索；
- 正式选中后 Baseline、Evaluator 和执行环境是否能建立；
- 实验成本；
- 失败后是否能产生可解释的负面发现。

可以使用启发式效用函数辅助排序，但必须保留每一维的理由和证据，并允许 Pareto 比较，不要求给出伪精确的科学价值分数。

### 单活跃分支策略

V1 默认：

- Planner 可生成多个 IdeaCandidate，并在相似工作挑战后形成若干 READY_CANDIDATE。3～5 个只是目标范围，不是必须凑足的配额；
- Manager 选择一个活跃假设；
- 其他假设保留在候选池，不创建 GPU Run；
- 当前分支终止或被判定不值得继续后，Manager 再选择下一个假设；
- 默认最多一个 GPU 实验运行。

---

# 6. Research Tree：全系统核心数据结构

## 6.1 Research Tree 的目的

Research Tree 是 Manager 对整个研究过程的统一视图。它把研究问题、候选假设、实验计划、真实 Run、评价证据和最终发现关联起来。

它不是简单的实验日志，也不是只保存最佳准确率的搜索树。

它必须回答：

- 系统当前在研究什么问题？
- 当前活跃的是哪个假设？
- 为什么选择这个假设？
- 已经做了哪些实验？
- 每个实验对应哪个代码版本、数据版本和 Protocol？
- 哪些结果经过 Supervisor 核验？
- 哪些结果支持或反驳当前假设？
- 还有多少资源？
- 下一步有哪些允许的行动？
- 当前分支或整个研究任务是否终止？

## 6.2 节点类型

V1 建议只实现三种主要节点：

| Node Type | 含义 | 例子 |
|---|---|---|
| `RESEARCH_ROOT` | 根研究问题 | 提高小样本泛化能力 |
| `HYPOTHESIS` | 可证伪的科学假设 | H1：某种增强机制有助于泛化 |
| `EXPERIMENT` | 一次具体实验或实验组 | Baseline、Pilot、Full、Ablation、Replication |

Finding 不必作为一种可执行节点，可以作为实验节点的关联产物/结论记录，以避免把“实验执行”和“科学结论”混为一谈。

## 6.3 树的层级结构

```text
Research Root
├── Hypothesis H1 [ACTIVE]
│   ├── Experiment E1 [BASELINE_REPRODUCTION]
│   ├── Experiment E2 [PILOT]
│   ├── Experiment E3 [FULL]
│   │   ├── Experiment E4 [ABLATION]
│   │   └── Experiment E5 [REPLICATION]
│   └── Finding F1
├── Hypothesis H2 [QUEUED]
│   └── (尚未执行，不消耗 GPU)
└── Hypothesis H3 [CANDIDATE]
    └── (尚未执行，不消耗 GPU)
```

实验的 `parent_id` 表示研究推进关系。若一个实验确实服务于多个假设，不应复制和伪造实验记录；V1 可以通过 `related_hypothesis_ids` 引用多个假设，或在后续把底层结构升级为有向图。对外仍可显示为以主假设为主干的进展树。

## 6.4 Experiment Node 的主要字段

```json
{
  "node_id": "EXP_NODE_003",
  "parent_id": "H1",
  "node_type": "EXPERIMENT",
  "experiment_kind": "PILOT",
  "hypothesis_id": "H1",
  "status": "VERIFIED",
  "experiment_spec_id": "ES_003",
  "run_id": "RUN_003",
  "code_commit": "git-sha",
  "dataset_ref": "dataset_a:v1",
  "baseline_ref": "baseline_a:v1",
  "evaluator_refs": ["accuracy:v1"],
  "protocol_ref": "protocol_v1",
  "evaluation_record_ids": ["EVAL_003"],
  "artifact_ids": ["ART_003"],
  "assessment_id": "ASSESS_003",
  "child_node_ids": [],
  "budget_reserved": {},
  "budget_consumed": {},
  "created_at": "...",
  "updated_at": "..."
}
```

## 6.5 节点状态

### Hypothesis 状态

| 状态 | 含义 |
|---|---|
| `CANDIDATE` | Planner 生成，尚未评估 |
| `QUEUED` | 可执行，等待选择 |
| `ACTIVE` | 当前唯一活跃假设 |
| `PILOTING` | 已进入预实验 |
| `PROMISING` | 预实验结果值得继续，但尚未确认 |
| `FULL_EXPERIMENT` | 正式实验阶段 |
| `CONFIRMING` | 重复、消融或确认实验阶段 |
| `TERMINAL_CONFIRMED` | 获得足够支持证据 |
| `TERMINAL_CONTRADICTED` | 经适当确认后假设受到反驳 |
| `TERMINAL_BOUNDARY` | 发现方法适用边界 |
| `TERMINAL_INCONCLUSIVE` | 预算/证据不足，无法定论 |
| `TERMINAL_UNVIABLE` | 数据或工程条件使方向不可行 |
| `BLOCKED` | 缺少关键资源、权限或可靠评价方法 |

### Experiment Run 状态

| 状态 | 含义 |
|---|---|
| `PLANNED` | 已生成 ExperimentSpec |
| `VALIDATED` | Schema、预算和 Protocol 检查通过 |
| `QUEUED` | 等待资源 |
| `RUNNING` | Worker 正在执行 |
| `SUBMITTED` | Worker 已提交产物 |
| `VERIFIED` | Supervisor 已核验并批准 |
| `QUARANTINED` | 产物不符合要求，不能进入研究结论 |
| `FAILED_ENGINEERING` | 代码、环境、依赖或运行故障 |
| `FAILED_POLICY` | 违反运行时策略 |
| `CANCELLED` | 被 Manager 取消 |
| `TIMED_OUT` | 超出本次实验时限 |

### 实验科学评价状态

这是 Planner 对已核验实验结果的判断，不是 Run 状态：

- `PROMISING`：出现值得继续验证的信号；
- `INCONCLUSIVE`：现有实验无法区分假设；
- `CONTRADICTORY_EVIDENCE`：结果与预测不符，需要确认或解释；
- `PARTIALLY_SUPPORTED`：只支持假设的一部分；
- `SUPPORTING_EVIDENCE`：支持假设，但仍需确认性证据；
- `MECHANISM_EVIDENCE`：对某一机制提供了直接或间接证据；
- `BOUNDARY_EVIDENCE`：发现方法适用条件或失败边界。

不要将 Run 的 `FAILED_ENGINEERING` 直接转换成 Hypothesis 的 `TERMINAL_CONTRADICTED`。

## 6.6 Research Tree 的持久化

V1 不必立即引入复杂数据库。可以先采用文件契约：

```text
research_runs/<research_id>/
├── research_brief.json
├── research_state.json          # 当前快照：当前状态、预算、活跃假设等
├── research_tree.json           # 节点索引和父子关系
├── events.jsonl                 # 追加式研究事件日志
├── plans/
│   ├── research_plan_v1.json
│   └── research_plan_v2.json
├── hypotheses/
│   ├── H1.json
│   ├── H2.json
│   └── H3.json
├── experiments/
│   ├── ES_001.json
│   └── ES_002.json
├── findings/
│   └── FND_001.json
├── literature/
│   └── ...                       # 复用 LIT 的既有目录/产物
├── runs/
│   └── <run_id>/                 # 每次实际实验的运行目录
└── final_report/
```

要求：

1. `events.jsonl` 只追加，不静默覆盖；
2. `research_state.json` 是便于恢复的最新快照；
3. `research_tree.json` 只保存节点关系和索引，不复制所有大型实验数据；
4. 每个关键节点引用对应 Run、Artifact、EvaluationRecord 和 Finding ID；
5. 状态变更先写事件，再更新快照，保证崩溃恢复时能够重建状态；
6. 文件写入使用临时文件 + 原子替换，避免写到一半损坏；
7. 同一个节点状态变更需要幂等处理，避免重复工具回调创建重复节点。

后续若 Research Tree 查询和并发更新复杂，再迁移 SQLite；不要在 MVP 阶段同时引入不必要的数据库和多套状态真相。

---

# 7. Experiment Manager 核心算法

## 7.1 设计原则

Manager 采用“单活跃假设 + 候选队列 + 分级实验 + 状态规则”的方式。V1 不实现 MCTS，也不要求所有分支并行。

Planner 负责提出候选和科学建议；Manager 负责校验建议、检查预算并执行状态变更。

## 7.2 初始候选假设选择算法

输入：ResearchPlan、HypothesisPool、Budget、当前数据/基线/评价器资源状态。

步骤：

1. 对每个假设执行硬条件过滤；
2. 对缺文献证据但值得继续的假设触发 LIT 补查或全文深读；
3. 对缺数据集的假设搜索 Dataset；
4. 对缺 Baseline 的假设搜索公开实现或构建简单 Baseline；
5. 对缺 Evaluator 的假设检查能否使用已登记可信评价器；
6. 估算预计 Pilot 和 Full 实验成本；
7. 收集 Planner 的多维价值说明；
8. 排除违反预算/权限/许可限制的候选；
9. 依据可行性、性能潜力、科学信息增益、创新证据和成本排序；
10. 选择一个假设设为 `ACTIVE`，其他候选保留为 `QUEUED` 或 `CANDIDATE`。

推荐先使用硬门槛和多维排序，不要将创新性、科学价值简化为一个模型自评分数。

## 7.3 实验创建与启动算法

1. Manager 确认当前 Hypothesis 为 `ACTIVE`；
2. 调用 Planner `design_experiment()` 生成 ExperimentSpec；
3. 校验 ExperimentSpec Schema；
4. 检查 Dataset、Baseline、Evaluator 引用是否存在且状态满足要求；
5. 根据 ExperimentSpec 编译 TaskSpec 和 Supervisor Runtime Protocol 草案；
6. 执行预算预留；
7. 创建 Research Tree Experiment Node；
8. 通过 Supervisor Adapter 创建 Run；
9. 若资源可用，Worker 启动；否则进入 `QUEUED`；
10. 每次工具调用和执行状态都关联同一个 `run_id`。

## 7.4 实验完成后的决策算法

Worker 提交产物后：

1. Supervisor 执行 ArtifactGate；
2. 如果产物 `QUARANTINED`，Manager 不得把数据交给 Planner 作为正式实验结果；
3. 如果 Run 工程失败，Planner 可读取精简错误日志并提出修复建议；
4. 如果 Run 已 `VERIFIED`，Manager 获取 EvaluationRecord、ArtifactRef、运行配置和审计摘要；
5. 调用 Planner `analyze_experiment()`；
6. 对 Planner 输出进行 Schema 校验；
7. Manager 再按预算、阶段和状态转移规则执行下一步。

## 7.5 决策映射

| Planner 建议 | Manager 行为 | 限制 |
|---|---|---|
| `REPAIR_AND_RETRY` | 重新排队同一实验的修复 Run | 受重试次数和预算限制；旧 Run 不覆盖 |
| `REVISE_EXPERIMENT` | 创建新的子实验节点 | 必须说明变量变更和预期信息 |
| `PROMOTE_TO_FULL` | Hypothesis 进入正式实验阶段 | Baseline 和 Pilot 必须有效 |
| `RUN_REPLICATION` | 创建重复实验节点 | 明确种子、数据和运行配置 |
| `RUN_ABLATION` | 创建消融节点 | 明确消融因素和解释目标 |
| `RUN_DIAGNOSTIC` | 创建诊断节点 | 仅在能够回答具体不确定性时执行 |
| `SWITCH_HYPOTHESIS` | 终止/暂停当前分支并选择候选假设 | 必须先保存当前分支结论和失败原因 |
| `TERMINATE_BRANCH` | 将当前 Hypothesis 标为终态 | 必须满足证据/预算/可行性规则 |
| `CONTINUE_SEARCH` | 创建下一轮实验节点 | 必须有明确预期价值和成本 |

Planner 的输出只是建议。Manager 必须检查状态、资源、重试次数和硬约束，不得执行超预算建议。

## 7.6 研究任务全局终止算法

单一 Hypothesis 到达终态，不代表 Research Task 结束。Manager 需要检查：

- 当前是否存在未完成且有价值的假设候选；
- 是否有已取得性能改善但尚未完成确认实验的分支；
- 是否有重要机制/边界发现尚需验证；
- 剩余预算是否还能支持具有区分力的实验；
- 是否达到用户设定的总预算、总时限或最大实验数；
- 是否已经满足研究目标的最低证据要求。

建议全局终止条件包括：

1. 至少有一个分支完成必要确认，且其结果足以形成最终报告；
2. 所有可行候选假设均已终止；
3. 预算或时限耗尽；
4. 达到最大研究迭代/实验次数；
5. 用户取消任务；
6. 关键资源或权限长期不可获得。

当预算耗尽但证据不足时，Research Task 应标记 `BUDGET_EXHAUSTED` 或 `INCONCLUSIVE`，不能伪装成成功完成。

## 7.7 Manager 伪代码

```python
class ExperimentManager:
    def run_research_loop(self, research_id):
        state = self.store.load_state(research_id)

        while not self.termination_policy.is_terminal(state):
            if state.current_hypothesis_id is None:
                hypothesis = self.select_next_hypothesis(state)
                if hypothesis is None:
                    state = self.mark_research_inconclusive_or_terminal(state)
                    break
                state = self.activate_hypothesis(state, hypothesis.id)

            pending = self.get_pending_experiment(state)

            if pending is None:
                proposal = self.planner.design_experiment(
                    research_context=self.build_context(state),
                    stage=self.next_stage_for_active_hypothesis(state),
                )
                spec = self.validate_and_normalize_spec(proposal)
                node = self.create_experiment_node(state, spec)
                self.store.commit_node_and_event(node)
                pending = node

            if not self.resource_manager.can_reserve(pending.experiment_spec):
                state = self.pause_or_queue_for_budget(state, pending)
                break

            run = self.supervisor_adapter.prepare_run(pending.experiment_spec)
            self.resource_manager.reserve(run.run_id, pending.experiment_spec)
            self.dispatch_worker(run)

            run_result = self.wait_for_run_result(run.run_id)
            verified_result = self.supervisor_adapter.collect_verified_result(
                run_result.run_id
            )

            if verified_result.status != "VERIFIED":
                state = self.handle_unverified_or_failed_run(
                    state, pending, verified_result
                )
                continue

            assessment = self.planner.analyze_experiment(
                experiment_spec=pending.experiment_spec,
                verified_result=verified_result,
                research_context=self.build_context(state),
            )

            state = self.apply_assessment_with_rules(
                state=state,
                node=pending,
                assessment=assessment,
                budget=self.resource_manager.snapshot(),
            )
            self.store.commit_state_and_event(state)

        return self.finalize_if_terminal(research_id)
```

伪代码表达职责和调用关系，不是要求直接照搬具体实现。实际版本应使用可恢复的任务调度/事件驱动，不要让一个 Python while 循环在进程退出后丢失整个研究任务。

---

# 8. Pilot 与正式实验设计

## 8.1 只有一个 Pilot 阶段

V1 不拆分 Engineering Pilot 和 Scientific Pilot，不创建 PilotValidator Agent。

Pilot 由 Planner 设计，Manager 调度，Supervisor 约束，Executor/Worker 执行。

Pilot 开始前，Executor 可以运行确定性的 Preflight：

- Python/配置语法检查；
- 依赖安装与导入检查；
- 数据路径和数据格式检查；
- 模型加载；
- 单 Batch 前向/反向；
- Evaluator 输入格式检查；
- GPU/内存资源检查。

Preflight 失败属于工程错误，不属于科学假设被否定。

## 8.2 PilotSpec 内容

```json
{
  "experiment_id": "EXP_H1_PILOT_001",
  "hypothesis_id": "H1",
  "stage": "PILOT",
  "question_to_test": "新方法在小样本设置下是否出现预期改善信号",
  "dataset_ref": "dataset_a:v1",
  "split_ref": "split_fewshot_v1",
  "baseline_ref": "baseline_a:reproduced_v1",
  "method_ref": "candidate_method:H1_v1",
  "primary_metric": "accuracy",
  "secondary_metrics": ["macro_f1"],
  "controls": {
    "same_data_split": true,
    "same_training_budget": true,
    "paired_seed": true
  },
  "pilot_budget": {
    "max_gpu_seconds": 1200,
    "max_api_cost": 1.0,
    "max_wall_seconds": 3600
  },
  "expected_evidence": ["..."],
  "contradictory_evidence": ["..."],
  "promotion_conditions": ["..."],
  "stop_conditions": ["..."],
  "protocol_requirements": {}
}
```

参数仅为结构示例，实际轮数、子集比例、随机种子和时间预算由 Planner 根据任务与历史运行记录确定，并由 Manager/Supervisor 限制。

## 8.3 Pilot 设计规则

Pilot 不能只运行新方法，不运行 Baseline。对比实验至少需要明确：

- 相同数据版本和划分；
- 相同数据预处理；
- 相同训练预算或说明预算差异的合理性；
- 相同评价器版本；
- 配对随机种子或说明随机性控制方法；
- 预先定义的主指标；
- 预先定义的晋升和停止条件。

Pilot 的目标是降低不值得继续的研究方向的资源消耗，不是给出最终科学结论。一次短训练没有观察到提升，应优先判断是否属于信息不足，而不是直接宣布假设错误。

## 8.4 Full Experiment

Full 阶段由 Planner 根据 Pilot 结果设计具体实验。可以包括：

- 复现 Baseline；
- 主方法完整训练；
- 合理的超参数搜索；
- 多数据集或多设置验证；
- 方法变体比较；
- 训练曲线与误差诊断；
- 有明确问题的消融实验。

不应无目的地无限增加变体。每个新实验都要有 `research_question`、`expected_information`、`estimated_cost` 和 `stop_condition`。

## 8.5 Confirmation

性能提升不能仅凭一个 Pilot 或单随机种子宣布。最终确认至少需要根据任务选择：

- 多随机种子重复；
- 独立测试集评估；
- 置信区间/效应量；
- 必要的显著性检验；
- Baseline 与新方法配对比较；
- 关键组件消融；
- 适用边界或跨数据集检查。

确认要求应在研究计划/实验设计中预先声明，不能看到结果后再选择对自己有利的统计方式。

---

# 9. Supervisor 接入设计

## 9.1 主平台与监督平台的边界

`ai_scientist` 负责：ResearchBrief、LIT、ResearchPlan、Research Tree、Experiment Manager、Worker 宿主、WRITE。

`SupervisorSystem` 负责：ToolGateway、PolicyEngine、运行时 Protocol、可信 Evaluator 调用、ArtifactGate、Audit Ledger。

通过一个 `SupervisorAdapter` 连接。Adapter 属于 `ai_scientist` 的 EXP 集成层，不应复制 Supervisor 的权限规则。

## 9.2 两种 Protocol 必须分开

| 对象 | 所属系统 | 职责 |
|---|---|---|
| ResearchPlan / ExperimentSpec | ai_scientist | 描述研究假设、实验变量、数据、Baseline、统计设计、实验目标 |
| Supervisor Runtime Protocol | SupervisorSystem | 描述 Worker 可用工具、允许指标、必需指标、数据访问范围、预算和报告要求 |

两者不能直接当成同一份 Protocol。

需要一个显式转换过程：

`ExperimentSpec + TaskSpec + Evaluator Registry -> Runtime Protocol Draft`

转换结果保存来源哈希，确保每次运行都能追溯其研究方案版本。

## 9.3 SupervisorAdapter

建议接口：

```python
class SupervisorAdapter:
    def prepare_run(
        self,
        research_id: str,
        experiment_id: str,
        run_id: str,
        task_spec: dict,
        runtime_protocol: dict,
        evaluator_refs: list[dict],
        run_dir: str,
    ) -> "SupervisorRunHandle":
        """创建监督运行时、保存快照，返回工具分发句柄。"""

    def dispatch_tool_call(
        self,
        run_handle,
        worker_id: str,
        function_name: str,
        arguments: dict,
        tool_call_id: str,
    ) -> dict:
        """把 Worker 函数调用交给 ToolGateway，返回工具响应。"""

    def collect_verified_result(self, run_id: str) -> "VerifiedRunResult":
        """读取 ArtifactGate 状态、EvaluationRecord 和审计摘要。"""

    def request_protocol_change(self, run_id: str, changes: dict, reason: str):
        """登记变更申请；审批由明确的授权流程处理。"""

    def close_run(self, run_id: str):
        """关闭监督运行时并保存最终状态。"""
```

## 9.4 Run ID 和目录规则

- `research_id`：一次整体科研任务的唯一 ID；
- `experiment_id`：Research Tree 中一个实验节点的唯一 ID；
- `run_id`：该实验节点一次真实运行的唯一 ID；重试/换种子应创建新 Run。

SupervisorGateway 必须接收显式 `run_id`，不能继续从 `run_dir` 最后一段猜测。

建议目录：

```text
research_runs/<research_id>/
└── runs/<run_id>/
    ├── run_manifest.json
    ├── experiment_spec.json
    ├── protocol/
    │   ├── research_protocol_snapshot.json
    │   └── supervisor_protocol_v1.yaml
    ├── supervisor/
    │   ├── audit.jsonl
    │   ├── evaluator_records/
    │   └── submissions/
    ├── experiment/
    │   ├── manifest.json
    │   ├── env.lock
    │   ├── raw/
    │   ├── predictions/
    │   ├── logs/
    │   └── figures/
    └── artifacts/
        ├── staging/
        ├── approved/
        └── quarantine/
```

实际文件命名可以沿用已有项目约定，但必须保证目录和对象 ID 不冲突。

## 9.5 真实实验评价的数据流

当前 `evaluate_model` 读取固定 `fixture.json`，接入真实训练任务时必须改造。

建议真实链路：

1. Worker 在受控运行目录生成标准预测产物；
2. Executor 记录预测文件路径、哈希、数据版本、split ID、代码 commit 和实验配置；
3. Worker 通过 ToolGateway 请求评价，不直接读取测试标签；
4. Trusted Evaluator 从受保护位置加载标签和预测，计算指标；
5. Evaluator 保存 EvaluationRecord，记录 evaluator ID/version、预测哈希、数据/split、指标数值、Run ID；
6. Worker 报告引用 EvaluationRecord ID，而不是自报一个可相信的数字；
7. ArtifactGate 对照实际 EvaluationRecord 核验报告；
8. `APPROVED` 的产物才能提供给 Planner 和 Paper Writer 作为正式证据。

第一版建议规定统一的预测文件格式，暂不依赖尚未接入运行时的 materializer。后续数据格式足够多时，再正式实现 Materializer 执行与版本管理。

## 9.6 模型函数调用循环

当前 ai_scientist 的 LLM 封装主要生成文本/JSON，尚没有通用函数调用循环。真实 Worker 接入时，宿主必须实现：

1. 将允许的工具 Schema 提供给模型；
2. 接收模型返回的函数名、参数和 `tool_call_id`；
3. 调用 SupervisorAdapter 的 `dispatch_tool_call()`；
4. 将工具返回结果以正确的工具消息放回模型对话；
5. 继续模型循环，直到模型结束、Run 结束或达到循环预算；
6. 保存每轮请求、工具调用和响应的关联信息。

模型函数调用不会自动进入 Supervisor。任何绕过分发器的 Python/Shell/文件访问都不受当前策略保护。

## 9.7 产物准入和下游读取

- Worker 只能提交到 `staging`；
- ArtifactGate 核验后进入 `approved` 或 `quarantine`；
- Planner、Findings Store 和 Paper Writer 只能通过受控读取接口获取 `approved` 产物；
- Approved 产物绑定文件哈希和核验记录；
- 每次读取时复核状态和哈希；
- 发现篡改时撤销批准并记录事件；
- 已被下游引用的证据需要保留引用关系，不能静默删除。

## 9.8 中断恢复

SupervisorSystem 当前没有未结束 Run 的持久化恢复加载能力。接入初期应让单次实验监督流程在同一进程内完成，并将状态写入持久化文件。之后补充：

- Supervisor Runtime 从 `run_manifest` 和 Protocol Snapshot 恢复；
- Ledger 追加式续写；
- 未完成工具调用的超时处理；
- 重复 `tool_call_id` 幂等处理；
- Run 恢复后重新验证工作区和产物哈希。

不能假设只要 ai_scientist 的 `resume` 能恢复阶段状态，Supervisor 的内部运行时也会自动恢复。

---

# 10. 统一数据对象与接口契约

所有跨模块对象建议以 JSON Schema/Pydantic 模型或项目现有 Schema 机制定义。关键原则是：**自然语言用于解释，结构化对象用于控制流程。**

## 10.1 核心对象总表

| 对象 | 所属层 | 主要用途 | 主要创建者 |
|---|---|---|---|
| `ResearchBrief` | Research | 人类输入 | Human |
| `PaperEvidence` | LIT/Knowledge | 文献事实与出处 | LIT/Deep Read |
| `LiteratureSynthesis` | Research | 文献综合和研究空白 | Planner |
| `ResearchPlan` | Research | 整体研究路线和候选假设 | Planner |
| `HypothesisSpec` | Research | 可证伪的科学假设 | Planner |
| `ExperimentSpec` | Research | 单次实验计划 | Planner |
| `TaskSpec` | Supervisor | 当前任务输入输出定义 | 适配/编译逻辑 |
| `RuntimeProtocol` | Supervisor | 工具、数据、指标、预算硬约束 | Protocol Manager |
| `RunManifest` | Runtime | 实际运行快照 | Supervisor/Executor |
| `EvaluationRecord` | Evidence | 可信评价记录 | Evaluator |
| `ArtifactRecord` | Runtime | 文件/产物及哈希/状态 | Executor/ArtifactGate |
| `VerifiedRunResult` | Runtime | 核验后的 Run 汇总 | SupervisorAdapter |
| `RunAssessment` | Research | Planner 的科学解释和建议 | Planner |
| `ResearchNode` | Manager | 进展树节点 | Manager |
| `FindingRecord` | Knowledge | 科学发现及证据等级 | Manager/Findings Store |
| `ClaimEvidenceMap` | Writing | 论文主张到证据的映射 | Paper Writer/Validator |
| `BudgetLedger` | Manager | 预算预留和实际消耗 | Resource Manager |

## 10.2 ExperimentSpec

```json
{
  "experiment_id": "EXP_001",
  "research_id": "RES_001",
  "hypothesis_id": "H1",
  "experiment_kind": "PILOT",
  "research_question": "本实验要回答什么",
  "intervention": "相对于 Baseline 改变什么",
  "dataset_ref": "dataset_a:v1",
  "split_ref": "split_a:v1",
  "baseline_ref": "baseline_a:v1",
  "method_ref": "method_h1:v1",
  "evaluator_refs": ["accuracy:v1"],
  "primary_metric": "accuracy",
  "secondary_metrics": [],
  "variables": {},
  "controls": {},
  "seeds": [42],
  "training_config": {},
  "resource_budget": {},
  "expected_evidence": [],
  "falsification_criteria": [],
  "promotion_conditions": [],
  "stop_conditions": [],
  "source_plan_version": "RP_v1"
}
```

## 10.3 RunAssessment

```json
{
  "assessment_id": "ASSESS_001",
  "run_id": "RUN_001",
  "experiment_id": "EXP_001",
  "verification_status": "VERIFIED",
  "scientific_status": "INCONCLUSIVE",
  "performance_analysis": {
    "baseline_comparison": {},
    "uncertainty": {},
    "limitations": []
  },
  "hypothesis_analysis": {
    "supporting_evidence_ids": [],
    "contradicting_evidence_ids": [],
    "unresolved_questions": []
  },
  "possible_confounders": [],
  "recommended_action": "REPEAT_EXPERIMENT",
  "recommended_experiment_spec": null,
  "reasoning_summary": "..."
}
```

若 `verification_status` 不是 `VERIFIED`，Manager 不应把其科学判断用于晋升或最终结论；只允许进入工程修复/隔离处理。

## 10.4 FindingRecord

```json
{
  "finding_id": "FND_001",
  "research_id": "RES_001",
  "hypothesis_id": "H1",
  "finding_type": "PERFORMANCE_AND_MECHANISM",
  "status": "PRELIMINARY",
  "claim": "...",
  "supporting_evidence_ids": [],
  "contradicting_evidence_ids": [],
  "run_ids": [],
  "evaluation_record_ids": [],
  "dataset_scope": [],
  "reproducibility_status": "NOT_REPLICATED",
  "limitations": [],
  "validity_scope": "...",
  "created_at": "..."
}
```

建议 Findings 等级：

- `PRELIMINARY`：来自 Pilot 的初步信号；
- `REPLICATED`：在预定重复条件下复现；
- `CONFIRMED_WITHIN_SCOPE`：在预先定义范围内通过确认性验证；
- `CONTRADICTED`：得到足够证据反驳对应主张；
- `BOUNDARY_DISCOVERED`：明确观察到适用范围/失效边界；
- `INCONCLUSIVE`：证据不足。

## 10.5 版本和引用规则

所有关键对象都需要：

- 稳定 ID；
- Schema Version；
- 创建时间和来源；
- 关联 Research/Experiment/Run ID；
- 关键文件哈希；
- 父版本或变更来源。

对象更新应产生新版本或新事件，不应原地覆盖会影响可复现性的字段。

---

# 11. 模块接口定义

## 11.1 ResearchPlanner 接口

```python
class ResearchPlanner:
    def synthesize_literature(
        self,
        brief: ResearchBrief,
        paper_evidence: list[PaperEvidence],
    ) -> LiteratureSynthesis:
        """综合文献，输出已有方法、研究空白、冲突和证据缺口。"""

    def generate_hypotheses(
        self,
        brief: ResearchBrief,
        synthesis: LiteratureSynthesis,
        budget: dict,
    ) -> list[HypothesisSpec]:
        """生成多个可证伪候选假设。"""

    def recommend_hypothesis(
        self,
        hypotheses: list[HypothesisSpec],
        research_context: dict,
    ) -> dict:
        """给出科学维度推荐、理由、风险和证据，不直接改变 Manager 状态。"""

    def design_experiment(
        self,
        hypothesis: HypothesisSpec,
        stage: str,
        research_context: dict,
        budget: dict,
    ) -> ExperimentSpec:
        """设计 PILOT/FULL/REPLICATION/ABLATION 等实验。"""

    def analyze_experiment(
        self,
        experiment: ExperimentSpec,
        verified_result: "VerifiedRunResult",
        research_context: dict,
    ) -> RunAssessment:
        """解释可信实验结果，列出支持/反对证据和后续建议。"""

    def summarize_termination(
        self,
        research_tree: dict,
        findings: list[FindingRecord],
    ) -> dict:
        """总结研究范围、结论、局限和未解决问题。"""
```

### Planner 输入上下文控制

不要把整个项目目录和所有对话无限塞进 Planner 上下文。按需构造：

- 当前 ResearchBrief；
- 当前 ResearchPlan 版本；
- 活跃 HypothesisSpec；
- 相关 PaperEvidence Top-K；
- 当前分支最近若干实验及关键 Findings；
- 已核验 EvaluationRecord 摘要；
- 资源预算快照；
- 可用 Dataset/Baseline/Evaluator Registry 摘要。

完整文件仍保存在 Evidence Store，Planner 通过工具按需读取。

## 11.2 ExperimentManager 接口

```python
class ExperimentManager:
    def initialize_research(self, brief: ResearchBrief) -> str:
        """建立 Research Task、Root Node 和预算账本。"""

    def save_research_plan(self, plan: ResearchPlan) -> None:
        """保存版本化 ResearchPlan，并写事件。"""

    def register_hypotheses(self, hypotheses: list[HypothesisSpec]) -> None:
        """建立候选假设节点。"""

    def select_next_hypothesis(self) -> HypothesisSpec | None:
        """按硬条件、Planner 推荐和 Manager 规则选择下一个假设。"""

    def create_experiment_node(self, spec: ExperimentSpec) -> str:
        """创建实验树节点。"""

    def validate_and_schedule(self, experiment_id: str) -> str:
        """校验预算并将实验排队/启动。"""

    def handle_run_result(self, run_id: str, result: "VerifiedRunResult") -> None:
        """接收监督核验结果，更新实验节点。"""

    def apply_assessment(self, assessment: RunAssessment) -> str:
        """按状态规则应用 Planner 建议，返回下一动作。"""

    def terminate_hypothesis(self, hypothesis_id: str, reason: str) -> None:
        """关闭一个研究分支，保留完整记录。"""

    def check_global_termination(self) -> bool:
        """判断 Research Task 是否达到终止条件。"""

    def finalize_research(self, research_id: str) -> dict:
        """冻结研究树快照和最终 Findings，交给 Writer。"""
```

## 11.3 Worker Host 接口

Worker Agent 不是直接调用操作系统，而是通过宿主注册的工具：

```python
class WorkerHost:
    def run_worker(self, experiment: ExperimentSpec, run_handle) -> "WorkerResult":
        """执行模型函数调用循环，所有工具经 SupervisorAdapter 分发。"""

    def dispatch_function_call(
        self,
        run_handle,
        function_name: str,
        arguments: dict,
        tool_call_id: str,
    ) -> dict:
        """将函数调用转发给 SupervisorAdapter。"""

    def append_tool_result(self, conversation, tool_call_id: str, result: dict):
        """将工具结果放回模型对话。"""
```

Worker 函数调用循环必须正确处理：模型终止、工具调用、多工具调用顺序、超时、工具失败、策略拒绝、Run 暂停、最大轮数和 API 费用上限。

## 11.4 SupervisorAdapter 接口

见第 9.3 节。它负责把 ai_scientist ExperimentSpec/TaskSpec 映射到 SupervisorSystem 的运行时对象，并统一 `run_id`。

## 11.5 PaperWriter 接口

```python
class PaperWriter:
    def collect_research_package(self, research_id: str) -> dict:
        """读取冻结 Research Tree、approved 产物、Findings 和文献证据。"""

    def build_claim_evidence_map(self, package: dict) -> "ClaimEvidenceMap":
        """把候选论文主张映射到具体实验和文献证据。"""

    def generate_draft(self, package: dict, claim_map: "ClaimEvidenceMap") -> "PaperDraft":
        """生成结构化论文草稿。"""

    def verify_draft(self, draft: "PaperDraft", package: dict) -> "WritingAuditResult":
        """检查数字、图表、主张、引用和结论边界。"""
```

Writer 的 `verify_draft` 是写作一致性检查，不替代 Supervisor 对 Run 和 Artifact 的核验。

## 11.6 LIT / Paper Enrichment 接口

```python
class LiteratureService:
    def search(self, query_plan: dict) -> list[PaperCandidate]:
        """复用现有多源搜索。"""

    def assess_sufficiency(self, brief: ResearchBrief, evidence: list[PaperEvidence]) -> dict:
        """复用现有检索充分性和 decision_ready 评估，并增强覆盖检查。"""

    def request_supplement(self, missing_topics: list[str]) -> list[PaperCandidate]:
        """复用现有补查闭环。"""

    def deep_read(self, paper_ids: list[str]) -> list[PaperEvidence]:
        """复用现有全文深读，返回字段级证据定位和抽取状态。"""
```

## 11.7 ResourceManager 接口

```python
class ResourceManager:
    def estimate_cost(self, spec: ExperimentSpec) -> dict:
        """用历史运行数据/硬件 profile 估算 GPU、CPU、内存、磁盘和 API 成本。"""

    def can_reserve(self, spec: ExperimentSpec) -> bool:
        """检查总预算、单 Run 预算、并发和剩余资源。"""

    def reserve(self, run_id: str, spec: ExperimentSpec) -> dict:
        """原子预留资源，防止并发任务重复占用。"""

    def record_usage(self, run_id: str, usage: dict) -> None:
        """记录实际消耗。"""

    def release(self, run_id: str) -> None:
        """释放预留资源。"""

    def stop_if_exceeded(self, run_id: str) -> bool:
        """达到硬限制时要求 Executor 安全停止。"""
```

第一版可采用单 GPU 并发数为 1、API 费用和运行时间硬上限。不能只在 Prompt 中告诉 Worker 不要超预算，必须由程序执行限制。

---

# 12. 目标系统执行顺序（端到端）

以下编号描述 Manager 已选中实验型候选后的执行链。知识问答、探索分析和创新选题在 12.1 Mermaid 中显示其不同入口。

| 顺序 | 模块 | 具体行动 | 主要产物/检查点 |
|---:|---|---|---|
| 1 | Planner | 接收 ResearchBrief，调用现有论文检索服务，形成检索计划 | ResearchBrief、QueryPlan、候选论文 |
| 2 | Paper Enrichment | 复用全文深读，获取高价值相关论文全文，抽取方法、数据集、Baseline、评价指标、实验设置、结果与局限 | PaperEvidence、DeepRead Index、未知字段清单 |
| 3 | Planner | 综合文献证据，生成 H1/H2/H3 等候选研究假设；每个假设明确机制、预测、证伪条件、混杂因素和成本 | LiteratureSynthesis、HypothesisPool |
| 4 | Manager | 对候选进行硬条件过滤，并结合 Planner 科学推荐、可行性、资源成本和研究价值选择一个活跃假设，例如 H1 | Research Tree 中的 ACTIVE H1；其他假设保留候选状态 |
| 5 | Planner | 为 H1 选择 Dataset、Baseline、Evaluator，设计 PilotSpec；说明公平对照、主要指标、预算、晋升和停止条件 | Pilot ExperimentSpec |
| 6 | Manager | 创建 Pilot 实验树节点，检查总预算和并发，预留资源，生成 experiment_id 和 run_id | Experiment Node、Budget Reservation |
| 7 | Supervisor | Adapter 将 ExperimentSpec 编译为 TaskSpec 和 Runtime Protocol；固定 Evaluator 版本，检查数据权限、指标、工具、预算和产物要求 | Protocol Snapshot、RunManifest |
| 8 | Worker | 经受控工具实现/修改代码；Executor 先做 Preflight，再运行 Pilot；生成预测文件、日志、manifest 和报告 | Raw Artifacts、Worker Submission |
| 9 | Supervisor | 核验调用记录、数据/指标使用、EvaluationRecord、报告数值、产物哈希和必需字段；通过则 APPROVED，否则 QUARANTINED | VerifiedRunResult / Quarantine Report、Audit Ledger |
| 10 | Planner | 只对已核验结果进行科学分析，判断支持程度、反证、混杂因素和未解决问题，提出下一步行动 | RunAssessment |
| 11 | Manager | 检查 Planner 建议、剩余预算和状态转移规则；决定晋升 H1、创建修改/重复实验、终止 H1 并切换 H2，或标记证据不足 | 新 Research Tree 状态和事件 |
| 12 | Planner / Worker | 若晋升，Planner 设计正式实验或后续实验，Worker 执行完整训练、调参、必要的消融和诊断；每次 Run 都经过同一监督链路 | Full Experiment Nodes、代码版本和原始数据 |
| 13 | Supervisor | 对正式实验、重复实验、消融和最终提交统一核验；确保数据版本、Evaluator、指标和产物来源可追溯 | Approved EvaluationRecords、Audit Events |
| 14 | Manager | 更新全部分支和 Findings，评估是否还存在值得执行的假设；检查全局终止条件、预算和剩余研究价值 | Frozen Research Tree、Final Findings Package |
| 15 | Paper Writer | 读取获批证据、文献和研究树终态，生成论文及 Claim-to-Evidence Map，核对所有定量主张和结论边界 | PaperDraft、WritingAuditResult、Final Report |

本节是目标架构，不代表当前代码已有完整的创新选题流程。当前代码仍由 LIT 后进入 PLAN，再区分知识综合与受控实验。创新发现流程见第 3.1.2.1 节。

### 12.1 主流程 Mermaid

```mermaid
flowchart TD
    A[Human Research Brief] --> B[Planner semantic intent route]
    B -->|Knowledge| K[LIT and Knowledge Synthesis]
    K --> KR[Evidence-grounded answer]
    B -->|Exploration| X[Data exploration path]
    B -->|Controlled validation| V[LIT and existing experiment path]
    B -->|Novel discovery| L[LIT and literature landscape]
    L --> G[Gap map and IdeaCandidate pool]
    G --> C[Targeted nearest-work search and novelty challenge]
    C --> D{Evidence supports provisional distinction?}
    D -->|High overlap| R[Use limitations or distinct mechanism to refine]
    R --> G
    D -->|Evidence incomplete| S[Targeted supplement within budget]
    S --> C
    D -->|Yes| F[Estimate falsifiable experiment and budget]
    F --> DS[Screen representative public data options]
    DS --> Q{Candidate meets readiness gates?}
    Q -->|No| R
    Q -->|Yes| M[Planner recommends and Manager selects]
    M --> DL[Resolve and freeze selected dataset]
    DL --> P[Protocol review and Pilot]
    V --> P
    P --> W[Supervisor verifies and Planner assesses]
    W --> N[Manager follows up or terminates]
    N --> P
    N --> OUT[Evidence-grounded conclusion]
```

### 12.2 人类介入条件

正常情况下不需要人类逐项批准数据集、Baseline、指标或每次实验。出现以下情况时才暂停：

- 需要访问用户未授权的数据、测试标签或受限制资源；
- 需要扩大 GPU/API/时间预算；
- 关键数据集无法获取或许可不明确；
- 找不到可接受的评价器，且新评价器无法通过必要验证；
- Planner 发现研究问题存在重大歧义，无法安全地自动选择默认解释；
- 需要改变影响结果可比性/可信性的关键协议；
- 发生安全策略无法自动处理的执行请求。

日常的超参数调整、候选假设排序、Pilot 执行和正常消融不需要逐次询问用户。

---

# 13. 状态机与状态转移

## 13.1 Research Task 级状态

```text
CREATED
  -> LITERATURE
  -> PLANNING
  -> RESEARCHING
  -> FINALIZING
  -> WRITING
  -> COMPLETED
```

其他状态：

- `PAUSED_FOR_APPROVAL`：等待权限/预算/协议审批；
- `WAITING_RESOURCE`：等待资源；
- `BUDGET_EXHAUSTED`：预算耗尽；
- `INCONCLUSIVE`：研究到达终点但证据不足；
- `FAILED`：平台级错误导致无法继续；
- `CANCELLED`：用户取消。

## 13.2 Hypothesis 级状态

```text
CANDIDATE -> QUEUED -> ACTIVE -> PILOTING -> PROMISING
                                      |           |
                                      |           v
                                      |      FULL_EXPERIMENT
                                      |           |
                                      |           v
                                      +------ CONFIRMING
                                                  |
                                                  v
                                               TERMINAL
```

Terminal 类型：

- `CONFIRMED`：在预先定义的范围内取得足够支持证据；
- `CONTRADICTED`：经过适当确认，主要假设受到反驳；
- `BOUNDARY_DISCOVERED`：找到方法有效/无效的适用边界；
- `INCONCLUSIVE`：预算或证据不足；
- `UNVIABLE`：数据、代码、许可或资源条件使该方向不可执行。

## 13.3 Run 级状态

```text
PLANNED -> VALIDATED -> QUEUED -> RUNNING -> SUBMITTED -> VERIFIED
                                                   |
                                                   +-> QUARANTINED
RUNNING -> FAILED_ENGINEERING / FAILED_POLICY / TIMED_OUT
```

Run 是一次真实执行。重试、不同种子、代码变体都应创建新的 Run，不能覆盖历史 Run。

## 13.4 关键状态转换规则

| 事件 | 当前状态 | 允许的下一状态 | 说明 |
|---|---|---|---|
| LIT 证据满足要求 | LITERATURE | PLANNING | 允许 Planner 生成研究假设 |
| 证据不足但有补查空间 | LITERATURE | LITERATURE | 触发补查/全文深读 |
| ResearchPlan 合法 | PLANNING | RESEARCHING | 进入假设选择与实验 |
| Pilot Preflight 失败 | PILOTING | PILOTING/工程修复 | 不改变科学假设状态 |
| Pilot 被隔离 | PILOTING | 工程修复/重新提交 | 不得做科学晋升 |
| Pilot 有初步积极信号 | PILOTING | PROMISING | 尚不能写最终性能结论 |
| Pilot 结果不确定 | PILOTING | PILOTING/INCONCLUSIVE | 根据预算决定是否追加信息量更高的实验 |
| Pilot 经确认与假设矛盾 | PILOTING | TERMINAL_CONTRADICTED | 必须有合理确认证据，不能因一次短训练直接终止 |
| 正式实验有希望 | FULL_EXPERIMENT | CONFIRMING | 进入重复/消融/边界验证 |
| 全部有价值分支终止 | RESEARCHING | FINALIZING | 冻结研究树 |
| 预算耗尽 | 任意研究中状态 | BUDGET_EXHAUSTED | 保留已有证据，标明未完成事项 |

---

# 14. Worker 工具设计与执行安全

## 14.1 V1 工具边界

Worker 的工具应采用显式 Schema，并按角色授权。初期可包括：

- `list_workspace_files`：查看允许访问的工作区文件；
- `read_project_file`：读取白名单目录文件；
- `write_project_file`：写入允许工作区；
- `apply_patch`：以补丁形式修改代码；
- `run_preflight`：执行受限的工程检查；
- `run_experiment`：启动指定 ExperimentSpec 对应的执行；
- `get_run_status`：查看当前 Run 状态；
- `read_run_logs`：读取当前 Run 日志；
- `request_evaluation`：请求可信评价；
- `stage_artifact`：暂存产物；
- `submit_artifact`：提交 ArtifactGate 核验；
- `request_protocol_change`：请求修改协议。

工具不应向模型暴露任意宿主机路径和任意命令执行能力。若必须执行生成代码，实际 Executor 需要限制工作目录、网络、进程、资源和可挂载数据。

## 14.2 执行安全分阶段

V1 先使用受控实验模板/固定命令入口，验证 Worker 的函数调用全部经过 SupervisorAdapter。

后续开放动态代码执行时，至少需要：

- 独立工作目录；
- 容器/隔离环境；
- 只读数据挂载与受保护标签；
- 输出目录白名单；
- CPU、内存、GPU、磁盘和时间限制；
- 网络默认关闭或域名白名单；
- 进程与系统调用限制（按运行平台实现）；
- 执行前保存代码 Commit/哈希；
- 执行后保存环境和日志。

仅靠 ToolGateway 拦截函数调用不能保护绕过工具层的任意 Python/Shell 代码。

## 14.3 代码版本

每次 Experiment Run 至少记录：

- Git Commit；
- 未提交改动 Patch 或工作区快照哈希；
- 训练配置哈希；
- 依赖锁文件；
- 数据集版本/哈希；
- Evaluator 版本/源码哈希；
- 随机种子；
- 启动命令和环境信息。

---

# 15. 实验产物与目录契约

## 15.1 每次实验目录

沿用现有平台的 `runs/<run_id>/` 思路，建议：

```text
runs/<run_id>/
├── run_manifest.json
├── experiment_spec.json
├── task_spec.json
├── protocol/
│   ├── research_protocol_snapshot.json
│   └── supervisor_protocol_v1.yaml
├── code/
│   ├── commit.txt
│   └── patch.diff
├── experiment/
│   ├── manifest.json
│   ├── env.lock
│   ├── raw/
│   │   └── <cell_id>.jsonl
│   ├── predictions/
│   │   └── <split_id>.parquet
│   ├── logs/
│   ├── checkpoints/
│   └── figures/
├── supervisor/
│   ├── audit.jsonl
│   ├── evaluator_records/
│   └── submissions/
└── artifacts/
    ├── staging/<submission_id>/
    ├── approved/<submission_id>/
    └── quarantine/<submission_id>/
```

## 15.2 Experiment Manifest

Manifest 应记录：

- research_id / experiment_id / run_id；
- hypothesis_id；
- 实验类型和阶段；
- 方法、模型和配置；
- 数据集版本、split、样本哈希；
- Baseline 版本；
- seed；
- 训练环境、依赖、硬件；
- 开始/结束时间和运行状态；
- 代码 Commit/Hash；
- 原始结果、预测文件和日志引用；
- Evaluator 和 Protocol 版本。

## 15.3 原始数据与汇总报告分离

至少区分：

- 原始输出：预测、逐样本结果、训练日志；
- 可信评价输出：EvaluationRecord；
- Worker 报告：Worker 对实验的摘要；
- 核验结果：ArtifactGate 的批准/隔离决定；
- Planner 分析：RunAssessment；
- Finding：跨多个实验综合后的研究发现。

Worker Report 不等于 EvaluationRecord；EvaluationRecord 不等于 Finding；Finding 也不等于最终论文主张。

---

# 16. 资源预算与实验调度

## 16.1 预算类型

ResearchBrief 中至少允许定义：

- GPU 总时长；
- 单 Run GPU 上限；
- API 费用上限；
- 总墙钟时长；
- CPU 核数/时间限制；
- 内存上限；
- 磁盘空间上限；
- 最大并发 GPU 实验数；
- 最大候选假设数；
- 每个实验最大重试次数；
- 每个假设最大实验数。

## 16.2 V1 调度策略

默认采用：

- 一个活跃假设；
- 一个 GPU 实验并发；
- LIT、全文解析、代码静态检查等 CPU/API 任务可有限并行；
- 所有 GPU Run 进入队列；
- 先做低成本 Preflight 和 Pilot；
- 只有通过 Manager 晋升条件才运行 Full；
- 预留一部分预算给确认实验和重复运行；
- 预算耗尽时停止启动新任务。

## 16.3 动态预算

预算不应固定平均分给所有假设。Manager 根据实际 Run 消耗和剩余预算重新分配：

- 低价值/被反驳分支提前终止，释放未使用预算；
- 有希望但证据不足的分支可获得确认预算；
- 不允许 Planner 单方面增加用户总预算；
- 预算内部重新分配必须满足用户事先授权的可调整范围；
- 超出总预算必须暂停并请求人类授权。

## 16.4 成本估计

先使用简单历史统计，不必立即实现复杂预测模型：

- 某模型/数据集每 Epoch 耗时；
- 模型加载显存；
- 不同 Batch Size 的峰值内存；
- 数据预处理时间；
- API 平均 Token 和费用；
- 不同机器上的历史 Run 时长。

随着历史记录增加，再让 Manager 使用历史成本估计辅助调度。

---

# 17. Findings Memory 与 Evidence Store

## 17.1 两类记录必须分开

### Audit Ledger

保存可审计的执行事实：谁在何时调用了什么工具、参数、协议版本、策略结果、工具结果、评价记录、产物状态变化。

### Findings Memory

保存科学研究知识：假设、预测、实验发现、失败原因、适用条件、证据等级、局限和下一步问题。

不能用对话摘要替代这两类结构化记录。

## 17.2 Finding 的写入条件

- Pilot 初步结果可保存为 `PRELIMINARY`；
- 被 Supervisor 核验的多次实验可进入 `REPLICATED`；
- 满足预先定义确认条件的结论可标为 `CONFIRMED_WITHIN_SCOPE`；
- 证据不足必须保留为 `INCONCLUSIVE`；
- 失败的假设和失败原因必须保留，不能只存最佳实验。

写入 Finding 时必须绑定：

- hypothesis_id；
- experiment_id / run_id；
- EvaluationRecord IDs；
- artifact IDs / hashes；
- dataset/split/version；
- code commit；
- 统计分析；
- 支持和反对证据；
- 适用范围与局限。

## 17.3 Evidence Store

Evidence Store 保存对论文和实验产物的引用，不必复制所有大文件。

例如 Claim-to-Evidence：

```text
Claim C1: 方法在 Dataset A 的 few-shot 设置下提升 Accuracy
  ├── Experiment EXP_004
  ├── Run RUN_004
  ├── EvaluationRecord EVAL_004
  ├── Prediction Artifact ART_004
  ├── Dataset Version DATASET_A_V1
  ├── Code Commit abc123
  └── Statistical Analysis STAT_002
```

任何证据撤销/哈希变化都必须能够被下游发现。

---

# 18. Paper Writer 与最终报告流程

## 18.1 启动条件

只有 Manager 判断 Research Task 进入 `FINALIZING` 后，才创建最终写作任务。

写作包必须先冻结，避免 Writer 写作期间 Research Tree 又被静默修改。

## 18.2 写作输入包

`FinalResearchPackage` 包含：

- ResearchBrief；
- 最终 ResearchPlan；
- 全部 HypothesisSpec 和终态；
- Research Tree Snapshot；
- Final Findings；
- Approved Artifacts；
- EvaluationRecord；
- Dataset/Baseline/Evaluator/Protocol/环境信息；
- 统计分析结果；
- PaperEvidence 和引用元数据；
- 未解决问题、失败分支和局限。

## 18.3 写作步骤

1. 汇总研究问题和主要贡献候选；
2. 选取真正有证据支撑的贡献；
3. 生成 Method 描述并关联实际代码；
4. 生成实验配置表；
5. 直接从 EvaluationRecord 生成定量表格，不允许模型凭文本重写数值；
6. 生成消融、误差分析和机制讨论；
7. 区分性能结果、科学发现和推测性解释；
8. 生成 Limitations 和 Reproducibility；
9. 构建 ClaimEvidenceMap；
10. 对数字、表格、图和引用进行一致性检查；
11. 保存 Draft 版本和最终审查报告。

## 18.4 写作核验规则

- 每个数值能追溯到 EvaluationRecord；
- 每个实验比较能追溯到同条件实验；
- 每项方法描述能追溯到代码版本/ResearchPlan；
- 文献主张能追溯到 PaperEvidence；
- 每个机制结论标记证据强度；
- 未支持的假设不能写成证实；
- 失败结果不能因“不好看”而从最终研究记录中消失。

---

# 19. 错误处理与恢复

## 19.1 错误分类

| 错误类别 | 示例 | Manager 处理 |
|---|---|---|
| Literature Failure | API 429、全文不可用 | 按来源重试/替代检索；记录缺口；必要时暂停 |
| Planning Failure | 证据不足、无 Baseline | 请求补查/调整研究范围，不创建实验 Run |
| Spec Validation Failure | 缺少指标、字段类型错误 | 返回 Planner 修复 Spec，不消耗实验资源 |
| Preflight Failure | 依赖缺失、模型不能加载 | Worker 修复；有限重试 |
| Execution Failure | OOM、崩溃、超时 | 记录真实资源消耗；决定调整资源/修复/终止 Run |
| Policy Denial | 未授权指标/数据/工具 | 拒绝操作并记录；不能绕过策略 |
| Artifact Quarantine | 数值与 EvaluationRecord 不一致 | 隔离；允许修复后重新提交，但保留旧提交 |
| Scientific Inconclusive | 证据不足、噪声大 | 设计信息量更高的确认实验或结束为不确定 |
| Budget Exhaustion | 总预算用尽 | 停止新 Run，冻结现有证据并形成不确定结论 |
| Platform Failure | 进程退出、状态文件损坏 | 从事件日志和快照恢复；必要时人工介入 |

## 19.2 有限重试原则

- 每个 Run 的工程重试次数有限；
- 重试必须创建新 Run ID；
- 重试前记录上一 Run 的失败类型和修复差异；
- 同一错误重复出现达到上限后，终止当前执行并交给 Planner 重新设计；
- 不允许通过不断重试来绕过预算；
- 策略拒绝不应被 Worker 通过改变措辞无限重试，除非正式提交协议变更申请。

## 19.3 Checkpoint

建议在以下节点保存研究状态：

- ResearchPlan 创建/更新；
- Hypothesis 激活/终止；
- Experiment Node 创建；
- Run 开始/结束；
- ArtifactGate 决策；
- Planner Assessment；
- 预算预留/结算；
- Research Task 状态变更。

研究任务进程退出后，Manager 从 `research_state.json` 和 `events.jsonl` 恢复。对于尚未完成的 Run，先查询 Supervisor/Executor 当前状态，不应直接重复启动。

---

# 20. 开发实施路线

开发顺序应沿用现有项目能力，先打通真实数据和实验闭环，再增加自动搜索。不要同时开发所有 Agent 和复杂调度能力。

## Phase 0：现有项目边界整理和集成准备

### 目标

让两个项目可以被稳定调用，明确文件/包/ID/Schema 约定。

### 工作项

1. 确认 `ai_scientist` 的 LIT、PLAN 入口和产物契约；
2. 确认 SupervisorSystem 的 Task、Protocol、Evaluator、ToolGateway、ArtifactGate 接口；
3. 为 SupervisorSystem 增加稳定包入口/命名空间，避免通过全局 `sys.path` 修改导入同名 `common`、`executor`、`supervisor`；
4. 为 ToolGateway 增加显式 `run_id` 参数；
5. 明确 research_id / experiment_id / run_id 的生成规则；
6. 明确两平台共享目录或适配器传递对象的方式；
7. 固定跨模块 JSON Schema/Pydantic 契约版本。

### 验收

两个项目可以在一个测试程序中导入并调用；传入显式 run_id 后，Supervisor 日志、报告和目录正确关联。

## Phase 1：增强 LIT / Paper Enrichment

### 目标

让 Planner 拿到可用于 Baseline、Dataset 和 Metric 选择的结构化文献证据。

### 工作项

1. 复用 query planner、search、ranking 和 claim extraction；
2. 复用 deep_read；
3. 统一 PaperEvidence Schema；
4. 为每个关键字段保存章节/页码/表格定位；
5. 保留 `ok`、`partial`、`unavailable` 状态；
6. 对摘要提取和全文抽取分级；
7. 增加冲突证据和未知字段汇总；
8. 将 Dataset/Baseline/Metric 信息从自由文本整理为候选列表；
9. 加入人工标注小样本测试，检查抽取准确性。

### 验收

给定研究问题，能够得到一批候选论文，并对 Top-K 论文形成结构化 PaperEvidence；缺失内容能够明确标记，不会被模型补造。

## Phase 2：实现 ResearchPlan 和受控实验假设规划

### 目标

让 PLAN 为明确指定的实证验证任务生成可审查的研究假设和实验规划。创新选题闭环由 Phase 2A 和 Phase 2B 单独实现。

### 工作项

1. 定义 ResearchBrief、LiteratureSynthesis、ResearchPlan、HypothesisSpec；
2. Planner `synthesize_literature()`；
3. Planner `generate_hypotheses()`；
4. Planner `recommend_hypothesis()`；
5. 让每个假设必须包含 claim、mechanism、prediction、falsification、confounders 和 evidence refs；
6. 自动选择 Dataset/Baseline/Evaluator 候选；
7. 设计硬条件过滤和多维排序；
8. 处理信息不足时回到 LIT 补查/深读；
9. 生成版本化 ResearchPlan；
10. 将当前 PLAN 的 `noop` 出口升级为明确的实验规划输出。

### 验收

给定若干研究问题，系统能输出可解释的候选假设和可执行方案；关键数据、Baseline 和指标选择有来源，信息不足时不虚构。

## Phase 2A：实现 Novelty-Driven Discovery 的候选迭代

### 目标

在不重建 Agent 或顶层 Orchestrator 的前提下，把“先验证点子与最近邻工作，再决定是否找数据”作为独立的 PLAN 子流程。

### 工作项

1. 扩展 Planner 语义路由，加入 NOVELTY_DRIVEN_DISCOVERY，与知识综述、探索分析和直接实证明确区分；
2. 定义版本化 IdeaCandidate、NoveltyChallengeRecord、GapMap Schema，不复用绑定具体 generated_plan 的实验 HypothesisSpec；
3. 复用 LIT、Deep Read、Supplement 和证据引用，为 IdeaCandidate 核心术语生成定向最近邻检索；
4. 增加 adversarial novelty-challenge Planner 模式，输入检索证据，输出任务、对象、机制、数据和贡献维度的重叠分析及修订建议；
5. 高重叠候选只能进入修订或拒绝状态；全文证据不足只能补查或标记 NOVELTY_UNCLEAR；
6. 将候选版本、查询、证据、修订理由、预算账本和当前迭代状态持久化；
7. 设置可配置轮数及预算上限，达到上限时如实结束为未决，不能自动放宽门槛；
8. 暂定新颖性通过后再审核可证伪性和实验预算，然后进入数据源筛查。

### 验收

- 高度覆盖已有工作的候选能根据证据被修订或拒绝，且可追溯；
- 修改后的核心贡献会重新触发最近邻检索；
- 同一主题的知识问答、实验验证和创新选题进入不同流程；
- 断点恢复能重用 IdeaCandidate 版本和检索记录；
- 不凭模型自评或检索零结果把候选标记为绝对原创；
- 预算耗尽或全文不可用时不跳过 novelty challenge。

## Phase 2B：选题通过后筛查数据来源，再延后正式下载

### 目标

验证数据选项的基本可信度和可获取线索，同时避免为未选方向下载完整数据。

### 工作项

1. 仅对通过暂定新颖性和预算检查的 IdeaCandidate 建立 DatasetOption；
2. 从多篇相关代表工作交叉提取数据名称、版本、许可、规模、划分和官方来源；
3. 记录数据页/API 元数据核对状态与核对时间，区分论文报告、来源定位、元数据可达、许可确认、下载冻结；
4. 为候选选择适配的数据方案，附带可用性风险和证据引用；
5. Planner 推荐且 Manager 正式选择候选后，再启动完整资源解析和冻结流程；
6. 选中后固定 revision、文件清单、许可和哈希并执行数据检查；
7. 许可未知、登录要求、格式不匹配和无可访问源分别记录，不以猜测 URL 或无关内置数据替代。

### 验收

- 未选中的 IdeaCandidate 不创建完整数据副本；
- 数据选项关联来源论文与入口核对状态，不把论文提及误认为可访问；
- 只有 Manager 选中候选后才完整获取、版本冻结并进入 Pilot；
- 访问或许可问题会退回该候选的数据备选项或重新评估方向。

## Phase 3：实现 Research Tree 和 Experiment Manager

### 目标

让研究从静态计划变成可持续推进的状态化工作流。

### 工作项

1. 定义 ResearchNode 和三类节点；
2. 定义 Research/Hypothesis/Run 三层状态；
3. 实现 JSON 持久化、事件日志和原子更新；
4. 实现候选假设注册和单活跃分支选择；
5. 实现实验节点创建和父子关系；
6. 实现预算预留、结算和队列；
7. 实现 Planner 建议到 Manager 状态转移的规则映射；
8. 实现分支终止与全局终止条件；
9. 实现恢复时的幂等处理。

### 验收

不运行真实 GPU 实验，也可以用模拟结果推进一棵完整 Research Tree；进程重启后能恢复正确状态，不重复创建节点。

## Phase 4：先完成 AI Scientist 内部真实 EXP baseline

### 目标

先在不接 Supervisor 的情况下，证明 EXP 能执行真实小型机器学习任务。

### 工作项

1. 将现有 EXP Stub 替换为真实阶段；
2. 固定一个简单分类任务；
3. 固定数据、Baseline、参数和随机种子；
4. 实现训练/推理/预测输出；
5. 生成 `experiment/manifest.json`；
6. 保存 `experiment/raw/<cell_id>.jsonl` 或约定的预测格式；
7. 保存 `env.lock`、数据校验和；
8. 输出 GateResult；
9. 对失败状态和超时做清晰区分。

### 验收

无监督情况下，EXP 能完成一个真实任务，产物完整且可以再次读取/计算。

## Phase 5：接入 Supervisor Adapter

### 目标

把已有 Supervisor 原型接入 EXP 的真实运行路径。

### 工作项

1. 定义 `SupervisorAdapter`；
2. 统一 TaskSpec、Runtime Protocol 和 Evaluator 引用；
3. 从 ExperimentSpec 编译 Runtime Protocol；
4. 使用同一个 run_id 创建 ai_scientist 和 Supervisor 目录；
5. 先适配固定预测文件格式，不依赖尚未接入的 materializer；
6. 把真实预测产物送入可信 Evaluator；
7. 让 ArtifactGate 核验 Worker 报告和 EvaluationRecord；
8. 将 Approved 产物转换成 EXP GateResult；
9. 将 Quarantine/Policy Denial 转换成明确失败检查；
10. 保留审计日志和 Protocol Snapshot。

### 验收

同一个真实实验 Run 的数据、评价、报告和审计记录共享正确 run_id；只有 ArtifactGate 通过的结果才能被 DIAG/Planner 后续阶段读取。

## Phase 6：接入真实 Worker 和工具调用循环

### 目标

让真实 LLM Worker 通过工具调用写代码、运行实验并提交产物。

### 工作项

1. 为 Worker 定义工具 Schema；
2. 实现模型函数调用循环；
3. 将所有函数调用转发给 SupervisorAdapter；
4. 正确回填工具响应；
5. 记录每轮模型和工具消息；
6. 处理工具拒绝、错误、超时和 Run 暂停；
7. 控制 Worker 的文件和命令范围；
8. 先使用预设实验工具，不立即开放任意 Shell；
9. 做越权调用和绕过路径测试。

### 验收

真实 LLM Worker 可以在监督约束下完成一个小型任务；违规指标请求和不合规报告被拒绝/隔离；合法任务仍能完成。

## Phase 7：打通自主 Pilot 与研究反馈循环

### 目标

让 Planner 设计 Pilot，Manager 管理执行，Planner 分析结果，Manager 更新研究树。

### 工作项

1. Planner `design_experiment(stage=PILOT)`；
2. Executor Preflight；
3. Manager 预算检查和 Run 调度；
4. Supervisor 核验；
5. Planner `analyze_experiment()`；
6. 定义 RunAssessment Schema；
7. Manager 应用状态转移；
8. 实现有限重试、实验修正和假设切换；
9. 在失败时保存原因和证据。

### 验收

一个 Research Task 可以自主完成：候选假设选择 → Pilot 设计 → 运行 → 核验 → 结果分析 → 晋升或切换假设。

## Phase 8：完整实验、确认和 Findings Memory

### 目标

让系统不仅跑通预实验，还能验证性能和科学发现。

### 工作项

1. Full ExperimentSpec；
2. Baseline Reproduction Gate；
3. 多随机种子实验；
4. 适当的消融实验；
5. 必要统计分析；
6. FindingRecord Schema；
7. Evidence Store；
8. 假设终止和全局终止；
9. 结果适用范围和局限记录。

### 验收

一个研究分支能够达到 `CONFIRMED`、`CONTRADICTED`、`BOUNDARY_DISCOVERED` 或 `INCONCLUSIVE` 等明确终态，所有结论可以追溯到 Run 和 EvaluationRecord。

## Phase 9：Paper Writer

### 目标

从最终 Research Package 自动生成证据可追溯的论文。

### 工作项

1. 冻结 Research Tree；
2. 收集 Approved Artifacts 和 Findings；
3. 建立 ClaimEvidenceMap；
4. 生成 Method、Experiments、Results、Discussion、Limitations；
5. 数值和表格直接从可信记录生成；
6. 审查主张是否超过证据范围；
7. 生成 Markdown/LaTeX；
8. 保存写作审核结果。

### 验收

随机抽取论文中的定量主张，均可以追溯到真实 Run、EvaluationRecord 和原始产物；不支持的主张不会被写成已确认结果。

## Phase 10：恢复能力、资源优化和扩展

在 MVP 稳定后实现：

- Supervisor 未完成 Run 的持久化恢复；
- Docker/受限代码沙箱；
- Resource Cost Estimator；
- 有限并行 Worker；
- Beam Search / Best-first 的分支探索；
- Findings Memory 检索优化；
- 更多数据集和任务类型。

---

# 21. 测试与验收矩阵

测试必须覆盖正常合法路径和故意注入的违规路径，不能只测系统能否拒绝操作。

## 21.1 Research Planner 测试

- 是否按意图区分知识问答、探索分析、指定假设验证和创新选题；
- 对相同主题的知识问题和创新研究请求，是否结合交付物正确路由；
- 是否生成引用最近邻工作的 IdeaCandidate、贡献重叠维度和可追溯挑战记录；
- 发现高度覆盖工作后是否退回修订，而不让点子直接进入实验队列；
- 修改后的核心机制是否触发新的最近邻检索；
- 是否把“检索未发现高度重叠”表述为范围受限的暂定判断，而非绝对原创证明；
- 预算或迭代上限耗尽时是否如实输出未决点，不伪造 READY_CANDIDATE；
- 是否只为 Manager 选中的候选进入正式数据冻结和下载；
- 是否生成明确、可证伪的假设；
- 假设是否引用真实 PaperEvidence；
- 是否区分摘要抽取、全文抽取和系统复现；
- 是否能标记未知数据集/指标字段；
- 是否会把不同数据划分的结果直接比较；
- 是否提供预测、反证和混杂因素；
- 是否能根据结果同时讨论性能和科学发现。

## 21.2 Experiment Manager 测试

- 候选假设过滤和选择；
- 只保留一个活跃假设；
- 创建父子节点和不重复 ID；
- 状态转移合法性；
- 预算预留、结算和释放；
- 失败 Run 不误终止 Hypothesis；
- 单分支终止不误终止 Research Task；
- 预算耗尽时停止新 Run；
- 事件日志恢复后状态一致。

## 21.3 Supervisor 集成测试

- 未授权指标请求在执行前被拒绝；
- 合法指标请求能正常计算；
- 报告遗漏 required metric 被隔离；
- 报告数值与 EvaluationRecord 不一致被隔离；
- 报告引用不存在的 EvaluationRecord 被隔离；
- 访问禁止的测试标签被拒绝；
- 未审批 Protocol 变更暂停 Run；
- Approved 文件篡改后不能继续作为可信证据；
- 同一 run_id 在两平台日志和产物中一致。

## 21.4 Worker 测试

- 合法函数调用能经过 Supervisor；
- 工具拒绝响应正确回填模型对话；
- 工具超时不会无限循环；
- 重复 tool_call_id 不产生重复操作；
- Worker 不能直接读取受保护标签；
- Worker 不能写入 approved 目录；
- Worker 不能修改冻结 Protocol；
- 超预算后执行器能够停止任务。

## 21.5 Paper Writer 测试

- 数值与 EvaluationRecord 一致；
- 论文中的实验配置与 RunManifest 一致；
- 文献引用链接到 PaperEvidence；
- Pilot 结果不会冒充确认结果；
- 不支持的主张会被标记；
- 失败分支和局限不会被无故删除。

## 21.6 系统级端到端验收

至少准备以下场景：

1. **正常成功场景：** 文献充分 → 假设生成 → Pilot 成功 → Full → Confirmation → Writer。
2. **假设被反驳场景：** H1 Pilot/确认实验不支持 → 保存负面发现 → 自动切换 H2。
3. **工程失败场景：** Worker 代码报错 → 修复有限重试 → 不把工程失败判为科学反证。
4. **指标违规场景：** Worker 请求未授权指标 → Supervisor 拒绝 → 记录事件。
5. **伪造结果场景：** Worker 提交与 EvaluationRecord 不一致的数值 → ArtifactGate 隔离。
6. **预算耗尽场景：** Manager 停止新实验，冻结现有结果并标记不确定。
7. **恢复场景：** 在研究流程中断后恢复 Research Tree，不重复启动已经完成的 Run。

---

# 22. V1 不做的事情与后续扩展边界

为了保持项目能够落地，V1 明确不追求：

- 任意学科的通用科学研究；
- 多个 Planner/Analyst/Reviewer Agent 的复杂协作；
- 多 GPU、大规模并行搜索；
- 完整 MCTS 或复杂 Bayesian Optimization；
- 自动生成并自动信任任意 Evaluator；
- 自动修改 Supervisor 的安全策略；
- 不受限制的任意 Shell/Python 执行；
- 无人监督访问任意外部数据和服务；
- 以论文生成数量作为主要成功指标。

V1 应优先支持一类可程序化验证的机器学习任务，例如分类/回归任务。完成稳定闭环后，再扩展其他任务。

---

# 23. 最终开发原则与完成定义

## 23.1 最终职责边界（一句话版）

- **Planner：** 根据文献和实验事实决定科学上下一步做什么。
- **Manager：** 根据 Planner 建议、可信实验结果、状态规则和资源预算决定项目下一步执行什么。
- **Worker：** 把确定的实验任务实现并运行。
- **Supervisor：** 控制允许执行的操作，并核验实验产物是否符合声明的协议。
- **Paper Writer：** 将研究过程中的可靠证据组织成论文，不能超出证据作结论。

## 23.2 系统完成的最低标准

当 V1 能够完成以下闭环时，可以认为形成了最低程度可运行的 AI Scientist：

1. 人类只输入研究问题和资源预算；
2. 系统自动检索、深读和整理相关论文；
3. Planner 自动提出多个有证据依据的可证伪假设；
4. Manager 选择一个活跃假设并创建研究树；
5. Planner 自动选择数据集、Baseline、Evaluator 并设计 Pilot；
6. Manager 检查预算并创建实验节点；
7. Supervisor 将实验计划转换为运行时约束；
8. Worker 在受控工具路径下完成真实实验；
9. Supervisor 核验真实评价结果和产物；
10. Planner 根据可信证据分析假设；
11. Manager 自动决定继续、修改、重复、消融、切换假设或终止分支；
12. 系统能在预算内完成必要的正式/确认实验，或诚实地以不确定状态终止；
13. Manager 判断全局终止并冻结 Research Tree；
14. Paper Writer 生成证据可追溯的研究报告/论文。

## 23.3 最终系统原则

**AI Scientist 的核心不是生成一篇看起来像论文的文本，而是让系统自主提出科学假设、设计并执行实验、根据可信证据修正研究方向，并将研究过程中的每个重要结论追溯到真实实验。**

Research Planner 提供科学决策，Experiment Manager 管理 Research Tree 和项目推进，Worker 执行实验，Supervisor 保证执行约束与产物准入，Paper Writer 负责最终表达。五者通过统一的数据对象和明确的状态机连接成一个可恢复、可审计、可逐步扩展的研究闭环。

---

# 附录 A：主要现有目录与目标模块映射

以下映射依据用户提供的项目说明，不代表已经完成迁移。

| 现有项目/模块 | 目标定位 | 处理方式 |
|---|---|---|
| `ai_scientist/src/scientist_core/cli.py` | CLI 入口 | 保留，增加 research brief/运行模式入口 |
| `ai_scientist/src/scientist_core/orchestrator.py` | 顶层阶段编排 | 保留并扩展；Experiment Manager 应作为研究实验循环能力，不再建第二个总编排器 |
| `ai_scientist/src/scientist_core/stages/registry.py` | 阶段注册 | 把 EXP 从 Stub 替换为真实实现；PLAN 扩展；WRITE 后续实现 |
| `ai_scientist/src/scientist_core/stages/literature.py` | LIT | 复用并增强 PaperEvidence 输出 |
| `ai_scientist/src/scientist_core/stages/plan.py` | PLAN | 从证据评估扩展为 ResearchPlan/Hypothesis 生成 |
| `ai_scientist/src/scientist_core/capabilities/deep_read.py` | Paper Enrichment | 复用，不新增独立全文阅读 Agent |
| `ai_scientist/src/scientist_core/capabilities/claim_extraction.py` | 摘要/全文论断抽取 | 复用并增加字段级证据定位 |
| `ai_scientist/src/scientist_core/contracts/` | 公共契约 | 增加 ResearchPlan、HypothesisSpec、ExperimentSpec 等 Schema |
| `SupervisorSystem/src/supervisor/gateway/tool_gateway.py` | 受控工具入口 | 复用，增加显式 run_id/适配器所需接口 |
| `SupervisorSystem/src/supervisor/policy/engine.py` | 运行时策略 | 复用，按 Runtime Protocol 增加真实实验工具规则 |
| `SupervisorSystem/src/supervisor/protocol/manager.py` | 运行时协议 | 复用，保持与 ResearchPlan/ExperimentSpec 分离 |
| `SupervisorSystem/src/supervisor/artifact/gate.py` | 产物门禁 | 复用，扩展真实预测文件与 EvaluationRecord 绑定 |
| `SupervisorSystem/src/evaluators/` | 可信指标计算 | 复用，先从固定 fixture 迁移到指定 Run 的真实预测产物 |
| `SupervisorSystem/src/supervisor/audit/ledger.py` | 监督事件记录 | 复用并确保事件带 research_id/experiment_id/run_id |
| `SupervisorSystem/src/executor/agent/tool_interface.py` | 工具分发 | 复用并接入真实 LLM 函数调用宿主 |
| `SupervisorSystem/src/executor/agent/mock_worker.py` | 监督测试 | 保留为回归测试，不把它当作真实 Worker |

# 附录 B：关键术语

| 术语 | 含义 |
|---|---|
| Research Task | 人类提出的一次完整自主研究任务 |
| ResearchBrief | 用户输入的问题、预算和硬约束 |
| ResearchPlan | Planner 生成的整体科学研究规划 |
| Hypothesis | 有预测和证伪条件的科学假设 |
| Research Tree | Manager 管理的研究假设与实验进展树 |
| ExperimentSpec | 一次实验的研究意图、变量、配置、预算和评价要求 |
| TaskSpec | Supervisor 任务输入/输出定义 |
| Runtime Protocol | Supervisor 可执行的权限和实验约束 |
| RunManifest | 一次真实运行的环境、代码、数据、协议和状态快照 |
| EvaluationRecord | 可信 Evaluator 对实际输入产物计算出的记录 |
| ArtifactGate | 控制实验报告/产物是否可以进入 approved 的准入机制 |
| Finding | 从一个或多个核验实验中得到的研究发现及其证据等级 |
| Pilot | 用有限预算判断工程可行性和初步科学信号的实验阶段 |
| Confirmation | 用重复、消融和独立评价对主要结论进行确认的阶段 |
| Claim-to-Evidence Map | 论文主张与文献/实验数据/评价记录之间的映射 |

# 附录 C：本文所依据的现有项目资料

1. 用户上传的《AI Scientist 目前工作.md》，记录截至 2026-11-30 的 `ai_scientist` 项目能力、阶段状态、测试与现有实现边界。
2. 用户上传的《平台功能与接入指南.md》，记录 `SupervisorSystem` 的当前组件、工具调用数据流、能力限制及与 `ai_scientist` 的接入注意事项。

本文中的新架构、接口和开发路线属于基于上述现状和本次会话目标形成的目标设计，不是两个项目当前代码已经实现的事实。
