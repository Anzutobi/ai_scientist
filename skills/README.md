# Skills：按需加载的科研方法知识

参考 [Supervisor-Skills](https://github.com/hkustdial/supervisor-skills) 的组织方式，
把科研方法、领域经验和审查要点沉淀成**按需加载的知识包**。Skill 给模型判断依据，
不是可执行的固定工作流，也不代替 Schema、Protocol Compiler、Claim Registry 或
Supervisor。

## 与 docs 的分工

| 层 | 位置 | 回答什么 | 读者 |
|---|---|---|---|
| 规范 | `docs/0X-*.md`、`schemas/` | 字段、状态机、门禁和运行契约 | 程序 + 人 |
| 技能 | `skills/<name>/SKILL.md` | 这一类工作怎么做、常见的坑与反模式 | 模型（也适合人读） |
| 执行约束 | `experiment_procedure.py`、`protocol_compiler.py`、协议审稿、Supervisor | 什么方案真正可执行、什么结果可采信 | 确定性代码 |

一句话：**docs 定契约，skills 定方法与判断，编译器/Supervisor 定执行边界。**

## 动态加载

运行时由 `capabilities/skills.py` 加载：

- 读取 YAML frontmatter 与正文；没有技能目录时返回空上下文，不阻塞任何阶段；
- 保留按阶段加载的兼容接口 `load_skill()`、`skill_for_stage()`、`skill_context()`；
- 本轮新增 `resolve_skills(stage, brief, purpose=None)` / `skill_context_for(...)`：
  - 一个阶段可加载多个 Skill：通用科研设计 Skill + 阶段默认 Skill + 匹配的领域 Skill；
  - 领域 Skill 必须与任务 domain 匹配，领域不匹配时不会加载其他领域指导；
  - 触发词和研究问题关键词用于辅助匹配，不覆盖领域边界；
  - 不通过额外 LLM 调用选择 Skill；
  - 总注入字符有预算；超预算时整章取舍并列出省略章节，避免只截断正文开头而丢掉审查与反模式部分。

### 元数据

`name`、`description` 保持兼容；可选字段只用于发现和匹配：

```yaml
---
name: machine-learning-experiment-design
description: 帮助模型设计严谨的机器学习实验
stages: [PLAN, EXP]
domains: [machine-learning, machine learning, ml]
triggers: [classification, regression, clustering]
purposes: [hypothesis, experiment_design, protocol_review]
---
```

- `stages`：适用阶段（LIT/PLAN/EXP/DIAG/WRITE/...）；没有该字段时沿用旧的阶段映射。
- `domains`：领域别名；声明了领域的 Skill 不会在无关领域加载。
- `triggers`：研究类型或关键词，用于同领域内辅助匹配。
- `purposes`：具体用途（如 `hypothesis`、`experiment_design`、`protocol_review`、`method_extraction`）。

## 当前 Skill 列表

| 名称 | 职责 | 主要接入点 |
|---|---|---|
| `experiment-design` | 跨领域通用科研实验设计：从主张反推实验、对照、变量、指标、统计、预算 | Planner 假设生成与实验设计、协议审稿 |
| `machine-learning-experiment-design` | 机器学习实验设计的领域补充：数据隔离、泄漏、基线公平性、指标与统计适用条件 | 与通用 Skill 一起在机器学习任务中加载 |
| `pilot-experiment` | 预实验设计与结果续跑判断 | Planner 的 Pilot 设计/评估、协议审稿 |
| `paper-method-extraction` | 从论文全文中抽取方法、基线、数据集、指标、实验设计与局限 | Deep Read |
| `literature-review` | 文献检索、证据抽取与 gap 分析 | LIT 的 query planner / claim extraction |
| `innovation-discovery` | 创新探索的问题框定、定向检索、新颖性判断与修订 | PLAN 创新发现 |
| `experiment-execution` | 实验执行与记录 | 执行阶段 |
| `error-analysis` | 误差诊断与归因 | DIAG |
| `paper-writing` | 证据约束写作 | WRITE |
| `self-iteration` / `memory-curation` | 自我迭代与记忆整理 | EVOLVE/MEM（占位阶段） |

Deep Read 属于论文方法与设计抽取，注入 `paper-method-extraction`，不再按 PLAN 阶段注入
`experiment-design`。Skill 中推荐的方法只有在当前 Worker、Evaluator、数据格式和环境
支持时才可执行；添加新领域 Skill 只扩展知识层面，不代表执行端已具备该领域能力。

阶段边界：`pilot-experiment` 只用于 Pilot 设计、Pilot 审稿和 Pilot 结果分析/续跑决策；
Confirmation 的设计、审稿与普通评估只加载通用实验设计与匹配的领域 Skill。
结果分析和 ResearchDecision 从现有上下文的 `domain` 获取领域；无法确定领域时仅加载通用指导。

## 命令

```bash
py -m scientist_core skills list
py -m scientist_core skills show literature-review
```

## 新增一个领域 Skill

1. 先确认它不被现有 Skill 覆盖，且对应明确的方法知识缺口；
2. 建 `skills/<name>/SKILL.md`，frontmatter 写 `name`、`description` 以及适用的 `stages/domains/triggers/purposes`；
3. 正文只写这类研究怎么做、常见缺陷与反模式，不复制 `docs/` 的契约表格，也不写死执行流程；
4. 明确当前系统能力边界：不能被当前执行器表达的方法要标注为建议/待扩展，不能伪装成可执行步骤；
5. 更新本文件的 Skill 列表；如需接入新调用点，在对应 Planner/Reviewer 调用处按 `purpose` 加载。

## 与 Supervisor-Skills 的差异

- 正文以中文为主，只保留英文的 `name` 与 YAML 字段名；
- 只借鉴结构（frontmatter、when-to-use、capability check、anti-pattern、handoff），科研方法来自本项目的证据与实践；
- 以 `docs/` 与 `schemas/` 为契约权威；Skill 中的字段或门禁若与契约冲突，以契约为准并同步技能；
- 只借鉴结构，未复制 Supervisor-Skills 的正文，不沿用其 CC BY-NC-SA 许可。
