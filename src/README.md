# src/ —— 代码结构与实现状态

当前有两条入口。`python -m scientist_core study` 执行面向研究者的 LIT → PLAN → EXP 流程；`init/run/resume` 保留通用阶段状态机，后续论文撰写、误差分析、自迭代和记忆阶段仍按 §4 表格实现。

规范在 `../docs/`，方法在 `../skills/`，产物契约在 `../schemas/`；这里只放代码。

## 1. 当前结构

```text
src/scientist_core/
├── __init__.py
├── __main__.py           python -m scientist_core
├── cli.py                init / run / resume / inspect / validate      ✅
├── study_cli.py          study 访谈、恢复与结果摘要                 ✅
├── orchestrator.py       状态机、gate 落盘、history、产物校验          ✅
├── contracts/
│   ├── loader.py         YAML/JSON、原子写入、JSON Schema 校验        ✅
│   └── ids.py            run_id 与各产物 id 生成                      ✅
├── stages/
│   ├── base.py           StageContext / GateResult / Check   ✅
│   ├── stubs.py          空阶段（离线/未实现阶段）           ✅
│   ├── literature.py     LIT：检索 + 自动抽取               ✅
│   ├── plan.py           PLAN：充分性评估 + 补充请求         ✅
│   ├── research_literature.py 研究模式 LIT，复用文献管线与预算账本 ✅
│   ├── research_plan.py       研究模式 PLAN，生成假设与计划       ✅
│   ├── research_experiment.py 研究模式 EXP，接入 Manager 与 Supervisor ✅
│   └── registry.py       选择 live / stub 阶段               ✅
└── capabilities/
    ├── search.py         OpenAlex / arXiv 检索               ✅
    ├── translate.py      中文 -> 英文（Google / MyMemory）    ✅
    ├── llm.py            OpenAI 兼容 LLM 客户端（可选）       ✅
    ├── query_planner.py  LLM/规则 生成检索计划                ✅
    ├── ranking.py        多查询结果合并后的二次排序            ✅
    ├── claim_extraction.py LLM 从摘要生成 claim               ✅
    ├── quality.py        证据质量分级（同行评审/预印本/撤稿）  ✅
    ├── sufficiency.py    PLAN 的证据充分性评估                 ✅
    ├── deep_read.py      全文抓取 + 方法/实验设计抽取          ✅
    └── skills.py         SKILL.md 加载与按阶段注入             ✅
└── research/
    ├── planner.py        文献综合、假设、实验设计与结果评估       ✅
    ├── manager.py        研究树、预算调度、协议状态与分支结论      ✅
    ├── protocol_management.py 硬规则、独立审稿、版本与变更审核    ✅
    ├── execution.py      Worker 执行、Evaluator 对接与结果核验      ✅
    ├── generated_worker.py / worker_agent.py 生成或登记式模型实现 ✅
    ├── supervisor_bridge.py 连接外部 SupervisorSystem Gateway    ✅
    ├── budget.py         LLM 费用账本与单次调用重试                ✅
    ├── policy.py         Planner 建议到假设状态迁移                 ✅
    ├── catalog.py / resources.py 数据、方法与指标执行能力          ✅
    └── report.py         总览、协议与运行产物索引                   ✅
```

`study` 入口由 `study_cli.py` 启动现有 `orchestrator.py`，依次调用三个研究阶段。`ExperimentManager` 负责候选和协议状态，`ProtocolManagement` 审核 Charter、评价和实验草案，`SupervisorAdapter` 与外部 SupervisorSystem 执行和核验实验。

测试在 `../tests/`：

```text
tests/
├── test_init.py            task -> run 目录 -> state.json
├── test_state_machine.py   happy path / 失败重试 / resume / gate
├── test_ids.py             各产物 ID 生成与校验
├── test_schema_validation.py  schema 通过/失败、JSONL 行号、条件约束
├── test_search.py          OpenAlex/arXiv 解析、去重、LIT 落盘
├── test_translate.py       翻译 provider、回退、检索集成
├── test_query_planner.py   查询计划、多查询、per-source 调用
├── test_ranking.py         标题/摘要覆盖度排序
├── test_claim_extraction.py LLM claim、数字校验、失败回退
├── test_quality.py          同行评审/预印本/撤稿分级
├── test_sufficiency.py      证据数量/覆盖/质量阈值
├── test_plan.py             PLAN 请求、风险/默认值、编排回退
├── test_lit_supplement.py   定向阅读追加证据与预算约束
├── test_deep_read.py        全文抓取、章节切分、方法/实验设计抽取
├── test_plan_loop_e2e.py    LIT→PLAN→补充去重/深读→重评估→有限退出
└── test_skills.py           SKILL.md 加载、阶段映射、提示注入
```

## 2. 怎么跑

### 方式 A：从 `src/` 运行（零安装）

```bash
cd src
py -m scientist_core search --query "graph neural networks for node classification" --limit 5
py -m scientist_core init --task ../configs/example_task.yaml --runs-root ../runs
py -m scientist_core run --verbose --run ../runs/<run_id>
py -m scientist_core validate --run ../runs/<run_id>
py -m scientist_core inspect ../runs/<run_id>
py -m scientist_core resume --run ../runs/<run_id>   # 仅在 WAITING_HUMAN 时
```

`run` 默认会让 LIT 联网检索；加 `--offline` 则全部使用空阶段，只验证状态机。

### 方式 B：安装为可编辑包（任意目录可用）

在 `ai_scientist/` 目录下：

```bash
py -m pip install -e .
py -m scientist_core init --task configs/example_task.yaml --runs-root runs
```

安装后编辑器（Pylance/Pyright）也能解析 `import scientist_core`，不会再报 missing。
`pyproject.toml` 已按 src-layout 配置，只打包 `src/scientist_core`。

测试在项目根目录 `ai_scientist/` 下：

```bash
py -m unittest discover -s tests -t .
```

## 3. 阶段接口（唯一的内部耦合点）

```python
class Stage(Protocol):
    name: str
    reads: tuple[str, ...]      # 相对 run 目录
    writes: tuple[str, ...]
    def run(self, ctx: StageContext) -> GateResult: ...
```

`StageContext` 只提供 `run_dir`、`task`、`state` 快照，以及 `read_json/read_jsonl` 辅助方法。
**不提供跨阶段的内存对象**：上游结论必须落盘，下游按 `reads` 读取。

`GateResult` 只携带 checks、artifacts、issue_ids；`verdict` 由编排层
`derive_verdict()` 计算并写入 `gates/<stage>.json`。模块不得直接写 gate 文件。

### 3.1 校验与 ID

- **task**：`load_task()` 读取 YAML 后立即按 `schemas/task.schema.json` 校验；
- **单个对象**：`validate_artifact(name, data)`；
- **文件**：`validate_json()` / `validate_jsonl()` / `validate_file()`；
- **整个 run**：`orchestrator.validate_artifacts(run_dir)`，CLI 对应 `validate --run`；
- **ID**：`next_evidence_id / next_issue_id / next_claim_id / next_proposal_id / next_memory_id / next_cell_id`，
  参数可以是 ID 字符串或含 id 字段的 dict 行；
- **检索**：`capabilities/search.py` 提供 `search_openalex` / `search_arxiv` / `search_all`；
  `LiteratureStage` 产出 `candidates.jsonl` 与临时 `evidence.jsonl`；
- **翻译**：`capabilities/translate.py` 在检索前把中文问题翻成英文（默认 Google → MyMemory 回退）；
  `queries.json` 记录 `query_en` 与 `translation`，可用 `--translator none` 或
  `SCIENTIST_TRANSLATOR=none` 关闭；
- **查询计划**：`capabilities/query_planner.py` 把问题整理成关键词/子问题/各源查询式；
  配置 `SCIENTIST_LLM_BASE_URL` + `SCIENTIST_LLM_MODEL` 时用 LLM，否则回退规则；
  结果写入 `literature/query_plan.json`。Ling 这类思考模型由 planner 以
  `enable_thinking=false` 调用，`SCIENTIST_LLM_MAX_TOKENS` 控制输出长度；
- **多查询 + 排序**：每个源跑 2–4 组查询，按 DOI/标题合并去重；
  `capabilities/ranking.py` 用关键词的 IDF 加权覆盖度重排，`candidates.jsonl` 带 `relevance`；
- **claim 与质量**：`capabilities/claim_extraction.py` 用 LLM 从摘要生成一句 claim，
  `quote` 仍保留完整摘要（数字必须能在摘要中找到，否则回退首句）；
  `capabilities/quality.py` 按同行评审/预印本/撤稿分级，DOI+摘要不再自动等于 high；
- **PLAN 充分性**：`capabilities/sufficiency.py` 区分 `search_sufficient`（数量/覆盖/质量）
  与 `decision_ready`（支持/反驳 + baseline/method/data/metric 覆盖）；不足时先定向补充，
  检索够但决策维度不够时请求深度阅读；仍不足则风险/默认值，完全没有支持证据则 FAIL 等人工；
- **深度阅读**：`capabilities/deep_read.py` 抓取 arXiv HTML / PDF 或 OA PDF，
  抽取 methods / baselines / datasets / metrics / experimental_design / useful_methods / limitations；
  仅 `status=ok` 算完成，`partial/unavailable` 显式保留并继续尝试其他候选；
  `max_deep_reads` 控制篇数、`max_deep_read_rounds` 控制轮次；
- **技能加载**：`capabilities/skills.py` 读取 `skills/<name>/SKILL.md` 的 frontmatter 与正文；
  LIT 的 query planner / claim extraction 注入 `literature-review`，深度阅读注入 `experiment-design`；
  `scientist_core skills list|show` 可直接查看。

schema 目录默认取项目根的 `schemas/`；非 editable 安装可用环境变量
`SCIENTIST_SCHEMAS` 指向它。`jsonschema` 已是运行时依赖。

## 4. 实现顺序（每步都能单独验收）

下表描述通用六阶段编排器，不代表 `study` 研究主线的完成状态。研究模式的 Planner、协议审核、实验 Manager 和 Supervisor 适配位于 `research/`，入口位于 `study_cli.py` 与 `stages/research_*.py`。

| 步骤 | 交付 | 状态 |
|---|---|---|
| 1 | 状态机 + `state.json` + `init/run/resume/inspect` | ✅ 已实现 |
| 2 | 完整 schema 校验（jsonschema）+ 各 id 生成 | ✅ 已实现 |
| 3 | `LIT` + 检索源 | ✅ OpenAlex + arXiv（仅检索；交叉核对待补） |
| 4 | `PLAN` 充分性 + 定向阅读 + 深度阅读 | ✅（方案生成/预注册仍是占位） |
| 5 | `EXP` + 沙箱 | 未开始 |
| 6 | `DIAG` + 统计 | 未开始 |
| 7 | `WRITE` + claim 绑定 | 未开始 |
| 8 | `EVOLVE` + 回归脚本 | 未开始 |
| 9 | `MEM` + 检索 | 未开始 |
| 10 | skills 加载器 | ✅ 基础版：LIT/PLAN 的 LLM 调用已注入 |

## 5. 测试策略

- **契约测试**：产物对照 `schemas/` 校验；坏输入报错而不是写半成品。
- **门禁测试**：为每个门禁 ID 构造「应 FAIL」样例，防止门禁形同虚设。
- **确定性测试**：`DIAG` 同一输入输出稳定；`EXP` 种子可复现。
- **状态机测试**：当前已覆盖 happy path、连续失败进人工、resume、WARN 不阻塞。
- **schema 测试**：七个 schema 的合法/非法样例、JSONL 行号、条件约束。
- **ID 测试**：各前缀的递增、补零、非法值忽略。
- **技能测试**：每个 `SKILL.md` 有 `name`/`description`，门禁 ID 在 `docs/` 中存在。
- **端到端**：用 `evals/tasks/` 里最小的任务跑通全链路（离线、零付费）。

## 6. 不做什么

- 不做 Web UI / 桌面端 / 服务化；
- 不做多 agent 协作与辩论；
- 不做在线学习 / 参数微调；记忆只做文件级检索，不做向量库服务；
- 不做插件、MCP、远程集群；
- 不在代码里内嵌具体论文的结论。
