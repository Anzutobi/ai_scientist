# 10 · 本地 Web 控制台

## 1. 定位

给当前研究流水线提供一个只在本机运行的观察与人工确认面板，不改变阶段契约：

- 看：run 列表、阶段门禁、checks、历史、研究树、任务预算、`paper/` 与 `analysis/` 产物；
- 做：从 `configs/` 模板或粘贴 `task.yaml` 创建 run（可选研究模式和本地数据快照），后台运行、人工确认后恢复、产物校验；
- 不：远程访问、登录/多用户、在浏览器里执行任意 shell、直接编辑冻结产物。

后端只依赖 Python 标准库；前端是原生 HTML/CSS/JS，没有构建步骤。

## 2. 启动

```powershell
# 在 ai_scientist/ 下
py -m scientist_core serve --runs-root runs --port 8800 --open
```

默认监听 `127.0.0.1`。可选参数：

- `--host`：默认 `127.0.0.1`
- `--port`：默认 `8800`
- `--open`：启动后打开默认浏览器

运行设置写入 `configs/runtime.local.json`（已 gitignore），前端可修改的只有 `SCIENTIST_*` 白名单键。

## 3. 页面

| 区域 | 内容 |
|---|---|
| 左侧 | run 列表、搜索、状态点、阶段门禁迷你条、workflow/LLM 状态 |
| 顶部 | 问题、run_id、task_id、状态、stage；刷新 / 校验 / 运行 / 人工确认 |
| 概览 | 需要人工确认卡片、阶段 stepper、门禁 verdict、每个 check、历史时间线、当前后台任务 |
| 分析 | DIAG 产物：主检验（效应量/CI/p）、坏例/好例表、因子与反馈、问题表、report.md |
| 文件 | run 目录树 + 文本查看器，支持复制和下载 |
| 任务 | task.yaml 的问题、背景、预算使用量、原始 YAML |
| 日志 | 本次后台任务的阶段事件、补充检索、深度阅读、中止/错误，以及 state 历史 |
| 设置 | 编辑 LLM base URL、model、API key、超时、max tokens、价格等；保存后立即生效 |

## 4. 需要人工确认时需要输入什么

当 `state.json` 的 `status == WAITING_HUMAN` 时，概览页顶部会显示「需要人工确认」卡片，点击按钮打开对应表单。接口 `GET /api/runs/{id}` 返回 `human_review`：

```json
{
  "required": true,
  "type": "protocol_review",
  "title": "人工协议复核",
  "reason": "...",
  "checks": [{"id": "RESEARCH-DECISION", "ok": false, "detail": "..."}],
  "protocol_review": {
    "form_id": "...",
    "candidates": [{"hypothesis_id": "H1", "kind": "scientific", "questions": [...]}],
    "answers": {}
  }
}
```

前端按 `type` 渲染不同输入：

### 4.1 `protocol_review`：人工协议复核

- 对每个候选（如 `H1`）选择 **继续修订并复审** 或 **终止该候选**；
- 继续时，对表单中的每个问题（`issue_id`）填写文本意见；
  - 题目里会展示 `field`、问题说明、当前值和推荐值；
  - `required=true` 的问题必须填写；`required=false` 且有推荐值时可留空，留空自动采用推荐值；
  - 可以点击「采用推荐值」把推荐文本填入输入框。
- 提交 payload：

```json
{
  "protocol_answers": {
    "H1": {
      "decision": "continue",
      "fields": {
        "issue_id": {"value": "研究者的明确意见", "source": "user"}
      }
    }
  }
}
```

终止候选时 `decision` 为 `"stop"`，`fields` 可为空。科学协议的意见会写入 `scientific-feedback-vNNN.json`；实验协议的字段意见会由 `interpret_human_review` 转成补丁并重新审核。

### 4.2 `scientific_feedback`：PLAN 阶段科学协议意见

当 PLAN 因 `SCIENTIFIC_REVIEW` / `CAPABILITY_UNSUPPORTED` 暂停时，输入一段非空修订意见；前端会同时提交当前 `hypothesis_id` 与审核记录摘要 `record_sha256`。

### 4.3 `dataset_clarification`：数据源确认

输入 `y` 确认推荐数据源、`n` 放弃确定数据源，或输入明确的公开数据集名称、UCI/OpenML ID 或 URL。

### 4.4 `research_decision`：研究路线决定

根据待确认的 `proposed_action` 选择：

- `approve`：批准推荐路线；
- `stop`：停止当前研究。

### 4.5 `budget`：追加预算确认

输入需要追加的三项预算（至少一项大于 0）：

- `add_minutes`：墙钟分钟；
- `add_cost_usd`：API 费用 USD；
- `add_cells`：配对实验单元数量。

预算追加写入 `research/budget_amendments.json`，不修改冻结的 `task.yaml`。

### 4.6 `supervision_review`：Supervisor 阻断复核

确认复核原因后提交 `decision: "supervision-reviewed"`。

### 4.7 `generic`：其他人工处理

例如组件/Writer 暂时失败后等待恢复；点击继续即可，提交空 payload 后由 orchestrator 恢复。

## 5. API

| 方法 | 路径 | 作用 |
|---|---|---|
| GET | `/api/config` | runs 根目录、workflow、LLM 是否配置、model |
| GET | `/api/runs` | run 列表与门禁摘要（含 workflow / waiting_for_human） |
| POST | `/api/runs` | `{task_path}` 或 `{task_yaml}`；可选 `research: true`、`dataset_path: "datasets/..."` |
| GET | `/api/runs/{id}` | state、task、gates、文件树、job、metrics、research_tree、analysis、human_review |
| DELETE | `/api/runs/{id}` | 删除 run 目录；运行中返回 409 |
| GET | `/api/settings` | 可编辑环境变量白名单、当前值、secret 是否设置 |
| POST | `/api/settings` | `{settings: {...}}`，只接受白名单键 |
| GET | `/api/runs/{id}/file?path=...` | 读取 run 内文本文件；`&download=1` 下载 |
| POST | `/api/runs/{id}/run` | `{offline, max_steps}`，后台推进状态机 |
| POST | `/api/runs/{id}/resume` | 人工确认 payload（`protocol_answers` / `decision` / `dataset_answer` / `scientific_feedback` / `add_minutes` 等），校验后恢复并后台推进 |
| POST | `/api/runs/{id}/validate` | 调 `orchestrator.validate_artifacts` |
| GET | `/api/tasks` | `configs/` 与 `evals/tasks/` 任务模板 |
| GET | `/api/skills` | 已加载技能与 SKILL.md 正文 |

## 6. 安全边界

- **只绑定本机**：默认 `127.0.0.1`；改 `0.0.0.0` 请自行增加认证/防火墙；
- **文件路径限制**：所有 `path` 禁止 `..`，`resolve()` 后必须位于 run 目录内；任务/数据快照路径必须位于项目目录内；
- **不改冻结文件**：控制台不直接写 `plan/`、`gates/`、`task.yaml`；运行、恢复和人工输入都走既有 orchestrator / human_review / study_cli 校验路径；
- **不执行任意命令**：没有浏览器 shell 入口；
- **请求体上限**：JSON 4 MB；文本预览 2 MB；下载 32 MB；
- **设置白名单**：仅允许预定义的 `SCIENTIST_*` 键；`SCIENTIST_LLM_API_KEY` 只写不读；
- **删除 run**：只允许删除 `runs_root` 下的 run 目录；运行中返回 409。

## 7. 与 CLI 的关系

Web 控制台与 CLI 共用同一套模块：

```text
浏览器  → /api/runs/{id}/resume（携带人工确认 payload）
  → web/server.py
  → human_review / dataset_clarification / apply_user_research_decision / orchestrator.resume
  → orchestrator.run(research=workflow=="research") → stages → runs/<id>/
```

因此门禁、history、schema 校验、协议人工复核和预算修订行为与 CLI 一致。

## 8. 测试

```bash
py -m pytest tests/test_web.py -q
```

覆盖静态页、run 创建/详情/删除/校验、设置白名单与 secret 不回显、路径边界、离线运行，以及 `WAITING_HUMAN` 协议复核表单返回和 `protocol_answers` 提交恢复。
