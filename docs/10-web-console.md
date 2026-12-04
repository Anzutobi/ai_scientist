# 10 · 本地 Web 控制台

## 1. 定位

给当前流水线加一个**只在本机运行**的观察面板，不改变阶段契约：

- 看：run 列表、阶段门禁、checks、历史、任务预算、`experiment/` 产物；
- 做：从 `configs/` / `evals/tasks/` 模板或粘贴 YAML 创建 run，后台运行、resume、校验产物；
- 不：远程访问、用户系统、在线编辑已冻结产物、在浏览器里执行任意 shell。

后端只依赖 Python 标准库；前端是原生 HTML/CSS/JS，没有构建步骤。

---

## 2. 启动

```powershell
# 在 ai_scientist/ 下
py -m scientist_core serve --runs-root runs --port 8800 --open
```

或者在 `src/` 下：

```powershell
py -m scientist_core serve --runs-root ../runs --port 8800
```

默认监听 `127.0.0.1`。`--open` 会打开默认浏览器。

关闭请求日志（默认安静）：不设置 `SCIENTIST_WEB_LOG` 即可；
需要排查 HTTP 问题时可设置 `SCIENTIST_WEB_LOG=1`。
非 editable 安装时可用 `SCIENTIST_PROJECT_ROOT` 指向 `ai_scientist/`，
控制台会从该目录读取 `configs/` 与 `evals/tasks/` 模板。

---

## 3. 页面

| 区域 | 内容 |
|---|---|
| 左侧 | run 列表（悬停显示删除）、搜索、状态点、7 个阶段门禁迷你条、当前 PLAN/EXP/DIAG/WRITE/LLM 后端 |
| 顶部 | 问题、run_id、task_id、状态、stage；刷新 / 校验 / 运行 / 人审后继续 |
| 概览 | 阶段 stepper、门禁 verdict、每条 check、历史时间线、当前后台任务 |
| 分析 | DIAG 产物：主检验（效应量/CI/p）、坏例/好例表、因子与反馈、问题表、report.md |
| 文件 | run 目录树 + 文本查看器（JSON/JSONL/YAML/Markdown/日志），支持复制和下载 |
| 任务 | task.yaml 的问题、背景、预算使用量、原始 YAML |
| 日志 | 本次后台任务的阶段事件、补充检索、深度阅读、中止/错误；以及 state 历史 |
| 设置 | 左下角「配置」打开：切换 PLAN/EXP/DIAG/WRITE 后端，编辑 LLM/OpenCode 参数；保存后立即生效 |

“离线”勾选后，运行使用 `build_registry(live=False)`，只跑空阶段，用于验证状态机；
不勾选时使用正常阶段，LIT 会联网检索，PLAN/EXP 是否调用 LLM/opencode 由环境变量决定。

---

## 4. API

所有接口以 `/api` 开头，返回 JSON。

| 方法 | 路径 | 作用 |
|---|---|---|
| GET | `/api/config` | runs 根目录、PLAN/EXP 后端、LLM 是否配置、opencode 设置 |
| GET | `/api/runs` | run 列表与门禁摘要 |
| POST | `/api/runs` | `{task_path}` 或 `{task_yaml}` 创建 run |
| GET | `/api/runs/{id}` | state、task、gates、文件树、后台任务、metrics、analysis（issues/cases/factors/stats/report） |
| DELETE | `/api/runs/{id}` | 删除一个 run 目录；运行中的 job 返回 409 |
| GET | `/api/settings` | 可编辑环境变量白名单、当前值、secret 是否已设置 |
| POST | `/api/settings` | `{settings: {...}}`，只接受白名单键；保存到 `configs/runtime.local.json` |
| GET | `/api/runs/{id}/file?path=...` | 读取 run 内文本文件；`&download=1` 下载 |
| POST | `/api/runs/{id}/run` | `{offline, max_steps}`，后台推进状态机 |
| POST | `/api/runs/{id}/resume` | 人审后继续，然后后台推进 |
| POST | `/api/runs/{id}/validate` | 调 `orchestrator.validate_artifacts` |
| GET | `/api/tasks` | `configs/` 与 `evals/tasks/` 下的任务模板 |
| GET | `/api/skills` | 已加载技能与 SKILL.md 正文 |

后台任务保存在服务进程内，刷新页面不会丢；重启服务后只保留已经落盘的
`state.json` / `gates/` / 产物，不会恢复旧的日志列表。

---

## 5. 安全边界

- **只绑定本机**：默认 `127.0.0.1`；改成 `0.0.0.0` 前请自己加认证/防火墙。
- **文件路径限制**：所有 `path` 先拒绝 `..`，再 `resolve()` 后检查必须位于该 run 目录内；
  任务模板路径必须位于项目目录内。
- **不自动批准 opencode**：Web 端不会传 `--auto`，仍由 `SCIENTIST_OPENCODE_AUTO` 控制。
- **不改冻结文件**：控制台不直接写 `plan/`、`gates/`、`task.yaml`；运行/恢复都走既有的
  `orchestrator` 和阶段实现。
- **不执行任意命令**：没有“在浏览器里输入 shell”的入口。
- **请求体上限**：JSON 4 MB；文本预览 2 MB；下载 32 MB。
- **设置白名单**：前端只能改 `SCIENTIST_*` 中预先列出的键，不能写任意环境变量；
  `SCIENTIST_LLM_API_KEY` 只写不读，界面只显示「已设置/未设置」。
- **设置落盘**：保存到 `configs/runtime.local.json`（已 gitignore，仅本机）；文件中的
  值在服务启动时覆盖同名环境变量。API key 会以明文保存在该文件，介意的话改用
  `SCIENTIST_LLM_API_KEY_FILE` 指向单独的 key 文件。
- **删除 run**：只允许删除 `runs_root` 下的 run 目录；运行中的 job 会返回 409，
  路径穿越和任意目录删除都会被拒绝。

---

## 6. 与 CLI 的关系

Web 控制台和 CLI 共用同一套模块：

```text
浏览器
  │  /api/runs/.../run
  ▼
web/server.py
  │  build_registry(live=...)
  ▼
orchestrator.run(...)  ──►  stages/  ──►  runs/<id>/
```

所以门禁、history、schema 校验、临时 PLAN/EXP 适配器的行为完全一致；
Web 只多了一层“观察 + 触发”。

---

## 7. 测试

```bash
py -m unittest tests.test_web -v
```

覆盖：

- 静态页、`/api/config`、空 run 列表；
- 粘贴 YAML 创建 run、列表/详情、读取 `state.json`；
- `..` 路径穿越被拒绝，项目外任务路径被拒绝；
- 非法 task 不创建目录；
- 离线运行到 `DONE`、7 个 gate、产物校验、DONE 后再次 run 返回 409；
- `/api/runs/{id}` 的 `analysis` 载荷：stats/issues/cases/factors/report 与计数；
  没有 `analysis/` 时 `available=false`，不报错；
- `GET/POST /api/settings`：后端切换、数值校验、secret 不回显、非法键 400；
- `DELETE /api/runs/{id}`：正常删除、运行中 409、删除后 404。

---

## 8. 已知限制

- 没有登录/多用户，适合本机单人使用；
- 用轮询（1.8s）而不是 SSE/WebSocket，长任务期间会有轻微延迟；
- 文件查看器只做文本预览，不渲染 Markdown/PDF；
- 运行线程在服务进程内，服务退出会中断当前运行；已落盘的 `state.json` 可以用 CLI 或重启后的控制台继续；
- 不提供取消正在运行的阶段；需要中止时先停服务进程，或等当前阶段结束。
