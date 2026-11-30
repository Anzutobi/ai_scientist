# Skills：可执行的科研方法

参考 [Supervisor-Skills](https://github.com/hkustdial/supervisor-skills) 的组织方式，
把各阶段的执行方法沉淀成**按需加载的技能包**：
每个技能只讲"这一类工作怎么做、做到什么程度算过、产出什么"。

## 与 docs 的分工

| 层 | 位置 | 回答什么 | 读者 |
|---|---|---|---|
| 规范 | `docs/0X-*.md` | 字段是什么意思、门禁 ID 是什么 | 人 |
| 技能 | `skills/<name>/SKILL.md` | 这一步具体怎么做、常见的坑 | 模型（也适合人读） |

一句话：**docs 定契约，skills 定方法与产物形状。**

技能由 `capabilities/skills.py` 在运行时加载：

- 读取 frontmatter（`name` / `description`）与正文；
- 按阶段映射：`LIT → literature-review`、`PLAN → experiment-design`、…；
- 注入到对应阶段的 LLM system prompt（LIT 的 planner/claim、深读的 methods/design）；
- 没有技能目录时返回空上下文，调用照常进行；
- 非 editable 安装可用 `SCIENTIST_SKILLS` 指向技能目录。

```bash
py -m scientist_core skills list
py -m scientist_core skills show literature-review
```

运行时不再维护单独的提示词文件：编排层把「阶段契约（`docs/07` + `schemas/`）」+
「对应技能」+「本次输入路径」拼在一起调用。7 个技能覆盖全部阶段：

| 阶段 | 技能 | 对应规范 |
|---|---|---|
| `LIT` | `skills/literature-review/` | `docs/01-literature.md` |
| `PLAN` | `skills/experiment-design/` | `docs/02-plan.md` |
| `EXP` | `skills/experiment-execution/` | `docs/03-experiment.md` |
| `DIAG` | `skills/error-analysis/` | `docs/04-error-analysis.md` |
| `WRITE` | `skills/paper-writing/` | `docs/05-writing.md` |
| `EVOLVE` | `skills/self-iteration/` | `docs/06-self-iteration.md` |
| `MEM` | `skills/memory-curation/` | `docs/08-memory.md` |

## 每个技能的结构

沿用 Supervisor-Skills 的骨架：

```text
skills/<name>/
└── SKILL.md
```

`SKILL.md` 包含：

1. **frontmatter**：`name` + `description`（一句话说明做什么、什么时候用）；
2. **概览**：这个技能的边界与判断标准；
3. **何时使用 / 何时不用**：避免技能误触发、互相抢活；
4. **能力检查**：缺检索/缺统计/缺文件权限时如何降级或停止；
5. **流程**：分步骤，每步有明确的中间产物；
6. **门禁**：与 `docs/` 里的检查项一一对应；
7. **输出契约**：写哪些文件、字段从哪来；
8. **反模式**：这一类工作最常见的错误；
9. **交接**：上游给什么、下游要什么。

## 与 Supervisor-Skills 的差异

- **正文用中文**：本项目文档与论文都是中文，技能正文也保持中文；只保留英文的
  `name` 与 YAML 字段名，便于检索与工具识别。
- **不复制其内容**：只借鉴结构（frontmatter、when-to-use、capability check、gates、
  handoff），科研方法与门禁均来自本项目的 `docs/`。
- **以 docs 为权威**：技能里的字段与门禁如果在 docs 中变更，以 docs 为准并同步技能。
- **许可**：只借鉴结构，未复制 Supervisor-Skills 的正文；不沿用其 CC BY-NC-SA 许可，
  本项目许可证另行确定。

## 怎么触发

自然语言即可，不需要记命令：

- "帮我查一下这个方向有没有人做过" → `literature-review`
- "把这个想法变成一个能做的实验" → `experiment-design`
- "这批结果显著吗 / 为什么没复现" → `error-analysis`
- "把结果写成报告 / 写 Method 和 Results" → `paper-writing`
- "复盘一下这次为什么慢" → `self-iteration`
- "把这次的经验记下来" → `memory-curation`

## 新增一个技能

1. 先确认它不被现有技能覆盖，且对应一个明确的阶段或可复用工作；
2. 建 `skills/<name>/SKILL.md`，写 frontmatter（name 用 kebab-case）；
3. 流程里每一步都要有中间产物，门禁必须能对应到 `docs/` 的检查项；
4. 不要复制 `docs/` 的表格；只写"怎么做"，字段细节回链到 docs；
5. 更新本文件的映射表与 `README.md` 的目录树。
