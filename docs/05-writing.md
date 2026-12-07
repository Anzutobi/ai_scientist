# 05 · 文章产出与结论模块（WRITE）

## 当前接入路径

知识综合仍用 `plan/knowledge_report.json` 和现有 Markdown 转换。实验型 Research 达到 `FEASIBILITY_COMPLETE`、`INCONCLUSIVE` 或 `CONDITIONS_LIMITED` 后进入 WRITE，生成 `paper/writer_input.json`、`paper/paper.md`、`paper/claims.jsonl` 和 `paper/checklist.md`。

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
└── checklist.md        # 10 项证据、数字、负结果和复现门禁
```

门禁核对文件 hash、文献 citation ID、claim Schema、输入来源范围、必需章节和实验数值白名单。绘图文件仅在已有实验产物能复现且 Writer 明确引用时再增加。
