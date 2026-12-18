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

科学设计能由当前执行器实现时，在 execution_assessment 中填写下列映射。每个键都是原科学协议的 ID。

- sources 的值为 `{role, ref}`。唯一的 primary_dataset 指向 dataset_ref。generated 执行器接收 auxiliary_dataset 和 external_asset，两者的 ref 对应 generated_plan.assets 的文件名。已指定的 source、revision、sha256 随映射保留。reference_material 的 ref 标明文献或设计资料，仅供引用。第二个独立评估队列无法用辅助文件替代。
- groups 的值为 `{role, method_ref, configuration, source_refs}`。role 取 baseline、candidate 或 control，method_ref 是这一组实际执行的方法。source_refs 引用主数据源及该组使用的文件、参考资料。configuration 只写科学设计锁定的参数，沿用默认值时写 {}。内置执行器按模型参数名填写；generated 按步骤主产物登记参数，例如 `{"trained_model":{"C":0.5}}`。冻结时核对处理条件及来源与原组别的对应关系。
- measurements 的值为执行指标 ID，claims 的值为分别登记的 C1、C2 等。多个测量共用一个指标时，shared_measurement_reasons 按指标解释为何相同样本、阶段与评分口径可以复用。各条科学主张已写明的结构化判据会自动沿用。需从原设计提取判据时，在 claim_rules 下按**科学主张 ID**给出 direction 及 minimum_effect、minimum_value 或 statistical_requirement，可含 required_stage。核对判据忠于原设计，分群、时间或统计单位不同的观测不能随意合并。

以草案、Charter、输入证据和已登记能力为依据。先确认研究问题、当前阶段和核心主张。逐项核对「主张 → 预测 → 观测与指标 → 对照 → 统计判据」。检查测量覆盖范围、方向、阈值、标签及采集输入。指标定义和实现的科学审查沿用独立登记流程。性能主张允许比较完整方法，特定机制主张需要能区分竞争性解释的证据。

## 数据、对照与推断

核查训练与留出数据隔离。重点看预处理、特征选择、重采样、伪标签、调参，以及重复样本、分组和时间边界。检查对照是否共享约定的数据、比较条件、计算预算和额外信息，并能否用已登记操作、评价器和冻结输入执行。

按实验单位复核配对、依赖性、伪重复、检验和不确定性。把推断限定在实际数据、划分和对照范围，按当前协议契约核查可复现性。仅当核心主张需要时要求附加对照、数据或统计设计。

## 按阶段校准阻断

Pilot 判断流程、数据、测量与资源可行性。仍需修复会破坏本阶段结果的缺陷。只影响正式推断的问题用 Confirmation 范围标记。Confirmation 验证冻结的比较、测量与判定是否足以支持核心主张。用户锁定范围内的简化方案只要足以回答问题且可执行，就可批准。

只有在核心主张无法检验、结果失去可信度或协议无法执行时使用阻断。把可选完善列为 warning，并区分证据不足、科学设计缺陷和当前平台能力限制。严重程度及阶段值使用输入契约。

## 退修意见

每条指出字段或步骤、可定位的现象、对结果的影响、判断依据和最小修改动作。现有草案可定位的证据优先。必要时给出 revision_example，修订由 Planner 完成。使用现有 Protocol Issue 字段和审查回执。
