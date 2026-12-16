# 数据集发现、下载与实验接入

## 从现有入口运行

在项目目录激活 Python 环境后运行 `python -m scientist_core study`。有已授权的本地文件时，可以运行 `python -m scientist_core study --data "D:\data\samples.tsv"`。

可在研究问题中写「研究小样本医学表格分类，优先考虑 Wisconsin Breast Cancer」。Resolver 保留 UCI Diagnostic（`uci:17`）和 Original（`uci:15`），再用任务、目标列和可访问状态消歧。明确写「必须使用 UCI Dataset ID 17，目标列为 Diagnosis」可以锁定 Diagnostic。

Diagnostic 的 UCI 数据包含 569 行和 32 列。`ID` 是记录编号，`Diagnosis` 是目标，另有 30 个测量字段。外部来源不可用且只锁定身份时，可以使用经逐行核对的 `sklearn.breast_cancer`。清单记录删除 `ID`、30 个字段对应关系和 `M/B → 0/1`。锁定 URL、文件、版本、归档成员或摘要时，Resolver 继续核对指定来源。

## 发现与冻结

```mermaid
flowchart LR
    Planner --> Resolver
    Catalog --> Resolver
    Providers --> Resolver
    Resolver --> Resources
    Resources --> Audit[DA Worker 与 Supervisor 审核]
    Audit --> Pilot
    Pilot --> Confirmation
```

- Dataset Catalog 与实验目录各有独立上下文。新规划先传数据名称或标准 ID，已经确认的本机表示可以用 `builtin:sklearn.*`。
- UCI 官方目录和 ID API、OpenML 数据及字段 API、Hugging Face Hub、Zenodo Records 各自提供候选。可选 `SCIENTIST_DATASET_WEB_SEARCH_API_KEY` 接入 Brave Search，记录公开落地页线索。学术文献中的数据链接也保留为线索。
- `plan/dataset_sources.json` 按假设记录请求摘要、平台状态、候选、选择理由以及审核后冻结的摘要。离线允许目录检索和冻结资源复用。旧运行沿用已有检查点和哈希。
- `access_status` 描述访问，`identity_status` 描述身份，`license_status` 描述许可，`format_status` 描述解析能力。`selection_status` 解释调度结果、候选歧义或来源锁冲突。
- 自动发现要求明确的许可。用户明确的文件或 URL 可以继续核验未知许可，Manifest 和总览保留 `LICENSE_UNVERIFIED`。已知限制标记为 `LICENSE_RESTRICTED` 并阻止采用。

## 格式与审核记录

支持 CSV、TSV、记录数组 JSON、JSONL、常见数值和枚举 ARFF，以及安装 `pyarrow` 时的 Parquet。ARFF 使用 `scipy`。审计如果在 Docker 内运行，镜像同样需要相应解析依赖。ZIP 可以提供这些格式的单个已选成员，文件歧义由 Resolver 保留。GZIP、TAR、稀疏或字符串 ARFF 需要额外解析支持。

下载限制 HTTPS 来源、跳转、连接时长和字节数。HEAD 不适用时发起 `Range: bytes=0-0`，最多消费一个字节。资源读取实际内容后写入 `resources/manifest.json`，包含数据身份、版本、原始数据和最终文件的不同摘要、实际字段数、字段角色、目标类别及警告。

DA Worker 读取同一份清单，检查缺失、重复和常量列、目标类别、ID 排除和潜在泄漏。审核与训练使用相同字段角色。Supervisor 核验审核回执，Confirmation 继续使用 Pilot 冻结的文件并复核哈希。

## 验收命令

```powershell
python -m pytest -q -rs
$env:SCIENTIST_DATASET_SMOKE = '1'
python -m pytest -q -s tests/test_dataset_network_smoke.py
```

网络冒烟需可访问官方服务，通过环境变量显式启用。Brave Search 的凭据可选。UCI 元数据没有给出许可证时，只有已核对的目录证据可以补充。未知许可来源保留为待核对。通用网页线索仍需确认身份、许可证和可信下载地址。
