# 12 · 证据约束的 Best-First 假设树搜索

> 状态：设计文档，暂不实现。
>
> 本文描述一个小型算法创新点：把当前线性的
> `Idea Card → Review → Revision → Feasibility`
> 流程，升级为有预算的、证据约束的假设树搜索。
> 目标是复用现有 Schema、证据、审查和可行性组件，不引入 Embedding、新模型或新依赖。

## 1. 背景与问题

当前创新探索主流程的关键路径：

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
3. 多样性、证据覆盖、可行性和成本没有进入“下一个扩展哪个节点”的搜索决策；
4. 失败后主要依赖换下一张 Idea Card，缺少对同一问题不同机制分支的系统比较；
5. 现有排序多为单一路径排序，不能同时表达“新颖性高但证据弱”和“证据强但成本高”的权衡。

## 2. 目标与非目标

### 2.1 目标

- 在有限 LLM/时间/费用预算内，对假设空间进行**有界 best-first / Pareto 搜索**；
- 扩展和剪枝时显式使用三类约束：
  1. **证据覆盖**
  2. **机制去重**
  3. **可行性与预算**
- 复用现有的 Idea Card、Hypothesis、Novelty Review、Feasibility、Claim Contract 和数据审计门禁；
- 确定性部分是主要控制层，LLM 只负责提出扩展内容和做语义审查；
- 默认通过配置开关启用，关闭时保持现有线性流程不变；
- 可持久化、可恢复、可审计，输出搜索轨迹供论文分析。

### 2.2 非目标

- 不引入 Embedding、向量数据库、MCTS、强化学习、贝叶斯优化或外部搜索服务；
- 不改变现有 `idea_card`、`hypothesis`、`innovation_discovery` 等 Schema 的既有字段语义；
- 不在搜索阶段对每个节点运行完整 EXP 训练或数据下载；
- 不声称搜索过程能证明绝对原创；新颖性仍需依靠定向检索和现有审查边界。

## 3. 核心数据模型

建议使用独立搜索记录文件，避免修改已有核心 Schema：

```text
plan/hypothesis_search.json
```

搜索状态：

```json
{
  "schema_version": 1,
  "search_id": "search-<run_id>",
  "created_at": "...",
  "config": {
    "max_roots": 2,
    "max_nodes": 8,
    "max_expansions": 4,
    "max_depth": 2,
    "branching_factor": 2,
    "max_llm_calls": 20,
    "max_llm_cost_usd": 0.5,
    "reserve_wall_minutes_for_exp": 15,
    "reserve_cost_usd_for_exp": 0.5
  },
  "frontier": ["N001", "N002"],
  "nodes": {},
  "pruned": [],
  "selected_node_id": null,
  "stats": {
    "expansions": 0,
    "novelty_reviews": 0,
    "pruned_duplicate": 0,
    "pruned_infeasible": 0,
    "pruned_budget": 0
  }
}
```

### 3.1 节点 `HypothesisNode`

```json
{
  "node_id": "N001",
  "parent_id": null,
  "root_idea_id": "H1",
  "depth": 0,
  "operator": "ROOT",
  "hypothesis_id": "H1",
  "hypothesis": {},
  "status": "ACTIVE",
  "review": {},
  "feasibility": {},
  "evidence": {
    "verified_refs": [],
    "covered_fields": [],
    "missing_fields": [],
    "evidence_coverage": 0.0,
    "gap_count": 0
  },
  "novelty": {
    "overlap_level": "UNKNOWN",
    "nearest_work_ids": [],
    "novelty_status": null,
    "gap_summary": "",
    "uncertainty": null
  },
  "dedup": {
    "max_token_jaccard": 0.0,
    "nearest_node_id": null,
    "duplicate_level": null
  },
  "cost": {
    "wall_minutes": 0.0,
    "api_cost_usd": 0.0
  },
  "search": {
    "pareto_rank": null,
    "priority": 0.0,
    "expanded": false,
    "prune_reason": null
  }
}
```

约束：

- `node_id` 由搜索器生成，稳定的 `hypothesis_id` 保持现有 Schema 约束；
- 未获选的树节点不进入 `research_plan.v1.json`、数据审计或 EXP；
- 只有选中的叶子节点继续进入现有 `InnovationDiscoveryWorkflow` 的选择、数据源探测和审计流程；
- 节点中的 `hypothesis` 使用现有 `idea_card` 或 `hypothesis` 结构，不新增必需字段。

## 4. 扩展算子

扩展算子必须是有限、可审计的结构化操作，不允许自由生成任意修正。

| 算子 | 含义 | 必须发生的实质变化 | 常见触发信号 |
|---|---|---|---|
| `ROOT` | 从初筛合格卡片展开初始假设 | 由卡片生成完整 Hypothesis | 卡片 `ELIGIBLE` 且分数靠前 |
| `REFINE_MECHANISM` | 围绕核心机制做实质细化 | `mechanism` / `claim` / `novelty_gap` 至少一项改变 | Reviewer 指出机制重叠或覆盖解释不足 |
| `NARROW_SCOPE` | 缩小适用条件、数据条件或标注场景 | 适用条件或目标现象收窄，并保留可证伪性 | 数据条件过宽、证据不足或竞争解释过多 |
| `ADD_CONTROL` | 增加竞争解释或对照边界 | 增加可观测对照/控制变量/判别实验 | Reviewer 指出混杂或差异不可区分 |
| `CHANGE_PREDICTION` | 修改可观察预测或证伪条件 | `predictions` 或 `falsification_criteria` 发生实质变化 | 现有预测无法区分机制或指标不可测 |
| `STOP` | 不再扩展，作为叶子候选或淘汰 | 无扩展 | 通过门槛、预算不足、连续无改进 |

禁止：

- 只增加术语、正则项、模型名称、超参数或数据名称而没有机制/预测变化；
- 修改数据泄漏边界或删除 Claim；
- 在同一父节点上生成超过 `branching_factor` 个子节点；
- 无证据引用却声称已有工作支持新的机制差异。

## 5. 三类确定性约束

### 5.1 证据覆盖约束

证据覆盖由程序从现有证据和审查记录中计算，LLM 只解释原因，不直接决定覆盖率。

#### 核心字段

对完整假设，至少检查：

- `research_question` / `target_phenomenon`
- `mechanism` / `claim`
- `predictions`
- `falsification_criteria`
- `scientific_claims`（或 Idea Card 的 prediction / falsification / data requirements）
- `related_evidence_ids` / `related_works`

#### 计算方式

- `verified_refs`：指向真实存在且通过 quote 验证的 `evidence_id` / `paper_id`；
- `covered_fields`：具有可核验引文或明确来源的字段；
- `missing_fields`：空字段、无来源字段、被审查降级为 `INSUFFICIENT_EVIDENCE` 的字段；
- `evidence_coverage = len(covered_fields) / len(required_fields)`；
- `gap_count = unresolved_relevant_works 数 + missing_related_evidence_ids 数`；
- 不从证据不足直接推导“新颖性高”，证据不足同时提高不确定性和人工/Reviewer 复核需求。

#### 剪枝规则

- `schema` 或关键必填字段缺失 → 直接拒绝，不进入 LLM Review；
- `evidence_coverage` 低于配置下限且没有可核验来源 → 标记为 `INSUFFICIENT_EVIDENCE` 或要求补充证据，不进入可行性扩展；
- 若 `novelty_status == INSUFFICIENT_EVIDENCE`，保留节点但降低扩展优先级，不直接当作 PASS；
- 证据引用必须全部满足现有引用白名单校验。

### 5.2 机制去重约束

复用现有 `_idea_duplicate_level` 与相关归一化逻辑：

```text
DEFINITE:
  - 规范化 mechanism 完全相同
  - 高相似度 SequenceMatcher
  - token 关键词高度重叠（现有阈值）

SUSPECTED:
  - token 重叠达到疑似阈值
```

约束：

- 与任一祖先或 frontier 节点 `DEFINITE` 重复 → 直接剪枝；
- `SUSPECTED` → 不直接剪枝，但降低优先级并要求 Reviewer 判断是否只是换词；
- 比较对象仅限核心机制/主张，不因相同数据集、模型名或超参数误判重复；
- 子节点必须相对父节点在至少一个实质字段上发生变化，否则作为 no-op 拒绝；
- 节点间还要记录 `max_token_jaccard` 和最近邻节点，作为机制多样性指标。

### 5.3 可行性与预算约束

#### 两级评估

为避免每个节点都消耗大量 LLM 调用：

1. **廉价确定性预筛**（不调用 LLM）
   - Schema 校验
   - 必填字段/预测/证伪条件
   - 机制去重
   - 证据 ID 与引用校验
   - 预算/深度/节点数检查
2. **昂贵评估**（仅对通过预筛且优先级高的节点）
   - 新颖性检索/相关性/Review
   - 可行性评估
   - 必要时补充证据检索/深读

#### 预算门禁

每次扩展前检查：

```text
remaining_nodes > 0
remaining_expansions > 0
depth < max_depth
remaining_wall_minutes - reserve_wall_minutes_for_exp >= estimated_cost
remaining_api_usd - reserve_cost_usd_for_exp >= estimated_cost
remaining_llm_calls >= 1
```

任一不满足：

- 不扩展；
- 记录 `BUDGET_REJECTED` 或 `PAUSED_BUDGET`；
- 保留当前 frontier 和检查点。

#### 可行性值

复用 `assess_innovation_feasibility`：

- `decision ∈ {FEASIBLE, DEFER, INFEASIBLE}`；
- `score`、`expected_cost.wall_minutes`、`expected_cost.api_cost_usd`；
- `INFEASIBLE` 不进入扩展；
- `DEFER` 保留但不优先；
- 在剩余预算低于阈值时，不启动新的根节点或深层扩展。

## 6. Pareto frontier 与 Best-First 策略

### 6.1 保留目标向量

每个节点定义确定性目标向量，方向如下：

```text
maximize evidence_coverage
maximize novelty_gap_score        # 由证据缺口、低机制重叠组成
maximize testability              # 预测、证伪、指标完整度
maximize feasibility_score        # 已有可行性分数；未评估前为 null
minimize estimated_cost           # wall_minutes / api_cost_usd
```

其中：

```text
novelty_gap_score =
    evidence_gap_count / (1 + max_mechanism_overlap)
```

不使用固定权重加权和作为主决策规则，避免主观权重掩盖约束。

### 6.2 Pareto 支配

节点 A 支配节点 B，当且仅当：

- A 在所有可比较目标上不差于 B；
- A 至少在一个目标上严格优于 B。

保留：

- Pareto 非支配节点；
- 尚未完成评估、缺少可行性字段的节点（用乐观估计或标记为待评估）；
- 预算/状态允许的叶子候选。

被支配节点不立即删除，写入 `pruned` 或保留为低优先级观察项，方便论文分析。

### 6.3 Best-first 选择

若 frontier 存在多个非支配节点，用确定性优先级选择下一个扩展节点：

```text
priority_key = (
    feasibility_tier,            # 已评估 FEASIBLE > DEFER > 未评估 > INFEASIBLE
    evidence_coverage,           # 高优先
    novelty_gap_score,           # 高优先
    -max_mechanism_jaccard,      # 与已有候选差异大
    testability,
    -estimated_cost.wall_minutes,
    node_id                      # 稳定平局处理
)
```

说明：

- `feasibility_tier` 中未评估节点不应无限排在 FEASIBLE 后面；如果还未做可行性评估，先按证据和新颖性优先选少量节点评估；
- 同一节点不会被无限重复扩展；已扩展且所有子节点被剪枝的节点标记为 terminal；
- 全部失败或预算不足时，退回现有线性流程/知识综合回退，不阻塞整个 PLAN。

## 7. 搜索算法

### 7.1 伪代码

```python
def search_hypotheses(cards, budget, config):
    state = new_search_state(config)
    frontier = []

    # 1. 初始化根节点：只从 ELIGIBLE 卡片中取前 max_roots 个
    for card in eligible_cards(cards)[:config.max_roots]:
        node = expand_card_to_root(card)
        if precheck(node) and dedup_precheck(node, state):
            evaluate_novelty_if_budget_allows(node)
            frontier.append(node)
            state.add(node)

    while frontier and budget_available(state, budget):
        # 2. 从 Pareto frontier 选最有信息价值的节点
        frontier = pareto_filter(frontier, state)
        node = best_first(frontier)
        if not node or node.depth >= config.max_depth:
            move_to_leaves(node)
            continue

        # 3. 确定可扩展算子：由 Review 问题和证据缺口决定
        operators = select_operators(node, state.config)
        children = []
        for operator in operators[:config.branching_factor]:
            if not can_expand(node, operator, state, budget):
                continue
            child = llm_expand(node, operator)  # 仅生成候选内容
            if not schema_precheck(child):
                reject(child, "schema")
                continue
            if duplicate_definite(child, state):
                reject(child, "duplicate")
                continue
            child.metrics = deterministic_metrics(child, state)
            children.append(child)
            state.add(child)

        if not children:
            node.status = "TERMINAL"
            continue

        # 4. 昂贵评估只给高优先级子节点
        for child in prioritize_cheap(children)[:config.max_evaluate_per_expansion]:
            if not budget_available(state, budget):
                break
            evaluate_novelty(child)
            if child.novelty.status in {"ACCEPT", "PROVISIONAL_PASS"}:
                evaluate_feasibility(child)
            frontier.append(child)

        node.expanded = True

    # 5. 选择最终候选，交给现有工作流
    candidates = pareto_filter(frontier, state)
    selected = deterministic_select(candidates)
    state.selected_node_id = selected.node_id if selected else None
    save_search_state(state)
    return selected
```

### 7.2 两阶段成本控制

搜索阶段严格区分：

- **便宜操作**：
  - schema
  - 证据引用检查
  - 机制相似度
  - 预算/深度检查
  - 已缓存审查记录复用
- **昂贵操作**：
  - `plan_innovation_search_queries`
  - 新颖性检索
  - `assess_innovation_evidence`
  - 深读/全文
  - `review_innovation_novelty`
  - `assess_innovation_feasibility`

每个扩展最多评估少量子节点，且不能为每个节点运行数据下载/EXP。

### 7.3 与现有流程的接入点

建议新增可选配置：

```yaml
constraints:
  hypothesis_search_enabled: true
  hypothesis_search:
    max_roots: 2
    max_nodes: 8
    max_expansions: 4
    max_depth: 2
    branching_factor: 2
    max_llm_calls: 20
    reserve_wall_minutes_for_exp: 15
```

接入位置：

1. `InnovationDiscoveryWorkflow.run_cards`：
   - 保留原有卡片初筛；
   - 若启用搜索，把“逐张展开并线性修订”交给搜索器；
   - 搜索器返回 `selected_node` 后，交给现有 `_run_expanded` 做来源探测和审计。
2. `ResearchPlanner`：
   - 生成卡片/展开/Review/修订继续复用现有方法；
   - 搜索器只负责：
     - 生成带 `parent_id`/`operator` 的修订请求；
     - 决定哪些节点进入 Novelty Review；
     - 计算确定性指标和 Pareto 排序。
3. `plan/hypothesis_search.json` 独立持久化：
   - 搜索过程可恢复；
   - 每个节点的 `review`、`feasibility` 引用现有记录文件；
   - 不修改 `innovation_discovery.json` / `hypothesis.schema.json` 必需字段。
4. 默认行为：
   - `hypothesis_search_enabled` 缺省为 `false`；
   - 关闭时完全沿用当前主流程；
   - 搜索失败或预算不足时回退到现有线性流程。

## 8. 文档和指标输出

搜索结束后应生成可审计摘要，至少包括：

```json
{
  "selected_node_id": "N003",
  "frontier_size": 2,
  "total_nodes": 7,
  "expanded_nodes": 3,
  "pruned": [
    {"node_id": "N002", "reason": "duplicate_definite"},
    {"node_id": "N004", "reason": "feasibility_infeasible"}
  ],
  "metrics": {
    "evidence_coverage": 0.86,
    "max_mechanism_overlap": 0.21,
    "feasible_nodes": 2,
    "estimated_llm_calls": 11
  }
}
```

可以在 `innovation.md` 中输出搜索树和 Pareto 前沿表格，便于论文实验分析。

## 9. 评估方案

### 9.1 基线

与当前线性流程对比，保持：

- 同一模型和温度；
- 同一任务输入和预算；
- 同一检索源、深读上限和 Schema 校验。

对照组：

1. **Baseline**：当前线性 Idea Card → Revision 流程；
2. **Ablation-1**：去掉证据覆盖约束；
3. **Ablation-2**：去掉机制去重约束；
4. **Ablation-3**：不用 Pareto/best-first，随机选择 frontier 节点；
5. **Ours**：证据 + 去重 + 可行性约束 + Pareto best-first。

### 9.2 指标

- 唯一机制候选数量 / 机制重复率；
- `evidence_coverage` 提升；
- `INSUFFICIENT_EVIDENCE` 比例；
- 可行候选通过率；
- 进入 Pilot/Confirmation 的成功率；
- 搜索节点数、LLM 调用数、token/费用、墙钟时间；
- 最终假设的 Reviewer 分数或人工盲评（新颖性、可检验性、机制清晰度）。

建议优先在测试集的 10 个任务中选择难度较高的任务（如任务 9）做小规模对比，不要求一开始跑全量。

## 10. 风险与边界

1. **LLM 预测分数不可靠**
   - 证据覆盖、重复度、预算、Schema 全部由代码计算；
   - LLM 只提供机制扩展文本和语义 Review。

2. **搜索成本增长**
   - 必须设置 `max_nodes`、`max_expansions`、`max_depth`、调用预算；
   - 为 EXP 预留预算，不能因为搜索耗尽 wall time。

3. **证据不足不等于低质量**
   - `evidence_coverage` 低但 `gap_count` 高可能说明值得探索；
   - 因此同时保留“证据缺口”和“证据覆盖”，用 Pareto 表达取舍，不单指标排序。

4. **语义重复仍可能漏检**
   - token/文本相似度只能拦截明显重复；
   - `SUSPECTED` 必须保留给 Reviewer，不能全部自动删除。

5. **搜索出的候选不能直接跳过 EXP 门禁**
   - 只选择叶子节点进入来源探测、数据审计和协议审查；
   - 搜索阶段不下载数据、不训练模型。

6. **可复现性**
   - 节点 ID、算子、父子关系、优先级、剪枝原因必须落盘；
   - 所有平局使用稳定 ID 排序，避免依赖 Python set 遍历顺序。

## 11. 后续实施顺序

1. 定义 `HypothesisNode`、搜索配置和 `hypothesis_search.json` Schema/记录；
2. 接入廉价预筛和去重；
3. 接入证据覆盖与缺失证据报告（复用 `_scientific_evidence` / Review 记录）；
4. 接入可行性评估和预算门禁；
5. 实现 Pareto frontier / best-first 选择；
6. 将 `InnovationDiscoveryWorkflow._review_ideas` 的线性循环包装成可替换搜索后端；
7. 增加开关、恢复检查点、回退路径；
8. 先在 mock/单元测试验证，再在 1–2 个真实任务上做小规模对比。

暂不实现时，本文作为算法设计和后续实验记录依据。
