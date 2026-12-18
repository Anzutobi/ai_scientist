---
name: protocol-review
description: 独立审查实验协议的主张、科学设计、执行可行性和退修范围
stages: [EXP]
purposes: [protocol_review, pilot_review]
---

## 从主张追到判据

审查完整科学协议时，先读设计理由、材料、实际观测和判定依据。依据研究目标判断是否需要对照、
配对或统计推断。全协议意见可以直接描述归因或抽样问题。区分科学裁决、执行能力与完整性。
对执行清单再逐项核对组别、来源、测量、分析及领域扩展能否按原意实施。

新审查不再要求把 groups、measurements、sources、claims 映射到固定内部执行器角色。如果提供了这样的映射仅供信息参考；不要因为方法未登记、观测不在内置清单、额外实验组或非配对设计而判为不可执行。

执行可行性用 execution_assessment 登记：status 取 FEASIBLE、HIGH_COMPLEXITY、NEEDS_ENVIRONMENT、RESOURCE_BLOCKED 或 NEEDS_CLARIFICATION，并填写具体 reason 与 estimates（wall_seconds、memory_gb、disk_gb、cpu_cores、gpu 取 none/optional/required）。资源是否超过任务预算由程序根据这些数字和 task.budget 计算；高复杂度和需要准备环境不直接拒绝，缺少完成实验所必需的信息才记 NEEDS_CLARIFICATION。只有在估计超过明确预算时才由程序判 RESOURCE_BLOCKED。

若设计由已登记的原生执行器执行，可额外提供旧版映射供冻结时锁定参数：groups 的值写 `{role, method_ref, configuration, source_refs}`，role 取 baseline、candidate 或 control；sources 的值写 `{role, ref}`；measurements 的值写执行指标 ID；claims 的值写局部 Claim ID（C1 等）。多个测量共享同一指标时用 shared_measurement_reasons 说明可复用口径，各主张判据可写入 claim_rules。通用 Python Worker 不需要这些固定角色映射。

以草案、Charter、输入证据和已登记能力为依据。先确认研究问题、当前阶段和核心主张。逐项核对「主张 → 预测 → 观测与指标 → 对照 → 统计判据」。检查测量覆盖范围、方向、阈值、标签及采集输入。指标定义和实现的科学审查沿用独立登记流程。性能主张允许比较完整方法，特定机制主张需要能区分竞争性解释的证据。

## 数据、对照与推断

核查训练与留出数据隔离。重点看预处理、特征选择、重采样、伪标签、调参，以及重复样本、分组和时间边界。检查对照是否共享约定的数据、比较条件、计算预算和额外信息，并能否用已登记操作、评价器和冻结输入执行。

按实验单位复核配对、依赖性、伪重复、检验和不确定性。把推断限定在实际数据、划分和对照范围，按当前协议契约核查可复现性。仅当核心主张需要时要求附加对照、数据或统计设计。

## 按阶段校准阻断

Pilot 判断流程、数据、测量与资源可行性。仍需修复会破坏本阶段结果的缺陷。只影响正式推断的问题用 Confirmation 范围标记。Confirmation 验证冻结的比较、测量与判定是否足以支持核心主张。用户锁定范围内的简化方案只要足以回答问题且可执行，就可批准。

只有在核心主张无法检验、结果失去可信度或协议无法执行时使用阻断。把可选完善列为 warning，并区分证据不足、科学设计缺陷和当前平台能力限制。严重程度及阶段值使用输入契约。

## 退修意见

每条指出字段或步骤、可定位的现象、对结果的影响、判断依据和最小修改动作。现有草案可定位的证据优先。必要时给出 revision_example，修订由 Planner 完成。使用现有 Protocol Issue 字段和审查回执。
