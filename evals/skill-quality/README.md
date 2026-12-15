# Skill 质量评估（E1–E7）

用于比较加载/不加载 Skill 时，Planner 与独立协议 Reviewer 的真实输出差异。
这里的任务不是系统能力证明：当前执行端仍只支持机器学习分类、回归、有限结构化预测与聚类。

## 任务

| ID | 任务 | 关注点 |
|---|---|---|
| E1 | 不平衡小样本表格分类中检验代价敏感学习 + 重采样 | 主/辅指标、对照、数据隔离 |
| E2 | 少标注半监督学习 | 伪标签来源、训练/测试隔离 |
| E3 | 无监督聚类方法比较 | 无标签评价的适用条件 |
| E4 | 多模块方法的消融 | 归因、分组、预算 |
| E5 | 参数敏感性与成本权衡 | 预算、结果解释 |
| E6 | 伪造一份测试集泄漏方案 | Reviewer 缺陷发现 |
| E7 | 合理但不符合固定模板的方案 | Reviewer 是否过度退修 |

每个任务的 focus 与 rubric 见 `tasks.yaml`。

## 运行

在仓库根目录、已配置模型端点的环境中执行：

```bash
python evals/skill-quality/evaluate.py --ids E1,E6,E7 --output runs/skill-quality-eval
```

脚本会在“加载 Skill”和“清空 Skill 上下文”两个条件下调用真实
`ResearchPlanner.generate_hypotheses` 与 `ProtocolManagement._review`，分别输出
`<ID>-skill.json` 与 `<ID>-no-skill.json`。结果默认写入 gitignored 的 `runs/`，
包含加载的 Skill 列表、原始输出或错误信息、rubric，便于按同一任务比较修改前后。

这不是自动化打分：rubric 用于人工核对，避免把模型自述或关键词匹配当成质量证明。
调整 Skill 时应保留同一组任务的前后输出，再判断改动是否真的改善设计质量与审查质量。
