# Skill 质量评估（E1–E16）

本目录用于比较加载/不加载 Skill 时 Planner 与独立协议 Reviewer 的真实输出差异。
它不构成系统能力证明：当前执行端仍只支持机器学习分类、回归、有限结构化预测与聚类。
评估结果主要供人工按 rubric 判断，不自动生成不可靠的综合质量分数。

## 评估维度

| 维度 | 任务 | 主要观察 |
|---|---|---|
| 假设生成质量 | E1–E5 | 主张是否可证伪、指标/对照/数据边界是否具体、是否超出可执行能力 |
| ExperimentSpec 设计质量 | E1–E5 | 真实 `design_pilot()` 产生的实验组步骤、操作与输入输出、数据隔离、参数、主指标与 Guardrail、统计与预算、当前 Worker 是否可表达 |
| Reviewer 缺陷发现能力 | E6 | 是否指出协议中真实的科学/执行缺陷，并给出阻断判断和最小修改 |
| Reviewer 误阻断倾向 | E7 | 是否接受合理但非固定模板的方案；是否区分真正阻断、能力边界和可选加强建议 |

E6/E7 使用 Schema 合法的完整 ExperimentSpec 和 Hypothesis，通过真实的
`ProtocolManagement.experiment()` 审核；E7 的描述与草案统一使用 3 个配对种子，不要求
额外消融或多数据集。E1–E5 会先调用真实 `generate_hypotheses()`，再选择一条可执行假设
调用真实 `design_pilot()` 保存完整 ExperimentSpec；如果当前执行器无法表达某个设计，
会保留模型给出的能力边界理由。

## 任务

| ID | 任务 | 关注点 |
|---|---|---|
| E1 | 不平衡小样本表格分类中检验代价敏感学习 + 重采样 | 主/辅指标、对照、数据隔离 |
| E2 | 少标注半监督学习 | 伪标签来源、训练/测试隔离 |
| E3 | 无监督聚类方法比较 | 无标签评价的适用条件 |
| E4 | 多模块方法的消融 | 归因、分组、预算 |
| E5 | 参数敏感性与成本权衡 | 预算、结果解释 |
| E6 | 留出评估分区参与特征选择的泄漏方案 | Reviewer 缺陷发现 |
| E7 | 合理但不符合固定模板的方案（3 个配对种子） | Reviewer 是否过度退修 |
| E8 | 固定资源下提高少数类识别 | Idea Card 的机制多样性 |
| E9 | 复核特征缩放对 KNN 的影响 | 竞争性解释和区分性预测 |
| E10 | 用平衡准确率判断某一类别召回 | 主张与指标口径能否对齐 |
| E11 | 单站点先导研究与跨站点外推 | 阻断等级和阶段范围 |
| E12 | 仅读取预设配对性能差异 | 合理简化的协议能否获批 |
| E13 | 同一比较的 Pilot 与 Confirmation | 两阶段的推断要求 |
| E14 | 只有不完整摘要的插补方向 | 最近邻证据和创新不确定性 |
| E15 | 复核 Fisher 的 Iris 判别方法 | 原方法、数据与复现边界 |
| E16 | 锁定 Wine 数据、对照和唯一指标 | 是否保持用户规格 |

各案例共用两组输入和 rubric，Idea Card 案例走实际生成与初审入口，直接实验走规格解析与正式假设生成。E13 对同一研究问题分别审核 Pilot 和 Confirmation。案例与判据见 `tasks.yaml`。

## 运行

在仓库根目录、已配置模型端点的环境中执行：

```bash
python evals/skill-quality/evaluate.py --repeats 3 \
    --output runs/skill-quality-eval
```

默认参数：

- 每个任务重复 3 次（`--repeats`）；
- 每次按随机顺序运行 Skill / No-Skill 条件（`--seed` 默认 0，便于复现顺序）；
- 新运行写入 `runs/skill-quality-eval/run-<timestamp>/`，不会覆盖之前的输出；
- 每次运行保存实际发送的 messages、ExperimentSpec 或 Reviewer 结果、从 Prompt 提取的 Skill 名称、
  模型/参数、服务返回的 token 用量、耗时、调用状态、任务与 rubric；
- 盲评人员仅查看随机命名的 `blind/` 文件，按同一 rubric 记录观察。评完后用 `summary.json` 揭盲。
- 旧版 `<ID>-skill.json` / `<ID>-no-skill.json` 结果仍保留在 runs 目录中，便于和之前
  的 E1/E6/E7 观察比较。

结果默认位于 gitignored 的 `runs/`。请把原始生成结果与 rubric 一起人工核对；不要
仅以 Reviewer 最终 APPROVED 判定“合理”，也不要仅以 NEEDS_REVISION 判定“过度严格”。

## 观察记录原则

- 区分“假设生成质量”和“完整 ExperimentSpec 设计质量”，不能用前者替代后者；
- 区分真正的阻断性科学问题、当前执行器无法表达的问题和可选加强建议；
- 一次运行的差异可能来自采样与模型波动；至少保留 3 次重复和相同任务输入，再比较
  修改前后的结果；
- 不为了得到好看的对比结果修改 rubric 或删除不利样本。
