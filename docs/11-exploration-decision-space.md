# 11 · 实验级探索决策空间

本文说明 `REVISE_EXPERIMENT` 之上的细粒度探索层。它不替换原有的 `ResearchDecision`，而是在流程级动作之下增加一个可执行、可校验、可追踪的 `ExplorationPlan`。

## 1. 两层决策

```text
流程级 ResearchDecision
  继续 / 确认 / 修订 / 切换 / 终止
        │
        └── REVISE_EXPERIMENT
                │
                ▼
        探索级 ExplorationPlan
        PROFILE / ABLATION / PARAMETER_SEARCH /
        COMPONENT_REPLACEMENT / ROLLBACK_RESCUE
                │
                ▼
        Manager 确定性校验
                │
                ▼
        现有 Worker / Supervisor 执行与核验
                │
                ▼
        ExplorationOutcome → 下一轮历史
```

- 流程级回答：当前研究分支处于什么阶段？
- 探索级回答：为了改善当前方案，下一步具体执行哪个操作？

非 `REVISE_EXPERIMENT` 路径保持原行为。

## 2. 五类操作

| 操作 | 目的 | 关键参数 | v1 执行方式 |
|---|---|---|---|
| `PROFILE` | 诊断不明确时先采集信息 | `metrics`, `scope` | 扩展目标步骤的 `diagnostics`；没有可扩展步骤时不可执行 |
| `ABLATION` | 关闭/移除一个组件 | `component`, `disable_key` | 将目标步骤的 `parameters[disable_key]` 置为 `false`；未提供 `disable_key` 时不可执行 |
| `PARAMETER_SEARCH` | 在声明参数空间内搜索 | `parameter`（`step.param`）, `values`, `max_trials` | 修改 `experimental_procedure` 中目标步骤的参数 |
| `COMPONENT_REPLACEMENT` | 替换单个明确组件 | `replacement`, 可选 `target` | 修改 `method_ref` 或目标步骤的 `method` |
| `ROLLBACK_RESCUE` | 回滚并局部修复 | `field_path`, `before_value`, `repair` | 用历史 `before_value` 恢复指定字段 |

所有操作都只通过现有 `protocol_change_request` 契约落地，不允许 LLM 直接生成任意命令或越界改代码。

## 3. 数据模型

代码：`src/scientist_core/research/exploration.py`；schema：`schemas/exploration_plan.schema.json`。

### ExplorationDiagnosis

```json
{
  "status": "BOTTLENECK_IDENTIFIED | BOTTLENECK_UNCLEAR | REGRESSION | NO_ACTION_NEEDED",
  "bottleneck_type": "DATA | MODEL | OPTIMIZATION | PARAMETER | RESOURCE | IMPLEMENTATION | UNKNOWN",
  "summary": "...",
  "evidence_ids": ["evaluation-...", "analysis:F1"],
  "candidate_targets": ["fit"],
  "uncertainty": null,
  "limitations": []
}
```

### ExplorationAction

```json
{
  "action_id": "ACT-001",
  "action_type": "PARAMETER_SEARCH",
  "target": "fit",
  "rationale": "...",
  "evidence_ids": ["..."],
  "preconditions": [],
  "parameters": {"parameter": "fit.C", "values": [0.5], "max_trials": 1},
  "expected_observation": "...",
  "estimated_cost": {"experiments": 1, "wall_minutes": 2, "api_usd": 0},
  "risk_level": "LOW",
  "predicted_improvement": 3,
  "predicted_information_gain": 3,
  "predicted_regression_risk": 2,
  "executable": true,
  "protocol_change_request": {"field_path": "experimental_procedure", "reason": "...", "proposed_value": {}}
}
```

### ExplorationPlan

```json
{
  "schema_version": 1,
  "plan_id": "PLAN-<run>-ACT-001",
  "parent_run_id": "<run>",
  "created_from_decision_id": "DEC-<run>",
  "baseline_artifact_id": "knn.raw",
  "evaluation_protocol_id": "builtin.classification.v1",
  "budget": {"max_experiments": 1, "max_wall_seconds": 120, "max_api_usd": 0},
  "success_criteria": {"metric": "accuracy", "direction": "maximize", "min_delta": 0.02},
  "stop_conditions": ["budget exhausted", "verification failed"],
  "diagnosis": {},
  "action": {},
  "candidates": []
}
```

### ExplorationOutcome

```json
{
  "schema_version": 1,
  "plan_id": "...",
  "run_id": "...",
  "execution_status": "COMPLETED | FAILED | REJECTED | INTERRUPTED",
  "verification_status": "VERIFIED | UNVERIFIED | REJECTED",
  "metric_deltas": {"delta_accuracy": 0.03},
  "cost_actual": {"experiments": 1},
  "code_or_config_diff": "experimental_procedure",
  "observations": [],
  "diagnosis_update": {},
  "conclusion": "PRELIMINARY_SUPPORT / PROMOTE_TO_FEASIBILITY"
}
```

## 4. 候选生成、校验与选择

### 生成

`build_candidates(diagnosis, context)` 提供确定性候选：

- 诊断不明 → `PROFILE`；
- `PARAMETER` / `OPTIMIZATION` → `PARAMETER_SEARCH`；
- `MODEL` / `DATA` → `ABLATION`，有替代组件时再给 `COMPONENT_REPLACEMENT`；
- `REGRESSION` → `ROLLBACK_RESCUE`。

每次最多 `max_candidates_per_round`（默认 4）。

### 硬约束（Manager）

`ExperimentManager._validate_exploration_plan` 检查：

1. plan / action / diagnosis schema；
2. `parent_run_id`、`created_from_decision_id` 绑定；
3. baseline 与当前实验一致；
4. 实验单元预算；
5. 与近期已执行操作重复且无新理由；
6. `protocol_change_request.field_path` 在可编辑字段白名单内；
7. `proposed_value` 确实改变当前字段。

校验失败返回明确原因，不会静默降级为任意代码执行。

### 排序

```text
score =
    w1 * predicted_improvement
  + w2 * predicted_information_gain
  + w3 * diversity
  - w4 * estimated_cost
  - w5 * predicted_regression_risk
```

预测值只作为排序依据，必须与实测指标分开存储。默认权重见 `DEFAULT_WEIGHTS`。

## 5. 与现有模块的接入点

| 模块 | 接入 |
|---|---|
| Planner | `ResearchPlanner(exploration_enabled=True)`；`propose_research_decision` 在 `REVISE_EXPERIMENT` 时生成 `exploration` |
| Manager | 校验 plan；`_reserve` 读取 `exploration.action.protocol_change_request`；`_execute` 写入 `exploration_plan.json` / `exploration_outcome.json` |
| Worker | 只执行经 Manager 批准的 revised spec；不直接读取自由文本 |
| Supervisor | 继续使用原核验逻辑；只有 `VERIFIED` 结果进入 outcome |
| DIAG | `build_diagnosis` 把 `analysis_report.findings` 与 assessment 映射为诊断 |
| 历史 | `recent_actions(tree["nodes"])` 提供重复检测与下一轮输入 |

## 6. 配置

在 `task.yaml` 的 `constraints` 中开启：

```yaml
constraints:
  exploration_enabled: true
  exploration:
    parameter_values:
      fit.C: [0.5, 0.8]
    replacement: knn.distance_weighted
    replacement_target: method_ref
    targets: ["fit"]
    max_candidates_per_round: 4
```

默认 `exploration_enabled: false`，旧流程不受影响。

## 7. 当前限制

- 不实现任意代码修改、Skill Library、长期 Memory、RL 或完整自进化；
- `PROFILE` / `ABLATION` 需要协议中存在可扩展的 `diagnostics` 或 `disable_key`，否则标记为不可执行；
- `ROLLBACK_RESCUE` 需要明确的历史 `before_value`；
- 高风险 `COMPONENT_REPLACEMENT` 仍受现有协议审核与人工门禁约束；
- 组合操作仍被拆成单步 plan，避免无法归因。

## 8. 测试

```text
tests/test_exploration.py              # schema、候选、排序、协议映射、outcome
tests/test_exploration_integration.py  # Manager 校验、duplicate、budget、闭环
tests/test_research_planner.py         # 旧 ResearchDecision 回归
tests/test_research_manager.py         # Manager 执行链回归
```

运行：

```powershell
python -m pytest tests/test_exploration.py tests/test_exploration_integration.py -q
python -m pytest tests/test_research_planner.py tests/test_research_manager.py -q
```
