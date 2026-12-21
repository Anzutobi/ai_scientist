# 12 · 证据约束的 Best-First 假设树搜索

> 状态：修订设计稿，暂不实现。  
> 目标：将当前线性的 `Idea Card → Review → Revision → Feasibility` 流程，升级为有预算、可恢复、证据约束的 Best-First 假设搜索。  
> 设计原则：复用现有 Schema、Novelty Review、Feasibility、Claim Contract 和数据审计门禁；新增搜索控制层，不重写 EXP、Worker 或 Supervisor。

## 本次修订的关键决定

1. 将“证据覆盖”限定为**已有事实、背景和研究缺口主张的证据支撑程度**。新提出的假设、预测和证伪条件不要求已有文献证明。
2. 将证据支持、研究缺口和可检验性分开记录，不再用“证据缺口越大越新颖”的单一公式计算新颖性。
3. Pareto 比较只针对已完成必要评估、目标值可比较的节点；未评估节点进入待审查队列，不用虚构分数参与排序。
4. Best-First 负责决定下一步扩展哪个节点；最终选择从所有通过审查的节点中产生，不强制只能选择结构上的叶节点。
5. 明确节点状态、预算扣减、暂停恢复和回退行为，避免重复扩展、遗漏待审节点或预算耗尽后仍执行回退流程。

## 1. 背景与问题

当前创新探索主流程：

```text
Innovation Frame
  → 生成 Idea Cards
  → 卡片初筛（ELIGIBLE / BLOCKED + score）
  → 逐张展开为完整 Hypothesis
  → 新颖性检索 + 相关性评估 + 深读 + Review
  → 若 REVISE：按 Reviewer 意见修订，最多两次
  → 可行性评估
  → 数据源探测 / 冻结 / 数据审计
  → 选择方向进入 EXP
```

相关实现位置：

- `src/scientist_core/research/planner.py`
  - Idea Card / Hypothesis 生成与校验
  - `_idea_duplicate_level`
  - `_best_optimization_idea_id`
  - `_innovation_selection_rank_key`
  - `screen_innovation_cards`、`assess_innovation_evidence`、`review_innovation_novelty`
- `src/scientist_core/research/innovation.py`
  - `InnovationDiscoveryWorkflow`
  - `_review_ideas`：当前为单条 Idea 上的线性 `while` 修订循环
  - `screen_innovation_novelty`
- `src/scientist_core/research/exploration.py`
  - `build_candidates` / `score_action` / `select_action`
  - 当前用于 `REVISE_EXPERIMENT` 下的规则化探索动作，不是假设树搜索

当前不足：

1. 一个 Idea 只有一条主修订链，前一次修订没有候选分叉；
2. Reviewer 发现机制重叠或证据不足后，只能沿当前文本继续改写；
3. 多样性、证据支撑、研究缺口、可检验性、可行性和成本没有共同进入“下一步扩展哪个节点”的决策；
4. 失败后主要依赖换下一张 Idea Card，缺少对同一问题下不同机制分支的系统比较；
5. 当前排序多为单一路径排序，难以保留“证据充分但成本高”和“有潜力但仍需补证”的不同候选。

## 2. 目标与非目标

### 2.1 目标

- 在有限 LLM、时间和费用预算内，对假设空间进行有界 Best-First / Pareto 搜索；
- 扩展和剪枝时显式考虑三类约束：
  1. **证据约束**：已有事实与研究缺口主张有可核验来源，且不把引用存在等同于引用支持；
  2. **机制去重**：避免仅换术语、模型名或参数的重复分支；
  3. **可行性与预算**：只扩展有明确实验路径且不挤占 EXP 预留预算的候选；
- 复用现有 Idea Card、Hypothesis、Novelty Review、Feasibility、Claim Contract 和数据审计门禁；
- 确定性逻辑负责硬约束、状态转换、成本和排序；LLM 负责生成受限扩展内容及语义审查；
- 默认通过配置开关启用，关闭时保持现有线性流程不变；
- 搜索可持久化、恢复和审计，并输出轨迹供论文实验分析。

### 2.2 非目标

- 不引入 Embedding、向量数据库、MCTS、强化学习、贝叶斯优化或外部搜索服务；
- 不改变现有 `idea_card`、`hypothesis`、`innovation_discovery` 等 Schema 的既有字段语义；
- 不在搜索阶段对每个节点运行完整 EXP 训练或数据下载；
- 不声称搜索过程能够证明绝对原创；新颖性仍需依靠定向检索和现有审查边界；
- 不并行执行多个实验分支。搜索阶段可以维护多个假设候选，但最终仍由现有流程选择一个候选进入数据审计和 EXP。

## 3. 搜索状态与节点模型

建议使用独立搜索记录文件，避免修改已有核心 Schema：

```text
plan/hypothesis_search.json
```

### 3.1 搜索状态

```json
{
  "schema_version": 1,
  "search_id": "search-<run_id>",
  "created_at": "...",
  "updated_at": "...",
  "config": {
    "max_roots": 2,
    "max_nodes": 8,
    "max_expansions": 4,
    "max_depth": 2,
    "branching_factor": 2,
    "max_evaluate_per_expansion": 2,
    "max_llm_calls": 20,
    "max_search_cost_usd": 0.5,
    "reserve_wall_minutes_for_exp": 15,
    "reserve_cost_usd_for_exp": 0.5
  },
  "evaluation_queue": [],
  "frontier": [],
  "nodes": {},
  "fallback": {
    "attempted": false,
    "max_roots": 1,
    "max_revisions_per_root": 1,
    "llm_calls_used": 0,
    "search_cost_usd_used": 0.0,
    "wall_minutes_used": 0.0
  },
  "pruned": [],
  "selected_node_id": null,
  "stop_reason": null,
  "budget": {
    "llm_calls_used": 0,
    "search_cost_usd_used": 0.0,
    "wall_minutes_used": 0.0,
    "paused_reason": null
  },
  "stats": {
    "expansions": 0,
    "novelty_reviews": 0,
    "feasibility_reviews": 0,
    "pruned_duplicate": 0,
    "pruned_infeasible": 0,
    "pruned_budget": 0
  }
}
```

`fallback.*_used` 只记录有界线性回退子阶段自身的用量，是 `budget.*_used` 的子集而非额外预算；预算门禁计算和最终报告只能使用 `budget.*_used`，不得将两者相加。`stop_reason` 记录搜索终止原因（如 `PAUSED_BUDGET`、`MAX_EXPANSIONS`、`NO_READY_CANDIDATE`、`NO_COMPARABLE_NODE`）。

`evaluation_queue` 保存等待、正在进行或因预算暂停的证据 / 新颖性 / 可行性审查节点 ID；只有节点进入 `READY`、`DEFERRED`、`REJECTED` 或 `PRUNED` 等明确审查结果后才从队列移除。`frontier` 只保存**当前可继续扩展**的节点 ID，定义为 `status == READY && expanded == false`。所有 `status == READY` 的节点共同构成 `ready_candidates` 候选集合，该集合从 `nodes` 派生，不单独持久化。节点 ID 必须稳定，恢复时不得重新生成已有节点。

必须保持以下集合语义，不能混用：

```python
ready_candidates = [n for n in nodes.values() if n.status == "READY"]
frontier = [n for n in ready_candidates if not n.expanded]
```

因此，已扩展的 `READY` 父节点仍然是合法的最终候选，但不属于 `frontier`，也不能再次被 Best-First 选中。持久化的 `frontier` 只是可重建的索引；加载状态时应根据节点状态重新计算并校验，避免过期 ID。

### 3.2 节点 `HypothesisNode`

```json
{
  "node_id": "N001",
  "parent_id": null,
  "root_idea_id": "H1",
  "depth": 0,
  "operator": "ROOT",
  "hypothesis_id": "H1",
  "hypothesis": {},
  "status": "PENDING_REVIEW",
  "expanded": false,
  "terminal_reason": null,
  "review": {},
  "feasibility": {},
  "evidence": {
    "verified_refs": [],
    "claim_relations": [],
    "required_context_claims": [],
    "grounded_context_claims": [],
    "unresolved_context_claims": [],
    "conflicting_claims": [],
    "grounding_coverage": null,
    "gap_evidence_ids": [],
    "gap_status": "UNVERIFIED_GAP"
  },
  "novelty": {
    "overlap_level": "UNKNOWN",
    "nearest_work_ids": [],
    "novelty_status": null,
    "gap_summary": "",
    "uncertainty": null
  },
  "dedup": {
    "max_mechanism_overlap": 0.0,
    "nearest_node_id": null,
    "duplicate_level": null
  },
  "metrics": {
    "mechanism_distinctness": null,
    "testability_checks": {
      "prediction": null,
      "falsification": null,
      "primary_metric": null,
      "control_or_comparator": null
    },
    "testability_structure_score": null
  },
  "evaluation": {
    "next_step": "EVIDENCE_RELATIONS",
    "completed_steps": [],
    "resume_status": null
  },
  "cost": {
    "wall_minutes": null,
    "api_cost_usd": null
  },
  "search": {
    "pareto_rank": null,
    "prune_reason": null
  }
}
```

顶层 `expanded` 是是否已尝试扩展的唯一真实来源；`search` 不再保存重复的 `expanded` 字段，避免同步漂移。

约束：

- `node_id` 由搜索器生成；`hypothesis_id` 保持现有 Schema 的约束；
- `hypothesis` 使用现有 `idea_card` 或 `hypothesis` 结构，不新增其必需字段；搜索特有信息保存在节点记录中；
- 父节点的证据引用可以作为子节点的**来源线索**继承，但不能自动视为对子节点新增主张的支持；子节点必须重新检查证据与主张之间的关系；
- 未获选节点不进入 `research_plan.v1.json`、数据审计或 EXP；
- 搜索最终返回一个通过门禁的 `selected_node`，交给现有 `_run_expanded` 做来源探测和审计。被扩展过的父节点仍可作为合格候选保留，不强制最终结果必须是结构上的叶节点。

### 3.3 节点状态

`status` 使用有限状态集合：

| 状态 | 含义 |
|---|---|
| `PENDING_REVIEW` | 通过廉价预筛，等待证据 / 新颖性 / 可行性审查 |
| `REVIEW_IN_PROGRESS` | 正在执行审查；已完成步骤和下一步骤必须持久化 |
| `READY` | 已通过必要审查和可行性门禁，是合格候选；无论是否扩展都可参与最终候选选择 |
| `DEFERRED` | 证据或可行性信息不足，暂不扩展；补充信息后可重新进入审查 |
| `REJECTED` | 存在硬性问题，不能进入候选集合 |
| `PRUNED` | 因确定性重复或搜索策略被剪枝，保留审计记录 |
| `PAUSED_BUDGET` | 因搜索预算耗尽而暂停；保存暂停前状态和待执行步骤，恢复时继续 |

**集合定义必须统一：**

- `ready_candidates`：所有 `status == READY` 的节点，是最终候选集合；已扩展的 READY 节点仍在其中。
- `frontier` / `expandable`：严格等于 `READY && !expanded`，只用于下一步扩展选择。
- `evaluation_queue`：等待、正在进行或因预算暂停的必要审查节点，不属于 READY 候选集合；`PENDING_REVIEW`、`REVIEW_IN_PROGRESS` 和 `PAUSED_BUDGET` 节点 ID 均保留在该队列，直到进入明确审查结果。

`expanded` 独立表示是否已经尝试扩展。`READY` 节点扩展后仍保持 `READY`，但从 `frontier` 移除；不能将其重新放回扩展前沿。`frontier` 可以作为持久化索引，但每次恢复时必须按 `nodes` 重建。

## 4. 扩展算子

扩展算子必须是有限、可审计的结构化操作，不允许自由生成任意修正。

| 算子 | 含义 | 必须发生的实质变化 | 常见触发信号 |
|---|---|---|---|
| `ROOT` | 从初筛合格卡片展开初始假设 | 由卡片生成完整 Hypothesis | 卡片 `ELIGIBLE` 且分数靠前 |
| `REFINE_MECHANISM` | 围绕核心机制做实质细化 | `mechanism` / `claim` 至少一项发生有意义改变 | Reviewer 指出机制重叠或解释不足 |
| `NARROW_SCOPE` | 缩小适用条件、数据条件或标注场景 | 适用条件或目标现象收窄，并保留可证伪性 | 数据条件过宽、证据不足或竞争解释过多 |
| `ADD_CONTROL` | 增加竞争解释或对照边界 | 增加可观测对照、控制变量或判别实验 | Reviewer 指出混杂或差异不可区分 |
| `CHANGE_PREDICTION` | 修改可观察预测或证伪条件 | `predictions` 或 `falsification_criteria` 发生实质变化 | 现有预测无法区分机制或指标不可测 |
| `STOP` | 不再扩展 | 不生成子节点，保留当前合格候选 | 通过门槛、达到深度上限或连续无有效改进 |

禁止：

- 只增加术语、正则项、模型名称、超参数或数据名称而没有实质机制、条件或预测变化；
- 修改数据泄漏边界或删除既有 Claim 来规避证据问题；
- 在同一父节点上生成超过 `branching_factor` 个子节点；
- 无证据引用却声称已有工作支持新的机制差异；
- 将父节点的支持证据无条件继承为对子节点新增主张的支持。

## 5. 三类确定性约束

### 5.1 证据约束：区分已有事实与待验证假设

不能要求假设的每个组成字段都被已有文献支持。新假设本来就可能是尚未验证的主张；预测和证伪条件也属于待检验设计，而不是必须有文献证明的事实。

因此，先按认识角色区分主张：

| 主张类型 | 示例 | 是否要求已有证据支持 |
|---|---|---|
| `CONTEXT` | 现有方法的已知性质、研究背景和既有结果 | 是 |
| `GAP` | 某个问题尚未解决、现有方法存在明确限制 | 是，需要相关文献或实验记录支撑；“没搜到”本身不算证据 |
| `HYPOTHESIS` | 本研究提出的新机制或因果解释 | 不要求已有证据证明成立，但必须明确标记为待验证 |
| `PREDICTION` | 假设成立时预期观察到的现象 | 不要求已有文献支持，但必须可测量且能区分竞争解释 |
| `FALSIFICATION` | 哪些结果会反驳假设 | 不要求文献支持，但必须与假设和预测对应 |

该分类保存在搜索记录中，不修改现有 Hypothesis Schema 的必需字段。可以通过现有 Claim、Evidence 和 Review 记录映射；映射不明确时标记 `UNASSESSED`，不能擅自把它计为支持。

#### 证据关系

每条证据与具体主张之间至少记录以下关系之一：

- `SUPPORTS`：证据支持该主张；
- `REFUTES`：证据反驳该主张；
- `CONTEXT`：提供背景信息，但不直接支持或反驳；
- `UNASSESSED`：尚未尝试进行语义关系判断；
- `UNKNOWN`：已经尝试判断，但无法确定支持、反驳或背景关系；
- `CONFLICT`：存在相互冲突的证据，需保留冲突状态。

引用存在、ID 合法或 quote 验证通过，只能证明来源可定位、引文可核验，**不能自动证明该引文蕴含或支持主张**。支持关系应复用现有证据评估 / Review 结果；尚未做语义判断时记为 `UNASSESSED`，尝试判断后仍无法确定时才记为 `UNKNOWN`。

#### 指标定义

只对 `CONTEXT` 和 `GAP` 这类需要已有依据的事实主张计算支撑覆盖率：

```text
grounding_coverage =
    已有可核验来源且关系为 SUPPORTS / 合适 CONTEXT 的事实主张数
    / 需要证据支撑的事实主张总数
```

- `HYPOTHESIS`、`PREDICTION` 和 `FALSIFICATION` 不进入该覆盖率分母；
- 对 `CONTEXT` 类型主张，关系为 `SUPPORTS` 或经 Review 确认为适当背景来源的 `CONTEXT` 才能计入已支撑；对 `GAP` 类型主张，必须有相关工作 / 实验记录支持该缺口，不能仅凭背景引用计入；
- `UNASSESSED`、`UNKNOWN`、`REFUTES` 或 `CONFLICT` 均不能算作已支撑；
- 分母为 0 时记为 `null`，不得伪造为 0 或 1；但一个创新假设仍必须说明其研究背景和拟解决的 Gap；
- `grounding_coverage` 是诊断和 Pareto 指标，不代表科学主张的真实性，也不替代语义审查。

#### 研究缺口状态

单独记录 `gap_status`：

| 状态 | 含义 | 搜索处理 |
|---|---|---|
| `SUPPORTED_GAP` | 有可核验相关工作或实验依据支持该缺口 | 可继续 Novelty Review |
| `POTENTIAL_GAP` | Review 认为有潜在缺口，但来源或检索覆盖仍不完整 | 可保留为待审候选，不直接宣称新颖 |
| `UNVERIFIED_GAP` | 检索覆盖不足或证据关系尚未判定 | `DEFERRED`，补证后再评估 |
| `NO_GAP_FOUND` | 在当前检索范围内没有发现有依据的研究缺口 | 不进入最终候选；保留审计记录 |

不能使用“证据缺口数量越多，新颖性越高”的公式。没有检索到证据可能代表检索不足，而不是研究空白。`gap_count` 只作诊断统计，不作为正向新颖性奖励。

#### 硬性规则

- Schema 或关键必填字段缺失 → `REJECTED`，不进入 LLM Review；
- 引用 ID 不存在、quote 校验失败或来源不在白名单 → 拒绝该引用或节点，按现有错误策略处理；
- 关键背景事实主张无来源 → `DEFERRED` 或要求补充证据，不得当作已支持；
- `gap_status == UNVERIFIED_GAP` → 保留记录但不进入可扩展 `frontier`；
- `gap_status == NO_GAP_FOUND` 或 Novelty Review 明确拒绝 → `REJECTED`；
- 新假设没有直接文献支持不构成拒绝理由，但如果已有证据明确反驳它，必须将冲突交给 Review，并在解决前禁止标记为 `READY`；
- 冲突证据不能通过平均分数消除，必须保留 `CONFLICT` 并要求进一步判定。

### 5.2 机制去重约束

复用现有 `_idea_duplicate_level` 与文本归一化逻辑，但区分“假设重复”和“机制相似”：

- **假设级确定重复（`DEFINITE`）**：核心机制、主要主张、适用条件和可观察预测实质相同；或子节点相对父节点没有任何与算子目标对应的实质变化；
- **机制相似（`SUSPECTED`）**：核心机制高度相似，但控制条件、适用范围或预测存在可能有意义的差异；交由 Reviewer 判断，不直接剪枝；
- **机制有差异（`DISTINCT`）**：核心机制存在可解释的实质差异。

约束：

- 与已有节点 `DEFINITE` 重复 → 直接剪枝；
- `SUSPECTED` → 降低扩展优先级并要求 Reviewer 判断；
- 比较对象仅限核心机制、主张、适用条件和预测，不因相同数据集、模型名或超参数误判重复；
- `ADD_CONTROL` 或 `CHANGE_PREDICTION` 可以在核心机制相同的情况下形成有意义子节点，不能仅因机制相似而自动判重复；
- 子节点必须相对父节点在对应算子要求的字段上发生实质变化，否则作为 no-op 拒绝；
- 记录 `max_mechanism_overlap` 和最近邻节点，作为机制多样性指标。

为 Pareto 计算定义：

```text
mechanism_distinctness = 1 - max_mechanism_overlap
```

其中 `max_mechanism_overlap` 复用现有归一化、SequenceMatcher 和 token Jaccard 检查的结果，并限定在机制相关字段上。该数值只用于比较，不应被解释成语义新颖性的真值。

### 5.3 可行性与预算约束

#### 两级评估

为避免每个节点都消耗大量 LLM 调用：

1. **廉价确定性预筛**（不调用 LLM）：
   - Schema 与必填字段校验；
   - Claim / Evidence ID 和引用白名单检查；
   - 预测、证伪条件、主要指标和必要对照是否存在；
   - 机制重复与 no-op 检查；
   - 节点数、深度、扩展次数和预算检查。
2. **昂贵评估**（仅对通过预筛的有限候选）：
   - 新颖性检索 / 相关性评估 / 深读；
   - 证据与主张关系的语义审查；
   - `review_innovation_novelty`；
   - `assess_innovation_feasibility`。

#### 可行性值

复用 `assess_innovation_feasibility`：

- `decision ∈ {FEASIBLE, DEFER, INFEASIBLE}`；
- 复用 `score`、`expected_cost.wall_minutes`、`expected_cost.api_cost_usd`；
- `INFEASIBLE` → `REJECTED`；
- `DEFER` → `DEFERRED`，不进入可扩展前沿；
- 只有证据 / 新颖性门禁通过且可行性为 `FEASIBLE` 的节点才能变为 `READY`。

#### 预算分区

搜索预算和 EXP 预留预算必须来自同一总预算账本，但不能互相挪用：

```text
available_for_search =
    total_remaining_budget - reserve_for_exp

search_cost_used <= max_search_cost
EXP 不得使用已消耗的 search budget；
search 不得侵占 reserve_for_exp。
```

每次 LLM 调用后更新真实调用数、费用和耗时；扩展前先做预估检查，调用后再做实际记账。至少检查：

```text
remaining_nodes > 0
remaining_expansions > 0
depth < max_depth
remaining_search_wall_minutes >= estimated_cost
remaining_search_api_usd >= estimated_cost
remaining_llm_calls >= required_calls
```

任一不满足：

- 不启动新的扩展或昂贵评估；
- `evaluation_queue` 中尚未完成的节点不得因外层 `while` 退出而丢失：未开始的可保持 `PENDING_REVIEW`，也可标记 `PAUSED_BUDGET` 并记录 `resume_status = PENDING_REVIEW`；正在进行的节点标记 `PAUSED_BUDGET`，记录 `resume_status = REVIEW_IN_PROGRESS`、`completed_steps` 和 `next_step`；
- 保存检查点后退出搜索循环。恢复时原队列 ID 不变，按记录的 `next_step` 继续，不重复入队；
- 保留已有 `READY` 节点作为当前可选候选；
- 不得因为搜索预算用尽而启动线性回退流程。

## 6. Pareto Frontier 与 Best-First 策略

### 6.1 比较目标

只有完成必要评估、字段可比较的 `READY` 节点参与 Pareto 比较。目标方向为：

```text
maximize grounding_coverage
maximize mechanism_distinctness
maximize testability_structure_score
maximize feasibility_score
minimize estimated_cost.wall_minutes
minimize estimated_cost.api_cost_usd
```

其中：

- `grounding_coverage` 只计算需要已有证据的事实主张；
- `gap_status` 是准入 / 审查状态，不用“证据缺口数量”构造新颖性分数；`SUPPORTED_GAP` 与 `POTENTIAL_GAP` 的差异用于稳定平局处理；
- `testability_structure_score` 只衡量预测、证伪条件、可观测指标和必要对照等结构项是否齐全，不代表实验设计质量已被证明；
- `feasibility_score` 复用现有 Feasibility 结果；
- wall time 与 API 费用是两个独立成本目标，不合并成未经校准的单一成本值。

#### `testability_structure_score` 的确定性计算

该分数采用固定分母的 4 项二元 checklist，不调用 LLM 打分，也不因某项被标记为“不适用”而改变分母。每项满足结构要求记 `1`，否则记 `0`：

| 检查项 | 记 1 的条件 | 记 0 的情况 |
|---|---|---|
| `prediction` | 至少存在非空预测，且包含可观察指标 / 预期方向或条件（确定性结构检查，不判断是否与机制真正对应） | 缺失、只有泛泛目标，或无法观察 |
| `falsification` | 明确说明什么可观察结果会反驳该假设，且与预测相对应 | 缺失，或只写“结果不显著”等未定义判据 |
| `primary_metric` | 指定至少一个主要观测指标，并有可执行的操作化定义（如计算方式、测量对象或评价协议） | 只有“性能更好”等模糊表述，无法判断如何测量 |
| `control_or_comparator` | 指定基线、对照组、消融、竞争解释或可比较的替代方法，能帮助区分假设与其他解释 | 没有比较条件，无法判断结果是否由所提机制导致 |

计算公式：

```text
testability_structure_score =
    (prediction + falsification + primary_metric + control_or_comparator) / 4
```

分数取值为 `0.00`、`0.25`、`0.50`、`0.75` 或 `1.00`。四项均须检查；缺失字段记 `0`，不得记 `null`。每一项的检查结果及对应字段路径应写入 `testability_checks`，保证可审计。实现时通过现有 Hypothesis / Idea Card 字段映射到上述四项；若某种研究形式使用不同字段，应在适配层映射，不改变现有核心 Schema。

这是**结构完整性分数**，只做确定性结构检查，不评价预测是否真正对应机制、指标是否科学或对照是否充分；这些语义质量仍由 Novelty Review / Reviewer 判断。它只用于 READY 节点间的可重复比较。

`grounding_coverage`、`testability_structure_score`、`feasibility_score`、`mechanism_distinctness` 和成本在 `READY` 节点上必须有可比较的值；缺失值不得擅自填 0、1 或平均值。未完成评估的节点留在 `evaluation_queue`，不参与 Pareto 排序。`grounding_coverage` 在分母为 0 时允许为 `null`：该值不参与 `grounding_coverage` 维度的 Pareto 比较，不能据此支配或被支配；在 `priority_key` 中 `null` 稳定排在所有非 `null` 值之后。

### 6.2 Pareto 支配

节点 A 支配节点 B，当且仅当：

- A 在所有可比较目标上不差于 B；
- A 至少在一个目标上严格优于 B。

处理规则：

- Pareto 非支配节点优先保留在扩展候选中；
- 被支配节点记录 `PARETO_DOMINATED` 和支配它的节点 ID，停止优先扩展，但保留完整记录供审计；
- Pareto 结果变化时可重新计算，不物理删除被支配节点；
- 未评估节点不能因为使用乐观估计而直接支配已评估节点，也不能被已评估节点基于缺失值支配。

### 6.3 Best-First 选择

Best-First 只从 `READY` 且 `expanded == false` 的节点中选择下一个扩展节点：

1. 对可比较节点执行 Pareto 筛选；
2. 在非支配节点中使用稳定的字典序规则打破平局：

```text
priority_key = (
    gap_evidence_tier,              # SUPPORTED_GAP > POTENTIAL_GAP
    grounding_coverage,             # 高优先
    mechanism_distinctness,         # 高优先
    testability_structure_score,    # 高优先
    feasibility_score,              # 高优先
    -estimated_cost.wall_minutes,   # 低成本优先
    -estimated_cost.api_cost_usd,   # 低成本优先
    node_id                         # 稳定平局处理
)
```

该 key 只用于非支配节点之间的确定性平局处理，不替代 Pareto 比较，也不声称是全局最优策略。由于 `READY` 节点已通过 `FEASIBLE` 门禁，不再把未评估或 `DEFER` 节点塞进 `feasibility_tier` 排序。

状态集合始终按以下规则派生，不允许为方便实现而改变含义：

```python
ready_candidates = [n for n in nodes.values() if n.status == "READY"]
frontier = [n for n in ready_candidates if not n.expanded]
```

最终候选选择从 `ready_candidates` 中进行；Best-First 扩展选择只从 `frontier` 中进行。`frontier` 是扩展队列，不是全部可选假设集合。

另设独立的**待评估队列调度**：先用确定性预筛结果排除明显低质量或超预算节点，再优先评估字段较完整、来源可核验、测试结构完整且预计审查成本较低的候选。待评估调度不使用尚不存在的新颖性或可行性分数。

## 7. 搜索算法

### 7.1 伪代码

```python
def search_hypotheses(cards, budget, config):
    state = load_or_create_search_state(config)

    # 1. 初始化有限数量的根节点（恢复时不得重复创建已存在的 root_idea_id）
    roots = eligible_cards(cards)[:config.max_roots]
    for card in roots:
        if state.node_count >= config.max_nodes:
            break
        node = expand_card_to_root(card)
        state.add(node)
        if cheap_precheck(node, state):
            node.status = "PENDING_REVIEW"
            if node.node_id not in state.evaluation_queue:
                state.evaluation_queue.append(node.node_id)
        else:
            node.status = "REJECTED"

    # 2. 恢复时在原队列中恢复暂停节点，不创建重复队列项
    restore_paused_reviews_in_place(state)

    # 3. 交替执行有限审查和节点扩展
    while True:
        if not budget_available(state, budget):
            pause_all_unfinished_reviews(state)
            state.stop_reason = "PAUSED_BUDGET"
            save_search_state(state)
            break

        # 3a. 先审查有限数量的待处理节点；队列项在终态前不移除
        pending = prioritize_pending_reviews(state.evaluation_queue, state)
        for node_id in pending[:config.max_evaluate_per_expansion]:
            node = state.nodes[node_id]
            if not budget_available(state, budget):
                pause_all_unfinished_reviews(state)
                save_search_state(state)
                break

            # 队列项在完成终态转换前不物理删除；逐阶段保存结果和 next_step。
            node.status = "REVIEW_IN_PROGRESS"
            save_search_state(state)

            if "EVIDENCE_RELATIONS" not in node.evaluation.completed_steps:
                if not budget_available_for_step(state, "EVIDENCE_RELATIONS", budget):
                    pause_review_node(node, resume_status="REVIEW_IN_PROGRESS")
                    save_search_state(state)
                    break
                assess_evidence_relations(node)
                node.evaluation.completed_steps.append("EVIDENCE_RELATIONS")
                node.evaluation.next_step = "NOVELTY_REVIEW"
                save_search_state(state)

            if has_unresolved_critical_evidence(node):
                node.status = "DEFERRED"
                remove_from_evaluation_queue(state, node_id)
                save_search_state(state)
                continue

            if "NOVELTY_REVIEW" not in node.evaluation.completed_steps:
                if not budget_available_for_step(state, "NOVELTY_REVIEW", budget):
                    pause_review_node(node, resume_status="REVIEW_IN_PROGRESS")
                    save_search_state(state)
                    break
                review_novelty(node)
                node.evaluation.completed_steps.append("NOVELTY_REVIEW")
                node.evaluation.next_step = "FEASIBILITY"
                save_search_state(state)

            if novelty_rejected(node):
                node.status = "REJECTED"
                remove_from_evaluation_queue(state, node_id)
                save_search_state(state)
                continue
            if novelty_needs_more_evidence(node):
                node.status = "DEFERRED"
                remove_from_evaluation_queue(state, node_id)
                save_search_state(state)
                continue

            if "FEASIBILITY" not in node.evaluation.completed_steps:
                if not budget_available_for_step(state, "FEASIBILITY", budget):
                    pause_review_node(node, resume_status="REVIEW_IN_PROGRESS")
                    save_search_state(state)
                    break
                assess_feasibility(node)
                node.evaluation.completed_steps.append("FEASIBILITY")
                node.evaluation.next_step = "COMPLETE"
                save_search_state(state)

            if node.feasibility.decision == "INFEASIBLE":
                node.status = "REJECTED"
            elif node.feasibility.decision == "DEFER":
                node.status = "DEFERRED"
            elif all_ready_gates_pass(node):
                node.status = "READY"
            remove_from_evaluation_queue(state, node_id)
            save_search_state(state)

        if any(n.status == "PAUSED_BUDGET" for n in state.nodes.values()):
            state.stop_reason = "PAUSED_BUDGET"
            pause_all_unfinished_reviews(state)
            save_search_state(state)
            break

        # 3b. 只从已评估且尚未扩展的节点中选择
        expandable = [
            n for n in state.nodes.values()
            if n.status == "READY" and not n.expanded
        ]
        if not expandable:
            if not state.evaluation_queue:
                break
            continue

        comparable = pareto_filter(expandable, state)
        node = best_first(comparable)
        if node is None:
            break

        # 3c. 深度上限或没有合适算子时，保留当前 READY 节点
        if node.depth >= config.max_depth:
            node.expanded = True
            node.terminal_reason = "MAX_DEPTH"
            save_search_state(state)
            continue

        operators = select_operators(node, state)
        operators = [op for op in operators if op != "STOP"]
        if not operators:
            node.expanded = True
            node.terminal_reason = "NO_VALID_OPERATOR"
            save_search_state(state)
            continue

        # 3d. 只生成有限子节点；所有子节点先进入预筛和待审查队列
        generated_any = False
        for operator in operators[:config.branching_factor]:
            if state.node_count >= config.max_nodes:
                break
            if not budget_available_for_expansion(state, node, operator, budget):
                break

            child = llm_expand(node, operator)
            record_actual_usage(state, child)
            child.parent_id = node.node_id
            child.depth = node.depth + 1
            child.operator = operator
            state.add(child)

            if cheap_precheck(child, state) and not duplicate_definite(child, state):
                child.status = "PENDING_REVIEW"
                if child.node_id not in state.evaluation_queue:
                    state.evaluation_queue.append(child.node_id)
                generated_any = True
            else:
                child.status = "PRUNED"
                child.search.prune_reason = "PRECHECK_OR_DUPLICATE"

        node.expanded = True
        state.stats.expansions += 1
        if not generated_any:
            node.terminal_reason = "NO_VALID_CHILD"

        save_search_state(state)

    # 4. 循环因预算不足退出时，再做一次兜底检查，不能留下无状态队列项
    if not budget_available(state, budget):
        pause_all_unfinished_reviews(state)
        state.stop_reason = "PAUSED_BUDGET"
        save_search_state(state)

    # 5. 最终候选必须全部通过必要门禁；父节点仍可作为有效候选
    ready_candidates = [
        n for n in state.nodes.values()
        if n.status == "READY"
    ]
    selected = deterministic_select(ready_candidates, state)
    state.selected_node_id = selected.node_id if selected else None
    save_search_state(state)
    return selected
```

实现时必须确保：

- **集合语义固定**：`ready_candidates = status == READY`；`frontier = status == READY && !expanded`。已扩展的 READY 节点仍是最终候选，但不在 frontier；不得因其仍为 READY 而重新放回扩展前沿；
- `evaluation_queue` 是持久队列。节点只有在转为 `READY`、`DEFERRED`、`REJECTED` 或 `PRUNED` 等明确结果后才从队列移除；取出审查时不能先删除再调用 LLM；
- 预算耗尽时，所有尚未完成的队列节点都必须保留：尚未开始的节点可保持 `PENDING_REVIEW`，也可标记 `PAUSED_BUDGET` 并记录 `resume_status`；正在审查的节点标记 `PAUSED_BUDGET`，同时保存 `completed_steps` 和 `next_step`；
- 恢复时只将 `PAUSED_BUDGET` 节点恢复到其记录的待续状态，原队列 ID 保持唯一，不重复 append；已完成的审查步骤复用持久化结果，不再次调用 LLM 或重复计费；
- 预算检查应发生在每个昂贵步骤之前。若调用已经开始，必须先记录该调用结果或明确记录结果未知，不能在恢复时盲目重复调用；
- 节点达到深度上限或扩展完成后，设置 `expanded = true` / `terminal_reason`，不再进入 frontier；
- 只有 `READY` 节点能进入最终候选集合，不能让未评估、`DEFERRED`、`REJECTED` 或 `PAUSED_BUDGET` 节点进入 EXP。

### 7.2 成本控制

便宜操作：

- Schema 与必填字段检查；
- Evidence ID / quote / 白名单检查；
- 机制相似度、no-op 和重复检查；
- 深度、节点数、扩展次数和预算检查；
- 已缓存审查结果复用。

昂贵操作：

- `plan_innovation_search_queries`；
- 新颖性检索与相关性评估；
- `assess_innovation_evidence`；
- 深读 / 全文；
- `review_innovation_novelty`；
- `assess_innovation_feasibility`。

每次扩展只生成少量子节点，并只对有限子节点执行昂贵评估。不得为每个节点运行数据下载或 EXP。

### 7.3 与现有流程的接入点

建议新增可选配置：

```yaml
constraints:
  hypothesis_search_enabled: false
  hypothesis_search:
    max_roots: 2
    max_nodes: 8
    max_expansions: 4
    max_depth: 2
    branching_factor: 2
    max_evaluate_per_expansion: 2
    max_llm_calls: 20
    max_search_cost_usd: 0.5
    reserve_wall_minutes_for_exp: 15
    reserve_cost_usd_for_exp: 0.5
    fallback_max_roots: 1
    fallback_max_revisions_per_root: 1
```

接入位置：

1. `InnovationDiscoveryWorkflow.run_cards`：
   - 保留原有 Idea Card 初筛；
   - 若启用搜索，将“逐张展开并线性修订”交给搜索器；
   - 搜索器返回 `selected_node` 后，交给现有 `_run_expanded` 做来源探测、数据审计和后续流程。
2. `ResearchPlanner`：
   - 生成卡片、展开假设、Review 和修订继续复用现有方法；
   - 搜索器只负责生成受限扩展请求、维护节点关系、执行确定性预筛和 Pareto / Best-First 调度。
3. `plan/hypothesis_search.json` 独立持久化：
   - 搜索过程可恢复；
   - 每个节点的 `review`、`feasibility` 和 `evidence` 引用现有记录；
   - 不修改 `innovation_discovery.json` / `hypothesis.schema.json` 的必需字段。
4. 默认行为：
   - `hypothesis_search_enabled` 缺省为 `false`；
   - 关闭时完全沿用当前线性流程；
   - 搜索无合格候选且停止原因是 `NO_READY_CANDIDATE` 时，才允许触发一次**有界线性回退**；若停止原因是 `PAUSED_BUDGET`，不得再启动回退；
   - 回退必须复用同一个总预算账本，扣除搜索已实际消耗的 LLM 调用、费用和时间，只能使用剩余 search budget，且始终保护 EXP 预留预算；不得重置预算或另开一笔未计量预算；
   - 回退最多处理 `fallback_max_roots` 个未处理根候选，每个根最多 `fallback_max_revisions_per_root` 次 Revision；默认均为 `1`，并且只允许尝试一次（`fallback.attempted` 防止重复触发）；
   - 不得直接调用不带限制的 `InnovationDiscoveryWorkflow.run_cards` / 原始完整线性流程，因为它可能展开多个候选并执行多轮 Revision。应提供接受候选数、Revision 上限和共享预算对象的 bounded fallback 入口；若现有实现无法强制这些限制，则不执行回退，返回 `NO_READY_CANDIDATE`；
   - 若预算不足则返回明确的 `NO_READY_CANDIDATE` / `PAUSED_BUDGET`，不得侵占 EXP 预留预算。

## 8. 搜索摘要与可审计输出

搜索结束后生成摘要，至少包括：

```json
{
  "selected_node_id": "N003",
  "total_nodes": 7,
  "expanded_nodes": 3,
  "ready_nodes": 2,
  "frontier_size": 1,
  "pending_review_nodes": 0,
  "paused_budget_nodes": 0,
  "deferred_nodes": 1,
  "pruned": [
    {"node_id": "N002", "reason": "duplicate_definite"},
    {"node_id": "N004", "reason": "feasibility_infeasible"}
  ],
  "metrics": {
    "grounding_coverage": 0.86,
    "gap_status": "SUPPORTED_GAP",
    "max_mechanism_overlap": 0.21,
    "mechanism_distinctness": 0.79,
    "feasible_nodes": 2,
    "llm_calls_used": 11,
    "search_cost_usd_used": 0.31
  },
  "stop_reason": "MAX_EXPANSIONS"
}
```

`grounding_coverage` 只针对需要已有证据的事实主张；不得把它描述为假设正确率。可以在 `innovation.md` 中输出搜索森林、节点状态和 Pareto 前沿表格，便于审计和论文分析。

## 9. 评估方案

### 9.1 对照组

所有方法保持相同模型、温度、任务输入、检索源、深读上限、Schema 校验和总预算：

1. **Baseline**：当前线性 Idea Card → Revision 流程；
2. **Ablation-1**：去掉证据约束，但保留其他搜索机制；
3. **Ablation-2**：去掉机制去重约束；
4. **Ablation-3**：保留约束，但用随机选择 frontier 节点替代 Pareto / Best-First；
5. **Ours**：证据约束 + 机制去重 + 可行性门禁 + Pareto Best-First。

### 9.2 指标

- 通过独立审查的唯一机制候选数量 / 机制重复率；
- 背景事实主张的 `grounding_coverage`；
- `SUPPORTED_GAP` / `POTENTIAL_GAP` / `UNVERIFIED_GAP` 分布；
- 可行候选通过率；
- 假设的可检验性和 Reviewer 盲评（新颖性、机制清晰度、预测区分性）；
- 进入 Pilot / Confirmation 的成功率；
- 搜索节点数、LLM 调用数、token / 费用和墙钟时间；
- **有效假设产出率**：在相同预算下，经独立盲评认定为有依据、可检验且具备可行路径的假设数量。

可以补充：

```text
Valid Hypothesis Yield =
    独立盲评通过的假设数量 / LLM 调用次数
```

该指标不能只由搜索器自己的门禁判定，否则会产生自我评价偏差；分子必须来自独立评审或预先定义的外部标准，并同时报告费用和墙钟时间。

### 9.3 实验规模

先在 1–2 个任务上验证流程和预算记录，再扩展到约 10 个具有一定难度的任务。初期不要求全量 Benchmark。比较必须使用相同的调用 / 时间 / 费用预算，不能让搜索方法因消耗更多资源而获得不公平优势。

## 10. 风险与边界

1. **引用可核验不等于语义支持**：必须区分引用校验和 Claim–Evidence 关系审查；尚未做语义判断时标记为 `UNASSESSED`，已尝试判断但仍无法确定时才标记为 `UNKNOWN`。
2. **证据不足不等于新颖性高**：缺少检索结果不能直接作为研究空白；必须记录检索覆盖和 Gap Review 状态。
3. **新假设不要求被已有文献证明**：证据约束主要约束背景事实和研究缺口主张；新机制通过预测、证伪条件和后续实验验证。
4. **父子证据不能自动继承**：父节点证据只作为检索线索；对子节点新增主张必须重新判定支持关系。
5. **评分存在局限**：结构化分数和文本相似度只是启发式，不等同于真实新颖性或科学价值；保留 Reviewer 语义判断和独立盲评。
6. **搜索成本增长**：必须设置 `max_nodes`、`max_expansions`、`max_depth`、LLM 调用和费用上限，并保护 EXP 预留预算。
7. **语义重复仍可能漏检**：token / 文本相似度只能拦截明显重复；`SUSPECTED` 必须交由 Reviewer 判断。
8. **搜索候选不能跳过 EXP 门禁**：最终候选仍需经过来源探测、数据审计和协议审查；搜索阶段不下载数据、不训练模型。
9. **可复现性**：节点 ID、算子、父子关系、状态变化、优先级、剪枝原因、预算使用和平局规则必须落盘；不得依赖 Python set 遍历顺序。

## 11. 后续实施顺序

1. 定义搜索记录结构、配置和节点状态转换；不修改现有核心 Schema；
2. 实现廉价预筛、证据引用检查和角色化 Claim–Evidence 记录；
3. 实现机制级重复 / no-op 检查；
4. 接入现有 Novelty Review、Feasibility 和预算扣减；
5. 实现 Pareto Frontier、Best-First 扩展队列和确定性最终选择；
6. 接入 `InnovationDiscoveryWorkflow`，通过配置开关控制；
7. 实现检查点恢复、失败处理和预算内回退；
8. 先用 Mock / 定向单元测试验证状态流转，再在 1–2 个真实任务上做小规模对比。

## 12. 最小测试要求

本设计初期不要求全量测试。只需针对搜索器新增逻辑做少量快速测试：

- `grounding_coverage` 不把新假设、预测和证伪条件计入分母；
- 引用 ID 合法但关系为 `UNKNOWN` 时，不会被当成 `SUPPORTS`；
- 父节点证据不会自动支持子节点新增主张；
- `UNVERIFIED_GAP` 不会被当作高新颖性奖励；
- `DEFINITE` 重复会被剪枝，`SUSPECTED` 保留 Review；
- Pareto 只比较评估完成且目标值可比较的 `READY` 节点；
- `ready_candidates` 包含全部 READY 节点；`frontier` 严格只包含 `READY && !expanded`，已扩展 READY 父节点仍可被最终选择但不再扩展；
- `testability_structure_score` 按四项固定 checklist 正确计算，缺失项为 0，分母始终为 4；
- `UNASSESSED` 与 `UNKNOWN` 的状态转换及 coverage 处理不同；
- 预算耗尽时 evaluation queue 中未完成节点均保留为 `PENDING_REVIEW` 或 `PAUSED_BUDGET`，恢复后从已记录的 next step 继续且不重复入队 / 调用 / 计费；
- `PAUSED_BUDGET` 不触发线性回退；`NO_READY_CANDIDATE` 的回退最多一个根候选、每个根最多一次 Revision，并且消耗同一剩余搜索预算；
- 节点达到最大深度、已经扩展或预算暂停后，不会被重复扩展；
- 最终选择只来自 `READY` 节点；
- 保存并恢复后，frontier、evaluation queue 和预算计数保持一致。

使用 Mock，不调用真实 LLM API、不下载数据集、不启动 EXP、不训练模型。若现有测试设施无法快速完成最小 Mock 流程，不要为了测试引入复杂框架；报告未覆盖项即可。
