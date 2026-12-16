# 数据集发现、下载与实验接入

在项目目录激活 Python 环境后运行 `python -m scientist_core study`。已有本地文件时使用 `python -m scientist_core study --data "D:\data\samples.tsv"`。在研究问题或背景中可以写「必须使用 UCI ID 17，不能使用 UCI ID 15。目标列为 Diagnosis」，也可以描述领域、模态和希望使用的数据。固定 URL、版本、成员或 SHA256 可进一步锁定来源。

## 调用链与契约

```mermaid
flowchart LR
    Task[用户原始任务] --> Rules[约束解析与原文校验]
    Rules --> Snapshot[plan/dataset_constraints.json]
    Rules --> Planner
    Planner --> Resolver
    Snapshot --> Resolver
    Providers --> Resolver
    Page[网页和文献线索] --> Resolver
    Catalog --> Resolver
    Resolver --> Resources
    Resources --> Audit[DA Worker 与 Supervisor]
    Audit --> Pilot
    Pilot --> Confirmation
```

- **原始约束**。PLAN 将 `task.question`、`background`、`constraints.dataset` 和 `dataset_input` 绑定到原始任务摘要。结构化规则由 `kind`、`value` 和原文 `evidence` 组成。确定性提取器核对标识、URL、版本、字段和摘要。已有的 ResearchChat 解析作用域与语义。复杂输入的模型答复无法核对时，Resolver 返回歧义。任务 YAML 可通过 `constraints.dataset` 传入 `kind` 和 `value`，例如 `exclude_identity` 和 `uci:15`。
- **候选证据**。UCI、OpenML、Hugging Face 和 Zenodo 分别提供身份、版本、文件和字段。候选保留相同的 `match_evidence` 和独立状态，弱名称匹配用于召回。共享别名可能对应多个数据集，Resolver 可用候选的目标字段等证据核对。各平台独立记录状态、耗时和限流。Brave 需要 API key 和任务明确允许可能收费的查询。
- **网页到下载**。HTML 解析器读取标题、描述、Dataset JSON-LD、文件名和 DOI 线索。候选文件仍要经过身份、许可证、探测与实际下载。页面可以通过 Dataset distribution 声明无扩展名的下载端点。多个文件保留清单，明确的文件名可用于消歧。依赖 JavaScript 的页面保持 `METADATA_ONLY`。通用页面目前只采纳同主机文件，官方 Provider 可使用登记的存储关系。
- **来源与许可**。用户 URL、本地输入、Catalog、Provider、Planner 和论文线索均带来源标记。用户只指定数据集身份时，仍按自动来源检查许可。自动来源要求可核验许可，用户明确提供来源时可记录 `LICENSE_UNVERIFIED` 后继续核对。明确受限的许可会阻断采用。Diabetes 保留未知许可，Digits 的内置表示对应 UCI 发布的官方测试子集。
- **可执行文件**。HTTPS 请求连接到已验证的公网 IP，并验证原域名的 TLS 证书。每次跳转重新核对域名和地址，超限或关系不明时终止。可以显式设置 `SCIENTIST_DATASET_PROXY` 使用匿名 HTTP 或 HTTPS CONNECT 代理。代理收到已核对的目标 IP。未设置时直连。探测先尝试 HEAD，服务不支持时使用有限的 Range GET。下载完成后检查长度、内容、摘要、解包结果和字段。失败清理整个暂存资源目录。
- **表示等价**。Catalog 的声明约束两端身份、版本、对齐方式、字段与标签映射。验证器核对权威原件 SHA256，然后逐样本比较全部研究字段。默认严格比较。声明数值容差时，上游和表示分别保留内容摘要。WDBC 声明在离线时使用原始 UCI 快照对照 sklearn 表示。合成测试覆盖重排行、重命名、标签映射和失败状态。
- **冻结与复用**。`plan/dataset_sources.json` 保存请求、平台返回、候选失败原因及选择结果。通用实验使用 `resources/manifest.json` 保存资源字节摘要、来源、许可、字段角色、缺失和重复统计。Manifest 中 `downloaded_artifact_sha256` 指下载字节，`representation_artifact_sha256` 指实际实验文件，等价证明中的 `normalized_content_sha256` 指声明转换后可比较的内容。兼容字段 `normalized_sha256` 继续表示实际实验文件的字节摘要。Confirmation 从 Pilot 冻结副本复制并复核文件和计划摘要，旧 Manifest 继续按历史文件摘要读取。

## 主要文件

| 变更 | 文件 |
| --- | --- |
| 用户规则、任务输入和来源元数据契约 | `schemas/dataset_constraints.schema.json`（新增）、`schemas/task.schema.json`、`schemas/generated_plan.schema.json`、`contracts/loader.py` |
| PLAN 与派生假设使用同一份原始快照 | `stages/research_plan.py`、`research/manager.py`、`research/dataset_constraints.py`（新增） |
| 候选、网页、来源、许可证和 HTTPS | `research/dataset_providers.py`、`dataset_resolver.py`、`dataset_pages.py`（新增）、`dataset_sources.py` |
| Catalog 声明、固定快照与通用等价性 | `research/dataset_catalog.py`、`dataset_equivalence.py`（新增）、`research/data/`（新增） |
| 格式、资源与审计 | `research/dataset_formats.py`、`resources.py`、`dataset_audit.py` |
| 依赖与回归 | `requirements.txt`、`pyproject.toml`、`tests/test_dataset_{constraints,pages,access,equivalence,acquisition_e2e}.py`（新增）、格式和 CLI 回归用例 |

CSV、TSV、记录数组 JSON、JSONL、数值或枚举 ARFF、Parquet 走同一字段检查。ARFF 需要 SciPy，Parquet 需要 pyarrow。ZIP 只提取已选成员，先核对路径、数量、压缩比及解压总量。DA Worker 继续检查字段角色、数据质量和潜在泄漏。

## 重跑验收

```powershell
python -m pytest -q -rs
$env:SCIENTIST_DATASET_SMOKE = '1'
python -m pytest -q -s tests/test_dataset_network_smoke.py tests/test_dataset_acquisition_e2e.py
```

网络验收测试使用真实平台和真实数据。配对实验用固定的 Planner 草案和 Worker 实现以便重复。设置 `SCIENTIST_DATASET_SMOKE_OUTPUT` 为新的本地目录可以保留两轮 Manifest。Windows 下建议选择较短的输出目录，DA Worker 会在运行目录中创建多层审核产物。
