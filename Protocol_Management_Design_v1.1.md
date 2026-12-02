# AI Scientist 实验协议管理设计文档

**文档版本：** v1.1
**状态：** 架构设计提案（待结合代码实现逐项落地）
**适用范围：** AI Scientist 平台中研究约束、评价规范、假设级实验设计、协议审核、协议变更与实验执行的全生命周期管理。
**本版主要修订：** 引入独立的 Protocol Review Agent；将研究基本约束与评价规范分阶段确定；增加按假设分支审核、局部阻断和协议修复闭环。

---

## 1. 设计目标与核心结论

实验协议不应只是 Worker 执行时的一段提示词，也不应是一份由 Planner 生成后便默认正确的配置文件。它是连接**科学设计**与**受控执行**的关键契约：一方面规定实验如何检验假设，另一方面为 Supervisor 提供可执行、可审计的约束。

本设计需要解决五个问题：

1. 如何共享研究任务的硬约束，同时允许不同假设采用不同实验设计和评价方式？
2. 如何避免 Planner 生成的错误指标或不合理方案被全局锁定，导致 Research Tree 中所有假设一起停摆？
3. 谁负责独立审理协议的科学有效性、可执行性和变更合理性？
4. Planner 与 Worker 如何申请修改协议，同时避免直接覆盖已生效规则？
5. 如何保证执行、评估结果和历史协议版本之间可以追溯？

### 1.1 核心设计结论

本设计建议采用四层协议对象，以及一个包含 Agent 审理能力的 Validator 子系统：

| 层级 | 对象 | 建立时机 | 核心作用 |
|---|---|---|---|
| 研究边界 | `ResearchCharter` | 初步任务理解后、假设展开前 | 固定研究范围、预算、安全、权限、数据使用底线等 |
| 评价规范 | `EvaluationContract` | 初始假设池和数据/指标调研后逐步形成 | 定义共同评价标准；允许合理的假设级评价配置 |
| 假设实验 | `ExperimentProtocol` | 选定某个假设后 | 规定该假设的实验组、对照组、变量、方法、指标、统计与交付物 |
| 单次执行 | `RunManifest` | 每次执行前创建并在运行中补充 | 固定本次使用的协议版本、代码、数据、环境和实际执行事实 |

`ResearchCharter` 与 `EvaluationContract` 可以由系统中的 `TaskContract` 聚合管理，但二者应分别具有状态与版本，不能因为研究边界已确定，就误认为主要指标也必须提前完全锁定。

**Protocol Validator 应包含独立的 Protocol Review Agent。** 它不仅检查格式和硬规则，还要审理指标是否适合研究问题、实验设计能否检验假设、协议变更是否合理，并向 Planner 提出有根据的修订意见。确定性规则引擎负责可明确判断的硬约束；Review Agent 负责科学语义审查；Experiment Manager 负责最终状态和版本管理。

### 1.2 职责原则

- **先确定边界，再逐步确定评价方式：** 研究范围和预算可以较早确定；指标、Evaluator 与统计计划应在文献、数据和假设信息足够后确定。
- **全局约束与分支状态分离：** 真正的任务级硬约束可以影响所有分支；单个指标或单个假设协议的问题，原则上只阻断受影响的分支。
- **Agent 审理，Manager 生效：** Review Agent 能判断、质疑、要求补充证据并提出修订建议，但不直接覆盖 Active Protocol。
- **先审核、后生效：** 新协议或变更必须通过规则检查和必要的语义审理。
- **版本不可覆盖：** 已锁定版本只读；修改创建新版本，历史运行继续绑定原版本。
- **执行和设计分离：** Planner 负责提出科学方案；Protocol Review Agent 负责独立审理；Experiment Manager 管理状态和版本；Supervisor 负责运行时强制执行；Evaluator 负责可信评估。
- **不把未知误判为正确：** Validator 可以返回“证据不足”或“需要人工判断”，不能将未发现错误等同于科学正确。

---

## 2. 协议对象与边界

### 2.1 ResearchCharter：研究任务基本约束

ResearchCharter 在人类提交研究问题后，经 Planner 初步理解和调研形成。它不应过早规定所有具体指标和实验方法，而是先明确研究任务的稳定边界。

建议内容：

| 类别 | 典型字段 | 管理原则 |
|---|---|---|
| 研究范围 | research question、研究对象、适用范围、排除范围 | 明确研究问题，防止无审批地改变目标 |
| 资源边界 | 总预算、时间、Token、GPU/CPU、最大并行数 | Manager 负责执行预算约束 |
| 数据原则 | 数据许可要求、隐私约束、来源要求、禁止使用的数据类型 | 规定底线，不必此时锁定唯一数据集 |
| 安全与权限 | 工具权限、文件访问、网络访问、系统命令范围 | Supervisor 运行时执行 |
| 科学诚信底线 | 禁止数据泄漏、禁止伪造结果、保留失败实验、完整记录 | 所有假设和运行继承 |
| 交付要求 | 代码、配置、日志、评估记录、论文证据等最低要求 | ArtifactGate 可检查可形式化的部分 |
| 可追溯要求 | 代码版本、数据指纹、环境、随机种子、评估版本 | RunManifest 必须记录 |

ResearchCharter 可以较早锁定，但对研究范围、预算和安全边界的调整仍须经过正式 Amendment。它不应把尚未验证的候选指标当作全局硬约束。

### 2.2 EvaluationContract：评价规范

EvaluationContract 负责定义“怎样判断实验结果”。它应在 Planner 已初步形成假设池，并完成必要的数据集、领域指标和 Evaluator 调研后逐步形成。

**不要求所有假设无条件共用同一个 Primary Metric。** 推荐支持两种模式：

1. **Shared Evaluation Profile：** 多个假设研究同一结果构念、可以公平比较时，共享主要指标、数据划分原则和 Evaluator。
2. **Hypothesis-specific Evaluation Profile：** 不同假设研究不同结果维度时，允许各自定义主要指标和分析方案，但必须说明差异原因，不能将不可比的指标简单合并排名。

EvaluationContract 至少应记录：

- 目标构念/结果维度（例如总体分类性能、少数类召回、推理成本）；
- 主要指标及其选择依据；
- 次要指标及其用途；
- 指标定义、计算公式和指标注册表引用；
- Evaluator 实现、版本和可信度检查；
- 数据集、标签和数据划分是否支持该指标；
- 统计分析计划、重复次数和不确定性表达；
- 哪些假设共享此 profile，哪些假设使用独立 profile；
- 不适用情形、限制与尚未解决的问题。

EvaluationContract 可以经历 `DRAFT`、`UNDER_REVIEW`、`PARTIALLY_APPROVED`、`APPROVED` 等状态。它应按 Profile 或假设范围记录审核状态，而不是只保存一个覆盖整个任务的通过/失败布尔值。

**指标审理要区分两个问题：**

- *概念有效性*：这个指标是否真正测量研究问题所关心的东西？由 Review Agent 结合文献、假设和数据特性审理，复杂情况需人工判断。
- *实现正确性*：指标代码是否按定义正确计算、输入是否正确、是否有数据泄漏？由可信 Evaluator、注册表、单元测试和程序检查验证。

二者缺一不可。一个实现正确的 Accuracy 仍可能不适合验证少数类识别能力；一个概念上合适的 Macro-F1，也可能因为实现或数据传入错误而算错。

### 2.3 ExperimentProtocol：假设级实验协议

每个需要验证的假设拥有独立 ExperimentProtocol。协议继承 ResearchCharter，并绑定一个已经通过审核的 Evaluation Profile；如果评价规范尚未通过，则该假设可以停留在设计状态，不能进行声称验证了假设的结果型实验。

建议字段：

| 类别 | 典型字段 | 说明 |
|---|---|---|
| 身份与继承 | `protocol_id`、`hypothesis_id`、`charter_version`、`evaluation_profile_id/version` | 明确归属与继承版本 |
| 科学问题 | `testable_question`、`hypothesis_statement`、`expected_mechanism` | 将宽泛假设转成可检验问题 |
| 实验设计 | `treatment`、`control`、自变量、因变量、控制变量 | 明确实验组与对照组 |
| 数据与方法 | `dataset_ref`、预处理、baseline、model/method | 具体化假设级实验内容 |
| 评估方案 | 主要/次要指标引用、Evaluator、统计计划 | 绑定已审核 Profile，可提出新增指标申请 |
| 重复与稳健性 | seeds、repeats、cross-validation、敏感性分析 | 根据任务决定 |
| 资源安排 | 单次预算、时间、工具需求 | 不得突破 Charter 总预算 |
| 执行步骤 | procedure、preflight checks、stop conditions | Worker 可执行的步骤 |
| 产物要求 | expected artifacts、required logs、result schema | 便于 Gate 核验 |
| 有效性威胁 | 混杂因素、偏差、局限和缓解方式 | 记录设计风险 |

假设之间可以有不同实验步骤、模型、对照与统计方案。若要进行横向比较，应明确哪些结果具有可比性；不可比时应分开解释，而不是强制转为同一分数。

### 2.4 RunManifest：单次执行记录

RunManifest 是单次运行的不可变执行快照，不是可由 Worker 编辑的协议。

至少记录：

- `run_id`、ExperimentProtocol ID/版本/哈希；
- ResearchCharter 版本/哈希与 Evaluation Profile 版本/哈希；
- 代码仓库、commit SHA、工作区状态；
- 数据集版本或文件指纹；
- 环境、依赖、容器镜像摘要；
- 参数、随机种子、资源额度；
- Worker、Supervisor、Evaluator 版本；
- 开始/结束时间、退出状态、执行日志；
- 产物路径及哈希、独立评估记录和 Gate receipt。

协议 v2 获批，不会把之前按 v1 执行的 RunManifest 自动变成 v2。

### 2.5 层级约束关系

一次运行的有效约束为：

`ResearchCharter + applicable EvaluationProfile + ExperimentProtocol + RunManifest`

- Charter 定义全局硬边界；
- EvaluationContract 定义共享或分支适用的评价规则；
- ExperimentProtocol 把某个假设变成具体实验；
- RunManifest 记录一次实验到底怎样执行。

若存在冲突，子级不能放宽父级硬约束。对指标配置则先判断它是否属于共享 Profile；若某个假设有合理的独立评价目标，应通过独立 Profile 审核，而不是机械拒绝所有差异。

---

## 3. 生成时机与工作流

建议采用以下流程：

1. Human 提供研究问题、研究领域和资源预算。
2. Planner 初步理解任务并检索论文、候选数据集、常见指标、基线方法和可用工具。
3. 创建 ResearchCharter 草案，先明确研究范围、预算、数据原则、安全和诚信约束。
4. Protocol Validator 审核 ResearchCharter；通过后由 Experiment Manager 锁定版本。
5. Planner 形成初始 Hypothesis Pool。此时允许假设还不完整，但应有问题、预期机制和初步证据。
6. Planner 继续调查每个假设所需的数据、结果构念、候选指标和可用 Evaluator。
7. 创建 EvaluationContract 草案：识别可以共享的评价 Profile，以及需要独立 Profile 的假设。
8. Protocol Validator 审理评价规范。若某个 Profile 有问题，只将其标记为待修订/阻断，不自动阻断无关分支。
9. Experiment Manager 选择具备条件的假设；Planner 为其生成 ExperimentProtocol。
10. Protocol Validator 审核具体 ExperimentProtocol。通过后 Manager 锁定版本。
11. Supervisor 将已锁定协议编译为运行时权限和执行策略。
12. Worker 在受控环境中执行；Evaluator 独立计算指标；ArtifactGate 检查产物。
13. Planner 分析证据，提出继续、终止、增加实验或修改协议的建议。
14. 所有协议修改均经过 Amendment 流程；新版本用于新运行。

### 3.1 不同阶段允许做什么

| 阶段 | 可以进行 | 不应进行 |
|---|---|---|
| ResearchCharter 尚未通过 | 文献检索、数据/能力发现、问题澄清 | 超出已确认边界的实验执行 |
| Evaluation Profile 待审核 | 指标调研、指标实现测试、数据标签检查、设计讨论 | 以未审查指标产生正式假设验证结论 |
| 某个假设协议待审核 | 继续其他独立分支、补充证据、做不产生科学结论的工程 Preflight | 执行该假设的正式结果型实验 |
| 协议已批准 | 按协议运行、收集和核验产物 | 绕过 Supervisor 或自行改变协议 |

**工程 Preflight 与科学 Pilot 必须区分。** Preflight 可以验证依赖安装、数据接口、Evaluator 是否运行、单批次调用是否成功；它不应被当作支持或反驳科学假设的实验结果。若指标尚未通过审理，可以测试指标代码和已知输入输出，但不能把这种测试结果冒充科学发现。

---

## 4. Protocol Validator 子系统设计

### 4.1 定位：确定性校验 + 独立审理 Agent

Protocol Validator 不是单一的 `if/else` 函数，也不是一个可以自行管理整个研究流程的全权 Agent。建议将它设计成一个子系统，包含：

1. **Protocol Rule Checker：** 确定性规则引擎，校验 Schema、版本、预算、继承、权限、指标注册和工具能力等。
2. **Protocol Review Agent：** 独立的 LLM 审理 Agent，理解研究问题、假设、文献证据、数据特性、指标定义和变更理由，判断协议科学上是否有充分依据，并提出可操作修订意见。
3. **Evidence/Capability Adapters：** 为审理 Agent 提供受控查询能力，例如查论文证据、数据集 Schema、指标注册表、Evaluator 文档和 Backend 能力。
4. **Validation Orchestrator：** 组织规则检查、Agent 审理、修订重审和最终报告，保证所有审核有迹可循。

**Agent 的审理权与协议管理权分离。** Review Agent 可以给出 `APPROVED` 建议、驳回理由、问题定位和建议 Patch；但不能直接修改 Active Protocol、批准自己的变更、启动实验或扩大预算。Experiment Manager 才是协议版本与状态的唯一权威管理者。

### 4.2 为什么需要 Review Agent

规则引擎可以发现“指标不存在”“数据字段缺失”“预算超限”，却难以独立判断“这个指标能否回答研究问题”。例如：

- 研究问题关注少数类识别，但 Planner 只选了 Accuracy；
- 研究假设声称降低推理成本，却只测量模型准确率；
- 实验组和对照组同时改变多个因素，无法将效果归因于假设中的机制；
- 研究假设讨论泛化能力，但只在单一固定划分上做一次评估；
- 某个数据集虽然有标签，但标签定义与假设中的目标构念不一致。

这些需要基于上下文的语义判断、证据核查和修订建议。Review Agent 应把自己当成独立审稿人，而不是 Planner 的附属格式检查器。

### 4.3 Review Agent 的职责

**负责：**

- 审核 ResearchCharter、EvaluationContract、ExperimentProtocol 及其 Amendment；
- 检查指标与研究问题、假设、数据、标签及预期机制的匹配程度；
- 检查处理组、对照组、控制变量、混杂因素和统计设计；
- 判断设计是否可检验，结果解释是否超出实验能支持的范围；
- 查询可信文献证据、数据集元信息、Evaluator 定义和 Backend 能力；
- 发现问题时给出严重级别、理由、证据位置和修订建议；
- 对 Planner/Worker 的修改请求做差异审查和影响分析；
- 明确指出无法判断的部分，并请求更多证据或人工审理。

**不负责：**

- 自主生成并决定整套科学假设；
- 替 Planner 选择整个 Research Tree 的研究方向；
- 管理预算、排程、分支状态和协议正式版本；
- 直接修改 Active Protocol 或历史 RunManifest；
- 运行完整科学实验并自行宣布其结果有效；
- 代替领域专家解决需要专业裁决的重大科学争议。

### 4.4 Agent 可使用的受控工具

可以给 Review Agent 提供只读或沙箱工具：

- `search_literature_evidence(query)`：查询文献和证据摘录；
- `inspect_dataset_schema(dataset_ref)`：查看字段、标签、样本量、类别分布等元信息；
- `inspect_metric_registry(metric_ref)`：读取指标定义与适用条件；
- `inspect_evaluator(evaluator_ref)`：读取可信计算实现、版本和测试状态；
- `run_metric_unit_tests(evaluator_ref)`：在合成样例或固定测试样例上测试指标实现；
- `inspect_backend_capabilities(backend_ref)`：确认执行能力和资源约束；
- `compare_protocol_versions(old, candidate)`：读取差异和受影响字段。

不建议提供：直接改写协议文件、任意执行 Worker 实验代码、直接访问/篡改正式测试结果、提交正式版本、改变预算或授予权限等工具。

### 4.5 输入与输出

统一输入对象 `ProtocolReviewRequest` 应包含：

- 协议全文、类型、目标范围和当前状态；
- ResearchCharter、HypothesisSpec、Evaluation Profile 等上游对象及版本；
- 相关文献证据引用；
- 数据集 Schema、指标定义、Evaluator 与 Backend 能力；
- 若为变更审理：`base_version`、服务端生成的 diff、申请理由、证据、受影响的 runs 和结果可见性状态。

统一输出对象 `ProtocolValidationReport` 示例：

```json
{
  "validation_id": "pv-...",
  "target_id": "evaluation-profile-H1",
  "target_version": 1,
  "scope": "hypothesis:H1",
  "verdict": "NEEDS_REVISION",
  "blocking_issues": [
    {
      "issue_id": "metric-fit-001",
      "severity": "high",
      "field_path": "primary_metric",
      "reason": "当前指标不能充分反映假设关注的少数类识别能力",
      "evidence_refs": ["..."],
      "required_action": "重新选择主要指标，或提供适用性论证"
    }
  ],
  "warnings": [],
  "suggested_patches": [],
  "alternative_options": [],
  "branch_impact": ["H1:BLOCKED_FOR_RESULT_RUNS"],
  "human_review_required": false,
  "reviewer_model_version": "...",
  "rule_set_version": "...",
  "created_at": "..."
}
```

建议 Verdict：

| Verdict | 含义 | Manager 后续动作 |
|---|---|---|
| `APPROVED` | 本次审核范围内的必需检查通过 | 可锁定对应范围 |
| `APPROVED_WITH_WARNINGS` | 无阻断问题，但存在已记录风险 | 按策略决定是否允许运行 |
| `NEEDS_REVISION` | 有可修正问题 | 退回 Planner 修改并重审 |
| `REJECTED` | 违反硬约束或存在不可接受缺陷 | 不得锁定该候选版本 |
| `PARTIALLY_APPROVED` | 部分 Profile/分支通过，其他部分待处理 | 只放行通过的范围 |
| `HUMAN_REVIEW_REQUIRED` | 证据不足或影响重大，Agent 无法可靠裁决 | 暂停受影响范围并升级人工 |

报告必须区分事实、推断、风险和未知，不得只输出一个笼统“合理性评分”。

### 4.6 核心审理维度

#### A. 结构与引用（Rule Checker）

- Schema、必填字段、数据类型和范围是否合法；
- ID、版本、父级引用是否存在；
- 指标、Evaluator、数据集和 Backend 是否注册；
- 必需日志和产物是否声明；
- 协议是否能够序列化、保存和加载。

#### B. 全局约束与继承（Rule Checker）

- 子协议是否遵守 ResearchCharter；
- 是否超出数据、工具、网络、文件和系统权限；
- 预算是否超过总预算或剩余预算；
- 是否绕过明确禁止项；
- 是否存在内部冲突，例如允许在测试集调参却又声称测试集隔离。

#### C. 指标与评价有效性（Review Agent + Rule Checker）

- 指标所测量的构念是否对应研究问题；
- 指标能否反映假设关注的效果/机制；
- 指标是否对类别不均衡、数据规模或任务结构敏感；
- 数据集是否具有正确的标签和必要字段；
- 指标定义、聚合方式和统计量是否清晰；
- Evaluator 实现是否可信，是否经过已知输入/输出测试；
- 是否需要辅助指标来避免单一指标造成误导；
- 不同假设的指标是否可比，若不可比，报告是否避免错误排名。

#### D. 科学可检验性（Review Agent）

- 假设是否明确、可支持或反驳；
- 实验是否能够区分预期机制与其他解释；
- 处理组与对照组是否具有可解释的差异；
- 是否控制关键变量、识别混杂因素；
- 数据和方法是否适合回答问题；
- 统计方案、重复次数和不确定性表达是否合理；
- 是否存在数据泄漏、测试集调参或选择性报告风险；
- 结论是否超出实验设计能支持的范围。

#### E. 可执行性与证据（Rule Checker + Review Agent）

- 数据集、Evaluator、Backend 是否可访问；
- 环境、算力、预计运行次数与预算是否匹配；
- 协议关键选择是否有文献、数据说明或明确任务依据；
- 文献引用是否真正支持相应主张；
- 是否明确记录设计局限和未验证前提。

### 4.7 Review Agent 的质量要求

1. **独立性：** 不把 Planner 自己的论证直接当作正确答案；应读取原始证据和规则。
2. **可解释性：** 每项问题定位到具体字段、理由、证据或规则。
3. **可修复性：** 尽量提出可执行的修订意见、替代指标或需要补充的证据。
4. **保守性：** 高风险不确定项不得自动放行；必要时升级人工。
5. **一致性：** 相同版本规则和输入应保持稳定；确定性检查必须可重复。
6. **防自我审查：** 审理上下文和提示应与 Planner 的生成任务区分；重要任务可用独立模型或独立审理提示。
7. **证据优先：** 明确区分文献事实、模型推断和建议。
8. **不越权：** 不提交 Active Protocol、不启动实验、不决定预算、不修改历史结果。
9. **可追溯：** 保存审理输入哈希、Review Agent 模型/提示版本、Rule Set 版本和审核报告。
10. **可校准：** 用人工标注的正反例评估误拦率、漏检率和建议可采纳率。

---

## 5. 错误指标与局部阻断：避免 Research Tree 全局停摆

这是本设计的关键修订。不能把“某个指标尚未通过审核”直接等同于“整个研究任务不允许继续”。

### 5.1 阻断范围必须与问题范围一致

| 问题所在 | 默认影响范围 | 可以继续的工作 |
|---|---|---|
| ResearchCharter 的核心研究目标或硬安全边界错误 | 整个任务可能暂停 | 允许在安全范围内继续澄清问题和收集证据 |
| 共享 Evaluation Profile 的指标不合适 | 继承该 Profile 的分支暂停结果型实验 | 继续文献调研、替代指标比较、数据探索和其他独立 Profile 分支 |
| H1 专属指标不合适 | 仅 H1 阻断 | H2/H3 若使用已通过审核的 Profile，可以继续 |
| H1 的对照设计存在缺陷 | 仅 H1 协议待修订 | 其他独立假设照常推进 |
| Evaluator 实现测试失败 | 使用该 Evaluator 的分支暂停正式评估 | 修复实现、运行合成测试，其他 Evaluator 分支可继续 |
| 某个 Backend 不存在 | 依赖该 Backend 的分支标记为不可执行 | 其他能力匹配的分支继续；也可尝试发现新 Backend |

只有当问题确实是全任务共享的硬约束（例如研究目标本身矛盾、数据使用不合规、预算为零或安全边界无法满足），才应阻断整个任务。
只有资源预估超出边界、可重试调用耗尽，或预实验/确认实验的已核验结果足以反驳预测时，才将该方向标为终止失败。协议意见、指标适用性或方案字段问题先退回修订；超限原因记录在分支和总览中，不能写成科学反证。

### 5.2 分支级状态建议

Research Tree 的节点应有独立协议状态，而不是只依赖 TaskContract 的一个全局 `valid` 布尔值：

- `NEEDS_EVALUATION_DESIGN`：尚未确定合适的评价方式；
- `UNDER_PROTOCOL_REVIEW`：协议正在审理；
- `NEEDS_REVISION`：需要 Planner 修改；
- `BLOCKED_FOR_RESULT_RUNS`：当前协议不能产生正式科学结果；
- `READY_FOR_PILOT`：协议通过，允许低成本科学 Pilot；
- `READY_FOR_FULL_RUN`：通过必要 Pilot/Preflight 后可正式运行；
- `CONDITIONS_LIMITED`：资源预估或调用重试上限阻止实验继续，并记录具体条件；
- `RUNNING`、`COMPLETED`、`TERMINATED`：运行与分支结果状态。

Experiment Manager 应支持 `PARTIALLY_APPROVED`：H1 未通过，不代表 H2/H3 必须一起等待。

### 5.3 指标不合理时的修复路径

例：Planner 为“改善少数类识别”的 H1 选择 Accuracy。

1. Rule Checker 核实评价器已获批准、指标在其支持清单中，且实现、输入契约和样例测试可用；这只说明系统能算，不说明指标适合问题。
2. 新指标若能用已支持的安全配方表示，可由 Planner 提交定义和预期样例。当前通用配方只覆盖已登记公式，包括回归任务的逐样本公式求均值；Validator 独立重算样例并检查类型、方向和范围，Review Agent 核对预期值的独立推导依据。
3. 需要新算法、全局统计或额外标签的指标，须先实现可信 Evaluator，补充固定输入/输出测试并由 Supervisor 登记、核对源码哈希；Planner 不能仅凭指标名称或自行生成代码取得批准。
4. Protocol Review Agent 再判断指标是否对应假设目标构念、数据标签和可比性。任一可修问题都返回 `NEEDS_REVISION`，指出字段和建议，不把指标问题判成假设被反驳。
5. Manager 仅退回受影响分支。Planner 修订后 Rule Checker 和 Review Agent 按新版本复审，通过后才创建批准版本并允许执行。

如果所有假设都依赖同一个不合适的共享指标，则所有依赖该 Profile 的结果型运行都应暂停，但任务仍可继续搜索替代指标、数据集和文献，不能伪造一个未通过审核的评价方案。

### 5.4 有边界的修订循环

建议流程：`Draft -> Review -> Critique -> Planner Revision -> Re-review`。

- Review Agent 应给出具体问题与修复建议，不应只返回“失败”。
- Planner 可以接受建议、提出反证或提交其他方案。
- Review Agent 必须针对新版本和实际差异重新审理，不能沿用旧结论。
- 协议生成阶段按协议类型和字段路径分别计数，同一位置最多自动修改两次；不同位置独立计数。达到上限仍未通过时保留审核意见，将分支转人工或暂缓，不判定科学假设失败。
- 初次调用外，同一模型请求最多自动重试五次，仅重试超时、网络、限流和服务端暂时错误；不可重试的 HTTP 错误立即记录。训练源码可以按日志修复五次；仍失败时记录最后错误条件并标记执行条件受限。Supervisor 的评价、暂存和提交会生成审计事件，不自动重放这些带状态变更的操作。
- 不允许 Review Agent 自己生成修改、自己批准、自己激活同一版本，形成无独立审查的闭环。

---

## 6. 新协议审核流程

```text
Human Research Brief
        |
        v
Planner: initial literature / data / capability discovery
        |
        v
ResearchCharter Draft
        |
        v
Protocol Validator
   | Rule Checker + Protocol Review Agent
   |       | NEEDS_REVISION -> Planner修订 -> 重新审理
   |       + HUMAN_REVIEW_REQUIRED -> 人工决策
   + APPROVED
        |
        v
Experiment Manager locks ResearchCharter
        |
        v
Planner: Hypothesis Pool + per-hypothesis evidence
        |
        v
Planner: EvaluationContract / Evaluation Profiles
        |
        v
Protocol Validator reviews each profile independently
        | PARTIALLY_APPROVED: only approved profiles pass
        | NEEDS_REVISION: return affected profile to Planner
        + HUMAN_REVIEW_REQUIRED: pause affected scope
        |
        v
Experiment Manager selects executable hypothesis branch
        |
        v
Planner: ExperimentProtocol Draft
        |
        v
Protocol Validator reviews scientific design + executability
        |
        v
Experiment Manager locks approved version
        |
        v
Supervisor compiles runtime constraints
        |
        v
Worker executes -> Evaluator -> ArtifactGate
```

### 6.1 生效规则

- ResearchCharter、Evaluation Profile、ExperimentProtocol 分别管理状态与版本。
- 只有对应审核范围通过的对象才能锁定。
- `PARTIALLY_APPROVED` 只放行明确通过的 Profile/分支。
- Experiment Manager 是 Active Protocol 的唯一状态管理者。
- Supervisor 只能加载 Manager 已锁定的版本。
- 协议中的硬约束如果无法转成运行时检查，必须显式报告“无法强制执行”，不能假装已监督。

---

## 7. 协议变更管理（Protocol Amendment）

协议可以修改，但不能直接覆盖。Planner 与 Worker 都可以说明字段位置、修改原因和建议值，由 Protocol Validator 独立审理科学理由、执行能力和影响；Experiment Manager 只激活通过审核的新版本。协议生成阶段的字段修订计数与运行后的 Amendment 计数分开保存。

### 7.1 变更发起权限

| 发起者 | 可以做什么 | 不可以做什么 |
|---|---|---|
| Planner | 提出科学设计、指标、数据、统计方案等变更并给出证据 | 直接覆盖 Active Protocol 或批准自己的变更 |
| Worker | 报告不可执行条件、环境异常、数据差异、协议冲突，并提交请求 | 自行改变指标、数据划分、权限或 active 协议 |
| Protocol Review Agent | 审理请求、指出风险、提出替代方案/建议 Patch | 直接写入 Active Protocol、批准自己的 Patch、启动实验 |
| Rule Checker | 校验规则、版本、预算、权限和字段差异 | 进行超出规则能力的科学裁决 |
| Experiment Manager | 检查状态、调用审核、创建新版本、更新状态和 run 绑定 | 绕过 Validator 生效协议 |
| Supervisor | 拦截违规行为、记录执行偏差、发起变更事件 | 自行放宽协议或追认违规操作 |
| Human | 审批高影响、争议性或系统无法裁定的变更 | — |

Planner 或 Worker 的流程为：发现问题 -> 提交 `ProtocolChangeRequest` -> 受影响操作暂停/隔离 -> Validator 审理 -> Planner 补充或落实修订（如需要）-> Manager 创建新版本 -> 新 RunManifest 绑定新版本。

### 7.2 变更请求数据结构

```json
{
  "change_request_id": "pcr-...",
  "target_protocol_id": "protocol-...",
  "base_version": 1,
  "requested_by": "planner",
  "reason": "为什么现有协议需要变更",
  "evidence_refs": ["..."],
  "changes": [
    {
      "field_path": "primary_metric",
      "proposed_value": "macro_f1",
      "rationale": "该指标更能反映假设关注的类别均衡效果"
    }
  ],
  "observed_result_state": "NOT_OBSERVED",
  "affected_run_ids": [],
  "urgency": "normal"
}
```

`old_value` 与实际 diff 应由服务端基于 `base_version` 生成，不应信任申请人自报的旧值。

同一修改按字段路径、服务端读取的原值和建议值识别。运行阶段重复提出完全相同的修改，最多接受两次，第三次直接拒绝；换字段或换原值/建议值分别计数。该计数不与协议生成阶段的两次退修共用。

### 7.3 变更类别与审核级别

| 变更类型 | 例子 | 审核要求 | 人工审批策略 |
|---|---|---|---|
| 文档性变更 | 不改变含义的说明修正 | Schema + diff | 通常不需要 |
| 执行细节 | 日志路径、兼容性依赖 | Rule Checker + Review Agent 简审 | 视风险 |
| 实验设计 | 新增对照、改变参数范围、增加消融 | 完整科学审理 + 预算影响 | 重要变更建议人工 |
| 指标/Profile 变更 | 更改 Primary Metric、Evaluator、统计检验 | 完整指标适用性审理 + 影响分析 | 已观察结果后通常需要人工 |
| 数据规则变更 | 更换核心数据集、修改划分、改变测试集使用方式 | 数据合规 + 科学审理 | 通常需要人工 |
| 全局边界变更 | 研究范围、总预算、权限 | ResearchCharter Amendment | 高影响必须人工 |
| 安全/权限扩张 | 新增网络/文件/系统操作权限 | 安全规则检查 | 高风险必须人工 |

### 7.4 变更审理的必查事项

- 字段差异是否完整，有无未声明隐式变化；
- 是否违反 ResearchCharter 或其他父级约束；
- 是否改变假设的可检验含义、结果构念或结论解释范围；
- 已完成、运行中、排队中的哪些 Run 受影响；
- 申请时是否已经观察当前实验结果；
- 新增算力、调用、运行次数和数据访问成本；
- 新旧结果能否比较，是否需重跑基线或对照；
- 是否需要新建 Evaluation Profile 或独立实验分支；
- 同一字段原值到建议值的组合是否已被重复请求两次；
- 是否需要人工审批或确认性实验。

### 7.5 结果可见后的变更

如果申请人在观察到实验结果后，修改 Primary Metric、数据划分、停止条件或成功标准，必须标记为 `POST_RESULT_AMENDMENT`。

- 不得把新规则追溯应用到旧 RunManifest。
- 基于现有结果发现的新指标或新分析可以保留，但应标记为 `exploratory`。
- 若要形成确认性结论，应基于新协议版本创建独立 Confirmatory Run；根据需要使用新的数据划分或独立验证数据。
- Review Agent 应特别审查是否存在为了得到更好结果而更换指标/标准的风险。

### 7.6 版本与并发控制

- 协议版本只增不改，例如 v1、v2、v3；
- 保存内容哈希、父版本、变更请求、审核报告、审批者和生效时间；
- 变更请求必须基于明确 `base_version`；过期请求需重新生成 diff 并审核；
- 运行开始后，RunManifest 固定绑定版本；如需变更，暂停受影响运行并为新版本创建新 run；
- 历史协议、运行和审计记录只读。

---

## 8. 各模块职责与接口

### 8.1 Planner

- 初步调研研究问题、文献、数据和能力；
- 提出 ResearchCharter 草案、假设池、Evaluation Profiles 和 ExperimentProtocols；
- 根据 Review Agent 的意见补充证据和修订协议；
- 根据运行结果提出变更请求；
- 在 `REVISE_EXPERIMENT` 时明确给出字段位置、原因和建议值；
- 不直接覆盖 active 协议、不批准自己的变更。

### 8.2 Protocol Validator

- 编排 Rule Checker 与 Protocol Review Agent；
- 审理新协议及协议变更；
- 对指标与假设的适配性、科学可检验性、数据和 Evaluator 适配性给出判断；
- 返回结构化问题、严重级别、证据、修订建议和影响范围；
- 普通可修问题退回 Planner；判断不确定或影响重大时要求人工介入；
- 支持按 Profile/假设分支部分通过；
- 保存审理记录；不管理正式版本、不启动实验。

### 8.3 Experiment Manager

- 管理 ResearchCharter、EvaluationContract、ExperimentProtocol 的状态和版本；
- 维护 Research Tree 的分支级协议状态；
- 根据预算、可执行能力和审核结果调度分支；
- 触发新协议审核和 Amendment 审核；
- 只把已通过的审核范围转为 Active；
- 把准确的协议版本绑定到 RunManifest。

### 8.4 Supervisor

- 从 Manager 获取已锁定协议；
- 将权限、工具、数据、预算和产物要求编译为运行时策略；
- 在工具调用、文件访问和实验执行边界拦截违规操作；
- 记录执行偏差；
- 对不合规产物拒绝或隔离；
- 发现协议缺陷时产生事件，由 Planner/Review Agent/Manager 走变更流程，不自行修改规则。

### 8.5 Worker

- 读取已锁定协议并执行；
- 通过 Supervisor 暴露的受控工具访问数据、文件和命令；
- 提交代码、配置、日志、预测和结果等产物；
- 遇到不合理或不可执行协议时提交变更请求；
- 请求必须包含字段位置、原因和建议值，不能自行改动 active 协议；
- 不直接编辑 active 协议、Evaluator、审计日志或审核报告。

### 8.6 Evaluator 与 ArtifactGate

- Evaluator 是可信、版本化、可复现的指标计算组件；
- 尽可能基于原始预测、标签或结果重算指标，不接受 Worker 单方面声称的分数；
- ArtifactGate 检查交付物、格式、哈希和来源；
- 返回核验记录给 Supervisor；Worker 不能伪造通过状态。

---

## 9.

### 9.1 逻辑服务接口示意

```python
class ProtocolRuleChecker:
    def check(self, request) -> "RuleCheckReport":
        ...


class ProtocolReviewAgent:
    def review(self, request, rule_report) -> "ReviewAgentReport":
        ...

    def review_amendment(self, request, diff, impact_report) -> "ReviewAgentReport":
        ...


class ProtocolValidator:
    def validate_new_protocol(self, request) -> "ProtocolValidationReport":
        ...

    def validate_amendment(self, request) -> "ProtocolValidationReport":
        ...


class ExperimentManager:
    def activate_approved_version(self, target_id, validation_id) -> str:
        ...

    def apply_approved_amendment(self, change_request_id, validation_id) -> str:
        ...

    def bind_protocol_to_run(self, run_id, protocol_refs):
        ...
```

以上为逻辑接口。关键原则是：Review Agent 返回审核结果和建议；只有 Experiment Manager 的受控接口可以创建正式版本、更新 Active 状态和绑定运行。

---

## 10. 验收测试与质量评估

不能只测试 Validator 能否返回 JSON，还要测试它能否识别科学设计问题、提供修订路径、正确隔离受影响分支，并阻止未经审核的协议进入执行。

### 10.1 确定性规则测试

| 场景 | 预期结果 |
|---|---|
| 缺少必需字段 | `NEEDS_REVISION`，不能锁定 |
| 指标尚无可信实现 | `NEEDS_REVISION`，说明缺少的配方、Evaluator 或注册信息，不判假设失败 |
| Evaluator 不存在或测试失败 | 依赖该 Evaluator 的 Profile 退修或待人工处理，不能锁定 |
| 子协议突破 Charter 权限/预算 | 阻断 |
| 版本引用过期 | 阻断并要求基于最新版本重提 |
| 已锁定协议被直接覆盖 | 写入失败并记审计事件 |
| 部分 Profile 通过 | 返回 `PARTIALLY_APPROVED`，只放行已通过分支 |

### 10.2 Protocol Review Agent 科学审理测试

建立人工标注的正反例，至少覆盖：

- 少数类任务只使用 Accuracy；
- 推理成本假设却只测精度；
- 实验组和对照组同时改变多个关键因素；
- 研究问题与数据集标签不匹配；
- 测试集反复调参；
- 结果指标实现正确但概念上不适用；
- 候选替代指标存在但数据集缺少必要字段；
- 不同假设指标不可直接比较，却要求 Manager 做统一排名。

验收重点：Review Agent 能指出问题、说明证据和影响范围，提出合理修订方向；不要求它保证发现所有科学问题。

### 10.3 局部阻断与修复闭环测试

| 场景 | 预期结果 |
|---|---|
| H1 指标不合适，H2 Profile 已通过 | H1 阻断，H2 可继续，不冻结全局 Research Tree |
| 共享 Profile 不合适，H1/H2 均依赖它 | H1/H2 的正式结果型运行暂停；文献/指标发现和其他独立分支继续 |
| Planner 接受 Reviewer 建议并修订 H1 | 新版本重新审理，通过后只激活 H1 新版本 |
| Planner 反驳 Reviewer 并提供新证据 | Reviewer 基于新证据重新审理，不机械重复旧结论 |
| 同一协议字段两次修改后仍未解决 | 保留审核报告并暂缓该分支；不同字段分别计数，不标记为科学反证 |
| 评价规范未批准时尝试科学 Pilot | 阻止产生正式验证结论；允许工程 Preflight/指标单元测试 |

### 10.4 Amendment 测试

- Planner 修改次要指标：提交请求、审理、通过后生成新版本。
- Worker 发现数据路径无效：只能提交请求，不能直接修改 active 协议。
- Worker 请求修改 Primary Metric：触发完整指标审理与影响分析。
- 已观察结果后修改成功标准：标记 `POST_RESULT_AMENDMENT`，旧 Run 不变，必要时要求确认性新实验。
- 变更超出 ResearchCharter：必须先走 Charter Amendment。
- 变更期间发生版本更新：拒绝用旧 `base_version` 直接覆盖。
- 同一字段、原值和建议值组合的请求出现第三次：拒绝该请求并保留计数及理由；Validator 不确定时转人工审理。

### 10.5 Supervisor 与执行集成测试

1. 正常 Worker 调用：允许协议明确授权的操作。
2. 未授权数据或工具：Supervisor 拦截并记录。
3. Worker 伪造指标：Evaluator 从原始结果重算并发现不一致，ArtifactGate 隔离产物。
4. Worker 试图直接改协议：系统拒绝并记录。
5. RunManifest 版本绑定：每次运行可追溯到准确的 Charter、Evaluation Profile 和 ExperimentProtocol 版本。
6. 可安全重放的单次模型或工具操作在首次调用外最多重试五次（总计最多六次尝试）；耗尽后结束受影响方向并记录最后错误条件。Supervisor 不在同一 Run 内自动重放评价、暂存或提交；符合重试条件的失败实验会创建新 Run 并保留独立审计记录。运行失败不能写成科学反证。

### 10.6 建议评估指标

- 硬规则违规拦截率；
- 科学设计审核的人工一致率、Precision/Recall；
- 合法协议误拦率；
- Review Agent 修订建议采纳率；
- 分支级阻断是否准确（错误的全局阻断率）；
- 审核报告可解释率；
- Amendment 可追溯率；
- RunManifest 协议版本绑定率；
- 协议硬约束的 Supervisor 执行覆盖率。

---

## 11. 分阶段实施建议

### P0：对象、版本与硬规则

- 建立 ResearchCharter、EvaluationContract/Profile、ExperimentProtocol、RunManifest Schema；
- 实现协议版本、哈希、只读历史和 run 绑定；
- 实现规则检查：继承、预算、权限、指标注册、Evaluator 和字段完整性；
- 支持按 Profile/假设分支记录审核状态。

**完成标准：** 硬规则不合规的协议不能锁定；一个分支失败不会自动阻断无关分支。

### P1：Protocol Review Agent

- 实现独立的 Review Agent 提示、输入上下文和工具权限；
- 支持指标适用性、科学可检验性、对照公平性、混杂因素和数据匹配审理；
- 返回结构化问题、证据引用、修订建议和分支影响；
- 建立人工标注审核集，评估误拦、漏检和建议质量。

**完成标准：** Agent 不只是给分，而能针对典型协议缺陷给出可解释、可修订的审理意见；不具备 Active Protocol 写权限。

### P2：修订闭环与 Amendment

- Planner 和 Worker 提交变更请求；
- Review Agent 审查新协议和差异；
- 协议生成按协议类型和字段路径最多自动修改两次；运行后 Amendment 按相同字段修改指纹单独计数；
- 单次模型或工具操作在首次调用外最多重试五次（总计最多六次尝试），耗尽后保存调用失败条件；
- Manager 创建新版本、更新状态、绑定新运行；
- 引入结果后变更识别和人工审批策略。

**完成标准：** 任意角色无法绕过审核覆盖 active 协议；修订循环可结束、可升级人工，历史运行不变。

### P3：Supervisor 深度集成

- 将已批准协议编译为运行时规则；
- 连接工具调用、数据访问、预算、Evaluator、ArtifactGate；
- 验证未授权操作、产物伪造和协议变更绕过均可拦截。

**完成标准：** 系统不只审查协议文本，还能在真实 Worker 执行期间执行约束并核验结果。

---

## 12. 最终设计结论

本设计不是“所有假设共用一份完整协议”，也不是“每个假设从零开始且互不约束”。推荐采用：

1. **ResearchCharter** 在研究早期固定任务边界、预算、安全、权限和诚信底线，不提前锁死尚未验证的指标。
2. **EvaluationContract** 在初始假设池、文献、数据和指标调研后逐步确定；支持多个假设共享 Profile，也支持有充分理由的假设级 Profile。
3. **ExperimentProtocol** 为每个假设规定具体实验方法和对照设计，继承 Charter 并绑定通过审核的 Evaluation Profile。
4. **RunManifest** 固定单次运行的协议版本和实际执行事实。
5. **Protocol Validator** 由确定性 Rule Checker 和独立 Protocol Review Agent 组成。Agent 负责审理、质疑、诊断和提出修订建议；Rule Checker 负责硬约束；Experiment Manager 负责版本管理和生效。
6. **局部问题局部阻断。** 指标或某个假设协议有问题，原则上只阻断依赖它的分支；其他分支、文献调研、指标发现和工程 Preflight 可以继续。只有真正的全局硬约束问题才暂停整个任务。
7. **失败类型分开记录。** 预估资源超出任务预算时该方向标记资源不可行；只有经核验且足以反驳的预实验或确认实验结果才标记假设受反驳；协议退修和调用条件失败都不等于科学反证。
8. **修订与重试有边界。** 协议生成阶段同一字段最多自动修改两次；运行后相同字段原值到建议值最多请求两次，第三次拒绝；单次模型或工具操作首次调用后最多重试五次，并记录最后失败条件。
9. **结果可见后的指标或成功标准变更需要人工评估。** 不追溯修改旧运行；探索性分析与确认性新实验分开记录。
10. **Supervisor 负责执行监督，不替代协议审理。** 它只加载已批准并锁定的协议，执行权限拦截、事件记录、结果复核和产物隔离。

整体闭环为：

**研究问题与边界（Human/Planner）→ 研究与指标发现（Planner）→ 协议起草（Planner）→ 硬规则检查 + 独立审理（Protocol Validator / Review Agent）→ 状态和版本生效（Experiment Manager）→ 运行时约束（Supervisor）→ 受控执行（Worker）→ 独立评估（Evaluator）→ 结果反馈与协议变更（Planner + Review Agent + Manager）。**

这一设计保留了 Planner 的科学创造性，同时增加了独立审理与纠错机制；并通过分支级状态管理，避免单个错误指标或局部协议缺陷不必要地冻结整个 AI Scientist 研究流程。
