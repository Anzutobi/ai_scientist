# 05 · 文章产出与结论模块（WRITE）

## 当前接入路径

知识综合由 `plan/knowledge_report.json` 生成 `paper/knowledge_report.md`。实验型 Research 达到 `FEASIBILITY_COMPLETE`、`INCONCLUSIVE` 或 `CONDITIONS_LIMITED` 且已有核验结果时，WRITE 交付正式报告、claims 和门禁清单。`configs/feasibility_task.yaml` 中的 `writing.generate_academic_paper` 默认关闭。新任务创建时会冻结此设置。打开后才生成 LaTeX、图表和构建文件。临时测试可在启动任务前设置 `SCIENTIST_GENERATE_ACADEMIC_PAPER=true`。

实验写作从 manifest 读取证据白名单。WriterInputPackage 为文献、假设、Research Tree、协议、数据审核和 VERIFIED 实验 Dossier/AnalysisReport 列出相对路径与 SHA-256。写作前检查每个文件仍在研究根目录且哈希匹配。没有完整终态或源文件失配时写作门禁失败，保留 RUN 状态可从 WRITE 检查点重试，不会重跑实验。

## 职责边界

- Writer 只组织既有证据，不运行实验、不重新计算统计、不改变 Research Tree。
- `analysis.json` / Dossier 必须来自 Supervisor 已核验结果。论文数字只允许取自 VERIFIED Dossier/AnalysisReport。
- 引用只能使用 `literature/evidence.jsonl` 或 `paper_evidence.jsonl` 中登记的 ID。
- `claims.jsonl` 每条主张绑定至少一个输入 manifest 内来源并说明 uncertainty；引用未知来源会拒绝产物。
- WriterInputPackage 中的实验 Dossier 仅收录 Supervisor VERIFIED 的 run。工程失败会保留在 Dossier 和 Research Tree 中，但不会被写成科学反证。
- 负结果、未知、失败分支和结论范围须如实呈现。DA Worker 补充分析的发现必须标记为探索性证据。

## 产物

```text
paper/
├── writer_input.json   # 哈希绑定的只读来源索引
├── paper.md            # 有界研究报告草稿
├── claims.jsonl        # claim-to-evidence 映射
├── checklist.md        # 证据、数字、负结果、复现和排版门禁
├── paper.tex           # 由正式 Markdown 和证据附录生成的编译入口
├── paper.template.tex  # 供审阅和改版的生成稿
├── refs.bib            # WriterInputPackage 登记的书目信息
├── tables/             # Dossier 指标、逐 seed 核验值、批准的诊断和 claim 索引
├── figures/            # Supervisor 核验的逐 seed 配对图（PDF 和 PNG）
├── README.md
├── Makefile
└── build.ps1
```

LaTeX 正文复用通过门禁的 `paper.md`。附录使用同一份冻结的 WriterInputPackage。安装 `matplotlib` 后可生成配对图，绘图不可用时 `checklist.md` 和 WRITE 门禁会记录原因。

PDF 单独构建。在 `paper/` 执行 `./build.ps1` 或 `make`。脚本优先使用 Tectonic，并支持本机 XeLaTeX 和 `ctex`，用 XeLaTeX 构建含引用的论文时还需要 BibTeX。Tectonic 首次使用时会下载文档所需的宏包和字体。
