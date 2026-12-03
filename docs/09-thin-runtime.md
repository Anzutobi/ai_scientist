# 09 · 什么是「薄运行时」，OpenScience 怎么做的

## 1. 一句话

**薄运行时 = 只保留「必须存在」的部分：一个会话/工具循环、一份稳定的对外契约、一套模型之外的事实状态；
其余能力按需加载、可插拔、可移除。**

它衡量的是**每轮对话的固定开销**（强制步骤、常驻上下文、重复初始化），不是代码行数——
一个可靠的 Python kernel 可以很大，只要它不在被用到之前占用 prompt、也不强制模型走某个流程。

---

## 2. 六条判据（OpenScience 设计文档原文的归纳）

出自 `docs/notes/scientific-harness-design.md` 的 "What thin means"：

| 判据 | 含义 | 违反时的典型症状 |
|---|---|---|
| 一个 lead 能自然完成普通请求 | 不强制 planner/checker/critic 序列、不强制每个回答都过 verifier | 简单任务也要开三次会，成本翻倍 |
| 上下文按需 | 短通用指导 + 按需 skill；完整日志用引用代替 | 一次塞 5 万字日志，模型反而看不到重点 |
| 能力与投入分离 | 便宜配置仍保留科学工具，难任务靠预算加码 | 为了省钱把工具删了，任务直接做不了 |
| 状态事实化、模型外持有 | session/job/tool/artifact 记录是权威；handoff 只是摘要 | 模型说「已经跑过了」，但找不到任何记录 |
| 执行反馈可行动 | 区分参数错、缺包、拒绝访问、工具失败、科学负结果 | 一律报「出错了」，模型只能瞎猜 |
| 组件靠测量赢得位置 | 一次只加一个改动，测完再决定留不留 | 加了反思/辩论模块，说不清提升了什么 |

---

## 3. OpenScience 的具体落点

### 3.1 一条循环，多客户端

`ARCHITECTURE.md` 的 "The shape of the system" 写明：工作台、TypeScript SDK、Python 客户端、CLI、
Harbor 基准适配器，全部走**同一个 session/tool loop**：

```text
Workbench / TS client / Python client
        │ HTTP commands + SSE observations
   Public runtime protocol（admission / decisions / cancellation）
        │
   Research session + tool loop
        │
   Files / Results / compute jobs / plugins / MCP
```

对应代码位置：

- `backend/cli/src/session` —— 消息循环、工具分发、压缩、provenance；
- `backend/cli/src/runtime/runs.ts` —— 模型执行前先记 receipt，跨进程串行化 admission；
- `backend/cli/src/runtime/decisions.ts` —— 记录权限/追问的继续决策；
- `tooling/sdk/js`、`tooling/sdk/python` —— 由服务端契约生成的客户端；
- `tooling/harbor` —— 只保留「已安装 agent 的边界 + trajectory 转换」，任务与评分仍在 Harbor。

**薄在哪**：换客户端（浏览器 / CLI / 基准）不需要复制一遍 agent 逻辑；domain logic 在 HTTP 路由之下。

### 3.2 headless 构建不是分叉

`openscience serve` 复用同一个 Research loop，只是不打开工作台；
`--headless` 源码构建只是不嵌入 UI，**不复制循环**。UI 与运行时解耦，运行时才能被嵌入 notebook / 服务 / 基准。

### 3.3 Prompt 只留一个共享槽位

`ARCHITECTURE.md` 的 "Prompt architecture"：

- 每个模型族一个 header（`anthropic.txt` / `gpt.txt` / `gemini.txt` …），
  但每个 header 里只有一个 `{{SCIENCE}}` 槽，从 `agent/prompt/science.txt` 填；
- 于是「科学部分」在所有模型族之间**逐字一致**，换模型不会悄悄换掉科研指令；
- 域知识不放 header，放 `skills/`，按需加载（progressive disclosure）。

**薄在哪**：常驻 prompt 短，领域知识在用到时才进入上下文。

### 3.4 没有强制的「计划-批判-复核」

设计文档的原话：

> No mandatory planner/checker/critic sequence, contract file, artifact ceremony, or verifier gate for every answer.

以及：

> Keep Python/R, files, shell, scientific connectors, warm kernels, immutable Results, and recoverable compute jobs.
> Do not rewrite the existing model loop ... just to resemble a small coding agent.

**薄在哪**：不把「多角色开会」当默认；困难任务靠预算、按需子 agent、工具能力解决，而不是靠加流程。

### 3.5 能力注册表与单一入口

- 科学能力注册表是「truthful 54-entry inventory」；
- `scientific_capability` 一个工具就管完 doctor/setup/plan/start/status/wait/logs/artifacts/verify/cancel/retry/release，
  模型不需要再选第二个 compute 工具；
- 计算任务的并发是 **admission limit**：超限直接可见地失败，而不是排队等到天荒地老。

**薄在哪**：减少「模型必须先学会怎么选工具」这一层元决策。

### 3.6 基准与评估只做适配

`docs/notes/scientific-harness-design.md` 的评估协议强调：

- 冻结身份（任务集、镜像、模型、工具、预算、重试规则）；
- 原生 task/grader 不动，适配层只做边界转换；
- 比较「同等工具」与「完整产品」要分开；
- 质量 vs 成本/时间画 frontier，小差异不宣称优势；
- 「A component earns its place through measurement」。

**薄在哪**：不为跑分往循环里塞分支；用测量决定组件去留。

---

## 4. 本框架如何对应

| 薄运行时判据 | 本框架的对应 | 差异 |
|---|---|---|
| 一条循环，多客户端 | 单进程 CLI + 文件契约；模块可被脚本单独调用 | 没有 HTTP/SDK 层（毕设不需要） |
| headless 不分叉 | 阶段可单独 `run --stage`，编排层不掺科研逻辑 | 同上 |
| Prompt 只留共享槽位 | 全部阶段按需加载 skill，只注入契约与输入路径 | 没有多模型族 header |
| 无强制多角色 | 六阶段是**任务级**流水线，不是每步都开评审会；门禁是文件检查 | 阶段之间确实串行（代价换可复核） |
| 状态模型外持有 | `state.json` / gate / manifest / raw 是唯一事实来源 | 无数据库，文件即状态 |
| 反馈可行动 | `issues.jsonl` 的 `root_cause + retryable + learnable + scientific_outcome + action + needs_rerun`；`cases.jsonl` 的坏例/好例；`factors.jsonl` 的 factor/feedback | 使用统一、可机器核验的问题—案例—因子—反馈四层口径 |
| 组件靠测量 | `EVOLVE` 的 A/B + 留出集 + 回滚 | 回归集规模小（3–5 个任务） |

**一句话**：本框架把「薄」用在**编排层与 prompt**（阶段少、规则硬、上下文按需），
把「厚」留给**可复核的产物**（raw、manifest、gate、claims）——这与 OpenScience 的取舍是同向的。

---

## 5. 常见误解

| 误解 | 纠正 |
|---|---|
| 薄 = 代码少 | 薄 = 固定开销小；可靠 kernel 可以很大 |
| 薄 = 能力弱 | 能力与投入分离：便宜配置也保留工具 |
| 薄 = 不要流程 | 是不要**强制**流程；需要时按需升级 |
| 薄 = 不要评估 | 恰恰相反，薄运行时更依赖测量来决定组件去留 |
| 薄 = 单 agent 一定更好 | 这是一个待验证假设；OpenScience 保留按需委派 |
