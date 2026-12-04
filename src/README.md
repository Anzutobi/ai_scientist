# src/ —— 代码与实现顺序

**第 1–4 步已实现**：状态机、JSON Schema 校验/ID、LIT 检索、PLAN 充分性/补充/深读。
PLAN / EXP 另有**可删除的临时适配器**（LLM 协议、opencode 执行），正式实现由其他人替换。

规范在 `../docs/`，方法在 `../skills/`，产物契约在 `../schemas/`；这里只放代码。

## 1. 当前结构

```text
src/scientist_core/
├── __init__.py
├── __main__.py           python -m scientist_core
├── cli.py                init / run / resume / inspect / validate / serve ✅
├── orchestrator.py       状态机、gate 落盘、history、产物校验          ✅
├── web/                  本地 Web 控制台                              ✅
│   ├── server.py         列表/详情/文件/创建/运行/resume/校验 API
│   └── static/           index.html / style.css / app.js（无构建）
├── contracts/
│   ├── loader.py         YAML/JSON、原子写入、JSON Schema 校验        ✅
│   └── ids.py            run_id 与各产物 id 生成                      ✅
├── stages/
│   ├── base.py           StageContext / GateResult / Check   ✅
│   ├── stubs.py          空阶段（离线/未实现阶段）           ✅
│   ├── literature.py     LIT：检索 + 自动抽取               ✅
│   ├── plan.py           PLAN：充分性评估 + 补充请求         ✅
│   ├── temp_llm_plan.py  临时 PLAN：LLM 生成可校验协议        ⚠️ 可删除
│   ├── temp_opencode_exp.py 临时 EXP：opencode 执行 + 校验    ⚠️ 可删除
│   └── registry.py       按环境变量选择 live / 临时 / stub   ✅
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
    ├── skills.py         SKILL.md 加载与按阶段注入             ✅
    └── （规划：sandbox / files / memory / stats）
```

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
├── test_temp_adapters.py    临时 LLM/opencode 适配器与后端开关
├── test_web.py              Web API、静态页、创建/运行/校验、路径边界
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
py -m scientist_core serve --runs-root ../runs --port 8800 --open
```

`run` 默认会让 LIT 联网检索；加 `--offline` 则全部使用空阶段，只验证状态机。
Web 控制台默认只监听 `127.0.0.1`，见 [../docs/10-web-console.md](../docs/10-web-console.md)。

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

### 3.2 临时 PLAN / EXP 适配器（可删除）

正式 PLAN / EXP 由其他人实现；在这之前用环境变量临时接通，默认行为不变：

```powershell
$env:SCIENTIST_PLAN_BACKEND = "rules"      # rules（默认）| llm | stub
$env:SCIENTIST_EXP_BACKEND  = "stub"       # stub（默认）| opencode
```

| 后端 | 实现 | 行为 |
|---|---|---|
| `PLAN=rules` | `PlanStage` | 只做充分性/补充/深读，方案仍是占位 |
| `PLAN=llm` | `LLMPlanStage` | 先跑 `PlanStage`；只有 `search_sufficient` 且 `decision_ready`、没有待处理阅读请求时，才让 LLM 生成 `protocol.json` |
| `PLAN=stub` | `StubStage` | 空实现 |
| `EXP=stub` | `StubStage` | 空实现 |
| `EXP=opencode` | `OpencodeExpStage` | 校验 `plan.sha1` 后启动 `opencode run`，只校验产物，不替 DIAG 下结论 |

`LLMPlanStage` 的硬约束：

- 协议必须通过 `schemas/plan.schema.json`；
- `baseline.evidence_refs` 不能为空，且所有 `evidence_refs` 必须存在于 `literature/evidence.jsonl`；
- 任一步失败只加 `PLAN-LLM` warn，保留 `PlanStage` 的占位产物，不进入 EXP。

`OpencodeExpStage` 的硬约束：

- `plan/plan.sha1` 与 `plan/protocol.json` 不一致时**不启动**；
- 默认不加 `--auto`；只有 `SCIENTIST_OPENCODE_AUTO=true` 才自动批准；
- 只接受写在 `experiment/` 下的产物：`manifest.json`（过 `run` schema）、`raw/*.jsonl`（至少含 `cell_id`/`seed`）、`env.lock`；
- `manifest.protocol_sha1` 必须与冻结协议一致；
- 执行前后对 `task.yaml`、`plan/protocol.json`、`plan/plan.sha1` 做哈希比对，被改动即 `EXP-FROZEN` 失败；
- opencode 的 stdout/stderr 存到 `experiment/agent_trace.json`。

可调环境变量：`SCIENTIST_OPENCODE_BIN`（默认 `opencode`）、
`SCIENTIST_OPENCODE_AGENT`（默认 `general`）、`SCIENTIST_OPENCODE_MODEL`（默认不传，使用 opencode 当前模型）、
`SCIENTIST_OPENCODE_TIMEOUT`（默认 1800 秒）、`SCIENTIST_OPENCODE_AUTO`（默认关闭）。
PLAN 的协议输出预算用 `SCIENTIST_LLM_PLAN_MAX_TOKENS`（默认 4096）；太小会截断 JSON。

**建议始终显式指定受限 agent**：`SCIENTIST_OPENCODE_AGENT=scientist-exp`、
`SCIENTIST_OPENCODE_MODEL=scientist-remote/chat`。该 agent 只允许写 `experiment/`、
只允许运行 `py experiment/*`，见本机全局 `~/.config/opencode/opencode.jsonc`
（或试点的 `evals/exp_pilot/opencode.json`）。默认 `general` 权限更宽，仅用于调试。
受控试点的完整流程见 `evals/exp_pilot/README.md`。

**DIAG 交接边界**：EXP 结束后 `experiment/` 只读；DIAG 只读 `manifest.json`、
`raw/*.jsonl`、`logs/`、`env.lock`、`deviations.md` 与 `agent_trace.json`，
不得要求 agent 改 `gates/`、`task.yaml` 或 `plan/`。

**DIAG 输出四层口径**（详见 `docs/04-error-analysis.md` §1.1）：
问题 `issues.jsonl`（哪里有问题）→ 案例 `cases.jsonl`（坏例/好例证据）→
因子 `factors.jsonl`（为什么，含 `falsification`）→ 反馈 `factor.feedback`
（改什么、怎么验证）。反馈只能 `proposed`/`no_action`，人工确认记录在
`analysis/confirmations.md`；未经确认不得改协议或代码。

**EXP 受控试点**：`evals/exp_pilot/` 提供一个小协议、固定脚本、专用
`scientist-exp` agent 和 CPU-only 的 Ling 启动脚本。**2026-12-02 用 DeepSeek
`deepseek-flash` 跑通，3/3 PASS（约 10s/次）**：agent 执行固定脚本、写出
raw/manifest/env.lock，未越界写入，wrapper fallback 未触发。本地 Ling 在 CPU
上处理 OpenCode 上下文过慢，只作为离线备选。试验记录见该目录 README。

远程 OpenAI 兼容 API 已接好：`capabilities/llm.py` 读取
`SCIENTIST_LLM_BASE_URL / SCIENTIST_LLM_MODEL / SCIENTIST_LLM_API_KEY`；
也可以用 `SCIENTIST_LLM_API_KEY_FILE` 指向本地 key 文件。
`evals/exp_pilot/opencode.json` 定义了 `scientist-remote/chat`（DeepSeek，
baseURL/modelID 写死，key 走环境变量）。EXP 适配器默认传 `--standalone`
（后台共享服务不继承 shell 环境变量会导致 401），prompt 走 `--file` 附件
（npm 的 `opencode.CMD` shim 经过 cmd.exe 会破坏多行参数）。

### 3.3 本地 Web 控制台

`web/server.py` 用标准库 `ThreadingHTTPServer` 提供 API，`web/static/` 是无构建的原生页面：

```powershell
py -m scientist_core serve --runs-root ../runs --port 8800 --open
```

- 只读：run 列表、详情、gates、history、文件树、文本文件、技能、配置；
- 「分析」页展示 DIAG 产物：主检验（效应量/CI/p）、坏例/好例、因子与反馈、问题与 `report.md`；
- 「配置」弹窗可直接切换 PLAN/EXP/DIAG 后端、填写 LLM/OpenCode 参数，保存到
  `configs/runtime.local.json`（gitignore），下一次运行生效；
- run 列表悬停可删除记录（运行中的 job 返回 409）；
- 写操作都走既有模块：创建 run → `orchestrator.create_run`，运行/恢复 → 后台线程调
  `orchestrator.run`，校验 → `orchestrator.validate_artifacts`；
- 所有文件路径限制在该 run 目录内，任务模板限制在项目目录内；
- 默认只监听 `127.0.0.1`，不传 `--auto`，不做远程多用户；
- 详细页面、API 与安全边界见 [../docs/10-web-console.md](../docs/10-web-console.md)。

## 4. 实现顺序（每步都能单独验收）

| 步骤 | 交付 | 状态 |
|---|---|---|
| 1 | 状态机 + `state.json` + `init/run/resume/inspect` | ✅ 已实现 |
| 2 | 完整 schema 校验（jsonschema）+ 各 id 生成 | ✅ 已实现 |
| 3 | `LIT` + 检索源 | ✅ OpenAlex + arXiv（仅检索；交叉核对待补） |
| 4 | `PLAN` 充分性 + 定向阅读 + 深度阅读 | ✅（正式方案生成待做；临时 LLM 协议见 §3.2） |
| 5 | `EXP` + 沙箱 | 未开始（临时 opencode 骨架见 §3.2） |
| 6 | `DIAG` + 统计 | ✅ 基础版：确定性统计（配对 t / 符号检验回退 / Holm-BH）、坏例/好例、因子与反馈、可选 LLM 叙述；`SCIENTIST_DIAG_BACKEND=rules`（默认）/`stub` |
| 7 | `WRITE` + claim 绑定 | ✅ 基础版：LaTeX/Markdown、claims、booktabs 表格、matplotlib 图、可选受约束 LLM 润色；`SCIENTIST_WRITE_BACKEND=rules`（默认）/`stub` |
| 8 | `EVOLVE` + 回归脚本 | 未开始 |
| 9 | `MEM` + 检索 | 未开始 |
| 10 | skills 加载器 | ✅ 基础版：LIT/PLAN 的 LLM 调用已注入 |
| 11 | 本地 Web 控制台 | ✅ 观察/创建/运行/恢复/校验 + 「分析」页（cases/factors/feedback）；无远程认证 |

## 5. 测试策略

- **契约测试**：产物对照 `schemas/` 校验；坏输入报错而不是写半成品。
- **门禁测试**：为每个门禁 ID 构造「应 FAIL」样例，防止门禁形同虚设。
- **确定性测试**：`DIAG` 同一输入输出稳定；`EXP` 种子可复现。
- **状态机测试**：当前已覆盖 happy path、连续失败进人工、resume、WARN 不阻塞。
- **schema 测试**：七个 schema 的合法/非法样例、JSONL 行号、条件约束。
- **ID 测试**：各前缀的递增、补零、非法值忽略。
- **技能测试**：每个 `SKILL.md` 有 `name`/`description`，门禁 ID 在 `docs/` 中存在。
- **临时适配器测试**：假 LLM 的坏协议/未知 `evidence_refs` 回退；假 runner 缺 raw/manifest、协议不匹配、改动冻结文件均失败。
- **端到端**：用 `evals/tasks/` 里最小的任务跑通全链路（离线、零付费）。

## 6. 不做什么

- 不做 Web UI / 桌面端 / 服务化；
- 不做多 agent 协作与辩论；
- 不做在线学习 / 参数微调；记忆只做文件级检索，不做向量库服务；
- 不做插件、MCP、远程集群；
- 不在代码里内嵌具体论文的结论。
