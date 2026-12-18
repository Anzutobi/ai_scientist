"""从已保存的检查点和 Supervisor 审计生成中文运行总览。"""
from __future__ import annotations

from collections import Counter
import json
import os
from pathlib import Path

from ..contracts.loader import read_json, read_yaml
from .intent import KNOWLEDGE, SOLUTION_OPTIMIZATION, load_research_mode
from .experiment_procedure import primary_comparison
from .policy import optimization_candidates, optimization_confirmation
from .knowledge import MARKDOWN_PATH, REPORT_PATH, load_knowledge_report
from .layout import GROUPED_LAYOUT, experiment_directory, filesystem_path, hypothesis_directory, overview_path
OUTCOMES = {
    "RUNNING": "运行中", "WAITING_HUMAN": "等待处理", "DONE": "流程已结束",
    "ABORTED": "运行已终止", "BLOCKED": "运行受阻", "RESEARCHING": "研究进行中",
    "FEASIBILITY_COMPLETE": "确认实验支持当前范围内的可行性",
    "CONDITIONS_LIMITED": "当前实验或调用条件不足以推进",
    "PROTOCOL_BLOCKED": "协议受阻，尚未形成最终确认结论",
    "INCONCLUSIVE": "证据不足以确认", "BUDGET_EXHAUSTED": "实验或调用预算已用尽",
}
LABELS = {
    "USER_TERMINATED": "研究者已终止该候选",
    "LIT": "文献检索", "PLAN": "研究计划", "EXP": "实验与核验", "CREATED": "任务建档",
    "PASS": "通过", "WARN": "已完成（有提示）", "FAIL": "失败",
    "SKIPPED_NOT_REQUIRED": "无需执行", "DIAG": "实验诊断", "WRITE": "知识报告",
    "DEEP_READ": "安排全文深读", "SUPPLEMENT": "安排补查文献", "LITERATURE_REUSED": "沿用前次文献",
    "CANDIDATE": "候选", "QUEUED": "等待", "ACTIVE": "正在研究", "UNVIABLE": "当前不可执行",
    "INFEASIBLE_RESOURCE": "资源条件不可行", "FAILED_CONDITIONS": "调用条件失败",
    "PROMISING": "获准进入确认实验", "CONTRADICTED": "证据与假设相反",
    "CONFIRMED_WITHIN_SCOPE": "在当前范围内获得支持",
    "PILOT": "预实验", "CONFIRMATION": "确认实验", "VERIFIED": "已核验", "PLANNED": "已预留",
    "FAILED_POLICY": "协议或核验失败", "FAILED_ENGINEERING": "执行失败", "TIMED_OUT": "超时",
    "QUARANTINED": "已隔离", "APPROVED": "已批准",
    "BLOCKED_PROTOCOL": "协议待处理", "AMENDMENT_REQUESTED": "已提交变更请求",
    "DRAFT_SUPERSEDED": "旧草案待替换",
    "AMENDMENT_REJECTED": "协议变更请求已拒绝",
    "RUN_CONFIRMATION": "建议运行确认实验",
    "PROMOTE_TO_FEASIBILITY": "建议晋升或完成确认", "REVISE_EXPERIMENT": "建议修改预实验",
    "SWITCH_HYPOTHESIS": "建议切换假设", "TERMINATE_INCONCLUSIVE": "建议结束，证据不足",
    "REPAIR_AND_RETRY": "建议修复并重试",
}
EVENTS = {
    "USER_CONFIRMATION_PLAN_RECORDED": "研究者登记确认实验方案",
    "USER_PROTOCOL_REVIEW_SUBMITTED": "研究者提交逐字段复核意见",
    "USER_PROTOCOL_REVIEW_INTERPRETED": "Reviewer 已规范化人工意见",
    "USER_PROTOCOL_REVIEW_FAILED": "候选的人工意见规范化失败",
    "USER_PROTOCOL_REVIEW_PRIORITIZED": "Reviewer 已重新排列候选优先级",
    "RESEARCH_INITIALIZED": "建立研究树", "HYPOTHESIS_ACTIVATED": "启动假设",
    "EXPERIMENT_RESERVED": "预留实验资源", "RUN_STARTED": "进入执行与核验",
    "RUN_VERIFIED": "收到 Supervisor 核验结果", "ASSESSMENT_APPLIED": "应用 Planner 建议",
    "ERROR_ANALYSIS_VERIFIED": "误差分析产物已核验", "EXPLORATION_REVIEWED": "Planner 已审核补充探索",
    "EXPLORATION_FINISHED": "已记录补充探索结果",
    "EVALUATION_APPROVED": "分支评价审核通过", "EVALUATION_REVISED": "Planner 修订评价",
    "PROTOCOL_BLOCKED": "协议待处理，分支暂缓", "RESULT_EXPOSED": "开放结果供 Planner 分析",
    "RESOURCE_INFEASIBLE": "资源预估超出任务边界", "CALL_RETRY_EXHAUSTED": "单次调用重试耗尽",
    "AMENDMENT_RECORDED": "记录协议修改请求", "PROTOCOL_REVISION_REQUESTED": "退回协议问题修订",
    "PROTOCOL_SIMPLIFICATION_REQUESTED": "尝试简化 Pilot 方案", "WAITING_PROTOCOL_REVIEW": "等待人工复核协议",
    "DATA_NOT_SUITABLE": "数据与研究问题不适配",
}
ACTIONS = {"evaluate_model": "计算指标", "stage_artifact": "暂存报告", "submit_artifact": "提交报告"}
DECISIONS = {"ALLOW": "允许", "DENY": "拒绝", "REQUEST_CHANGE": "等待变更审查", "QUARANTINE": "隔离"}
METRICS = {"accuracy": "准确率", "macro_f1": "宏平均 F1", "balanced_accuracy": "平衡准确率",
           "mae": "平均绝对误差", "rmse": "均方根误差"}
WORKER_SOURCE = {"model": "模型生成", "generated_python": "模型编写的完整 Python 源码", "registered_template": "登记模板", "pilot_snapshot": "复用预实验代码"}


def _text(value) -> str:
    """将可能来自模型的文字压为一行，保留 Markdown 表格结构。"""
    return " ".join(str(value).split()).replace("|", r"\|").replace("<", "&lt;").replace(">", "&gt;")


def _label(code: str) -> str:
    """把持久化状态或动作转为中文显示。"""
    return LABELS.get(code, OUTCOMES.get(code, code))


def _optional_json(path: Path) -> dict:
    """读取已有的可选检查点，允许流程还没产出对应文件。"""
    return read_json(path) if path.is_file() else {}


def write_knowledge_markdown(root: Path, report: dict) -> Path:
    labels = {"DIRECT": "来源直接支持", "SYNTHESIS": "归纳", "INFERENCE": "推断"}

    def claim(item: dict) -> str:
        refs = ", ".join(item["evidence_refs"])
        return f"{_text(item['text'])}（{labels[item['support']]} · {_text(item['scope'])} · {_text(refs)}）"

    lines = ["# 知识综合", "", _text(report["question"]), "", "**LITERATURE_ONLY**　仅基于引述的文献，未执行实验。", ""]
    if report["summary"]:
        lines.extend(["## 回答", "", claim(report["summary"]), ""])
    for dimension in report["comparison_dimensions"]:
        lines.extend([f"## {_text(dimension['dimension'])}", "",
                      *[f"- {claim(item)}" for item in dimension["items"]], ""])
    for title, items, render in (
        ("建议", report["recommendations"], claim),
        ("证据局限", report["limitations"], _text),
        ("仍待回答的问题", report["unanswered_questions"], _text),
    ):
        if items:
            lines.extend([f"## {title}", "", *[f"- {render(item)}" for item in items], ""])
    if report["sources"]:
        lines.extend(["## 来源", ""])
        for identifier, source in report["sources"].items():
            detail = " · ".join([str(source["year"] or "年份未记录"), source["evidence_level"], *source["locators"]])
            lines.append(f"- {_text(identifier)} · {_text(source['title'])} · {_text(detail)} · <{source['url']}>")
    path = root / MARKDOWN_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def write_report(root: Path, state: dict, tree: dict | None = None) -> Path:
    """在实验结束或流程暂停时更新总览，已有原始记录可继续追溯。"""
    if tree is None:
        tree = _optional_json(root / "research" / "tree.json")
    task_file = root / "task.yaml"
    task = read_yaml(task_file) if task_file.is_file() else {}
    plan = _optional_json(root / "plan" / "research_plan.v1.json")
    recommendation = _optional_json(root / "plan" / "recommendation.json")
    outcome = tree.get("status")
    file = overview_path(root, state)
    grouped = state.get("output_layout") == GROUPED_LAYOUT
    title = state.get("study_title")
    lines = [f"# {_text(title)} · 运行总览" if title else "# AI Scientist 运行总览", "",
             f"**研究问题**　{_text(task.get('question') or tree.get('research_question') or '未记录')}", "",
             f"- **运行编号**　{_text(state.get('run_id') or tree.get('research_id') or root.name)}"]
    if state.get("status"):
        stage = state.get("stage")
        location = f" · {_label(stage)}" if stage in ("LIT", "PLAN", "EXP") else ""
        lines.append(f"- **流程状态**　{_label(state['status'])}{location}")
        if state["status"] == "ABORTED" and state.get("history"):
            lines.append(f"- **停止原因**　{_text(state['history'][-1].get('detail') or '已终止')}")
    mode = load_research_mode(root)
    if mode:
        lines.append(f"- **研究模式**　{mode['mode']} · {_text(mode['reason'])}")
    if origin := state.get("knowledge_origin"):
        link = Path(os.path.relpath(root / "literature/prior_knowledge_report.json", file.parent)).as_posix()
        lines.append(f"- **文献来源**　[知识综合 {_text(origin['run_id'])}]({link})")
    if (root / REPORT_PATH).is_file():
        report = load_knowledge_report(root)
        target = root / MARKDOWN_PATH
        target = target if target.is_file() else root / REPORT_PATH
        link = Path(os.path.relpath(target, file.parent)).as_posix()
        lines.extend(["", f"[知识综合报告]({link}) · LITERATURE_ONLY"])
        if report["summary"]:
            lines.extend(["", _text(report["summary"]["text"])])
    if mode and mode["mode"] == KNOWLEDGE:
        lines.extend(["", "本次运行未执行实验。", "", "## 阶段记录", ""])
        lines.extend(f"- {_label(item['stage'])} · {_label(item['event'])}"
                     for item in state.get("history", []) if item["stage"] in LABELS)
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return file
    if task.get("notes"):
        lines.append(f"- **运行说明**　{_text(task['notes'])}")
    if outcome:
        lines.append(f"- **研究结果**　{_label(outcome)}（{outcome}）")
    if tree.get("termination_reason"):
        lines.append(f"- **终止原因**　{_text(tree['termination_reason'])}")
    lines.extend(["", "## 1. 候选题与 Planner 推荐", ""])
    if (root / "research/protocols/charter-v001.json").is_file():
        charter_link = "research/protocols/charter-v001.json" if grouped else "protocols/charter-v001.json"
        lines.extend([f"[研究边界审核]({charter_link})", ""])
    if recommendation.get("status") == "NO_FEASIBLE_IDEA":
        lines.extend([f"**没有通过初审的方向**　{_text(recommendation['reason'])}", ""])
    elif recommendation:
        lines.extend([f"**推荐 {recommendation['recommended_hypothesis_id']}**　{_text(recommendation['reason'])}", ""])
    ideas_file = root / "plan" / "hypotheses.md"
    if (root / "plan" / "idea_pool.jsonl").is_file() and ideas_file.is_file():
        link = Path(os.path.relpath(ideas_file, file.parent)).as_posix()
        lines.extend([f"[查看 Idea 初审依据]({link})", ""])
    synthesis = plan.get("literature_synthesis", {}).get("summary")
    if synthesis:
        label = "设计依据" if task.get("constraints", {}).get("offline") else "文献综述"
        lines.extend([f"{label} · {_text(synthesis)}", ""])
    unknowns = plan.get("literature_synthesis", {}).get("unknowns", [])
    coverage = next((item for item in unknowns if item.startswith("全文暂缺")), None)
    if coverage:
        lines.extend([_text(coverage), ""])
    hypotheses = tree.get("hypotheses") or plan.get("hypotheses", [])
    pool = root / "plan" / "hypothesis_pool.jsonl"
    if not hypotheses and pool.is_file():
        hypotheses = [json.loads(row) for row in pool.read_text(encoding="utf-8").splitlines() if row.strip()]
    if hypotheses:
        lines.extend(["| 编号 | 候选假设 | 最新状态 |", "| --- | --- | --- |"])
        for hypothesis in hypotheses:
            identifier = hypothesis["hypothesis_id"]
            label = f"[{identifier}]({identifier}/假设.md)" if grouped else identifier
            lines.append(f"| {label} | {_text(hypothesis['claim'])} "
                         f"| {_label(hypothesis.get('status', 'CANDIDATE'))} |")
    else:
        lines.append("尚未生成候选假设。")

    lines.extend(["", "## 2. Manager 推进记录", ""])
    phases = [f"{_label(item['stage'])} · {_label(item['event'])}"
              for item in state.get("history", [])
              if item["stage"] in ("LIT", "PLAN", "EXP")
              and item["event"] in ("PASS", "WARN", "FAIL", "DEEP_READ", "SUPPLEMENT", "LITERATURE_REUSED")]
    if phases:
        lines.extend(["阶段记录 · " + " → ".join(phases), ""])
    active = tree.get("current_hypothesis_id")
    if tree.get("pending_protocol_review"):
        lines.extend(["请在交互终端逐字段填写复核意见，或终止指定候选。输入会自动保存到研究树。",
                      "", f'`python -m scientist_core study --resume "{root.resolve()}"`', ""])
    if active:
        lines.append(f"- 当前活跃假设 · {active}")
    events = tree.get("events", [])
    by_run = {node["run_id"]: node for node in tree.get("nodes", []) if "run_id" in node}
    for item in events:
        name = EVENTS.get(item["event"], _label(item["event"]))
        node = by_run.get(item["id"])
        identifier = node["node_id"] if node else item["id"]
        line = f"- {name} · {identifier}"
        if item.get("attempts_by_issue"):
            attempts = "，".join(f"{_text(issue_id)} 第 {attempt} 次"
                                for issue_id, attempt in item["attempts_by_issue"].items())
            line += f" · {_label(item['review_stage'])} · {attempts}"
            if item.get("unchanged_draft"):
                line += " · 上轮提交与原草案相同"
        lines.append(line)
    if not tree.get("events"):
        lines.append("- 尚未记录实验调度。")
    for path in sorted((root / "gates").glob("*.json")):
        gate = read_json(path)
        if gate["verdict"] == "FAIL":
            for check in gate["checks"]:
                if not check["ok"] and check["severity"] == "fail" and check.get("detail"):
                    lines.append(f"- {_label(gate['stage'])}待处理 · {_text(check['detail'])}")

    lines.extend(["", "## 3. Worker 结果与 Supervisor 核验", ""])
    nodes = [node for node in tree.get("nodes", []) if node.get("spec")]
    started_run_ids = {item["id"] for item in events if item["event"] == "RUN_STARTED"}
    if not started_run_ids and not any(node.get("status") == "VERIFIED" for node in nodes):
        lines.append("尚未启动实验。")
    if grouped:
        for hypothesis in hypotheses:
            identifier = hypothesis["hypothesis_id"]
            branch = [node for node in nodes if node["hypothesis_id"] == identifier]
            _write_hypothesis(root, state, hypothesis, branch)
            if branch:
                lines.extend([f"### {identifier} · {_text(hypothesis['claim'])}", ""])
            for node in branch:
                _experiment(lines, experiment_directory(root, state, node), file, node, heading="####")
    else:
        for node in nodes:
            _experiment(lines, experiment_directory(root, state, node), file, node)
    if hypotheses:
        lines.extend(["", "## 4. 候选进度与阻塞明细", ""])
        _candidate_outcomes(lines, root, file, hypotheses, nodes, started_run_ids,
                            optimization=bool(mode and mode["mode"] == SOLUTION_OPTIMIZATION))
    if mode and mode["mode"] == SOLUTION_OPTIMIZATION:
        _write_optimization_outcome(lines, tree, nodes)
    if nodes:
        lines.extend(["", "## 结果适用范围", "",
                      "结论适用于本次数据、对照方法和留出划分。"
                      "多次训练可能共享样本，表内平均分用于可行性判断。"])

    _write_markdown(file, lines)
    return file


def _write_optimization_outcome(lines, tree, nodes):
    """在既有总览中标出开发集比较、基线得分和独立确认状态。"""
    lines.extend(["", "## 优化结果", ""])
    selected = optimization_confirmation(tree)
    if selected:
        pilot = next(node for node in nodes if node["run_id"] == selected["pilot_run_id"])
        comparison = set(selected["comparable_pilot_run_ids"])
    else:
        ranked = optimization_candidates(tree, require_promising=False)
        if not ranked:
            lines.append("尚无可报告的开发集 Pilot 结果。")
            return
        pilot, *others = ranked
        comparison = {node["run_id"] for node in (pilot, *others)}
    spec, metrics = pilot["spec"], pilot["result"]["metrics"]
    metric = spec["primary_metric"]
    observed = {node["run_id"] for node in nodes
                if node["spec"]["experiment_kind"] == "PILOT" and node["status"] == "VERIFIED"}
    title = ("同一比较范围内领先候选" if len(comparison) > 1 else
             "进入确认的候选" if selected else "已有开发集结果的候选")
    lines.append(f"- {title} · {pilot['hypothesis_id']} · {_text(spec['method_ref'])}")
    if f"baseline_{metric}" in metrics:
        lines.append(f"- 开发集 {_text(metric)} · 候选 {metrics[f'candidate_{metric}']:.4g} · "
                     f"基线 {_text(spec['baseline_ref'])} {metrics[f'baseline_{metric}']:.4g}")
    scope = "可比且具备确认资格" if selected else "本组可比"
    lines.append(f"- {scope}的 Pilot · {len(comparison)} 个")
    if observed - comparison:
        lines.append(f"- 另有 {len(observed - comparison)} 个已核验 Pilot 单独报告，"
                     "依据其各自的可比范围和确认资格解释。")
    confirmed = any(h["hypothesis_id"] == pilot["hypothesis_id"]
                    and h["status"] == "CONFIRMED_WITHIN_SCOPE" for h in tree["hypotheses"])
    lines.append("- 独立确认 · " + ("当前范围内获得支持" if confirmed else "尚无获得支持的独立确认结论"))
    lines.append("- Pilot 使用开发数据检验实际运行的候选。稳定性结论以独立确认及其随机种子范围为依据。")


def _candidate_outcomes(lines, root, report, hypotheses, nodes, started_run_ids, *, optimization=False):
    """汇总每个候选的筛选状态、真实运行及仍未修复的问题。"""
    fit_status = {"SUITABLE": "适用", "UNSUITABLE": "不适用", "UNCERTAIN": "证据不足"}
    for hypothesis in hypotheses:
        identifier = hypothesis["hypothesis_id"]
        branch = [node for node in nodes if node["hypothesis_id"] == identifier]
        pilots = [node for node in branch if node["spec"]["experiment_kind"] == "PILOT"
                  and (node["run_id"] in started_run_ids or node["status"] == "VERIFIED")]
        scientific = next((node["assessment"]["scientific_status"] for node in reversed(branch)
                           if node.get("assessment") and node["status"] == "VERIFIED"), "未验证")
        status = ("新颖性审查淘汰" if not optimization and hypothesis.get("novelty_status") == "REJECTED"
                  else _label(hypothesis.get("status", "CANDIDATE")))
        lines.extend([f"### {identifier} · {status}", "",
                      f"- Pilot 已启动 · {', '.join(node['run_id'] for node in pilots) if pilots else '否'}",
                      f"- 科学状态 · {_label(scientific)}"])
        if fit := hypothesis.get("data_fit"):
            lines.append(f"- 数据适配 · {fit_status.get(fit['verdict'], fit['verdict'])} · {_text(fit['scope'])}")
        if hypothesis.get("failure_reason"):
            lines.append(f"- 原因 · {_text(hypothesis['failure_reason'])}")
        review = hypothesis.get("protocol_review")
        if review:
            target = root / review["path"] if review.get("path") else None
            saved = _optional_json(target) if target and target.resolve().is_relative_to(root.resolve()) else {}
            issues = review.get("issues") or saved.get("issues", [])
            if target and saved:
                link = Path(os.path.relpath(target, report.parent)).as_posix()
                lines.append(f"- [最近一次审核 v{saved['version']:03d}]({link}) · {_text(review['reason'])}")
            else:
                lines.append(f"- 协议审核 · {_text(review['reason'])}")
            for item in issues:
                issue_id = item.get("issue_id")
                attempts = review.get("attempts_by_issue", {}).get(issue_id)
                counter = f" · 已退修 {attempts} 次" if attempts is not None else ""
                if issue_id in review.get("exhausted_issue_ids", []):
                    counter += "（达到上限）"
                lines.append(f"  - {_text(issue_id or item['field'])}{counter} · {_text(item['reason'])}")
                lines.append(f"    - 所需修改 · {_text(item['action'])}")
                if item.get("revision_example"):
                    lines.append(f"    - 审稿修改示例 · {_text(item['revision_example'])}")
        lines.append("")


def _write_markdown(path: Path, lines: list[str]) -> None:
    """原子替换总览或假设索引，避免中断后留下半份报告。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text("\n".join(lines) + "\n", encoding="utf-8")
    temporary.replace(path)


def _write_hypothesis(root: Path, state: dict, hypothesis: dict, nodes: list[dict]) -> None:
    """在对应假设下写入主张、状态和每轮实验链接。"""
    identifier = hypothesis["hypothesis_id"]
    path = hypothesis_directory(root, identifier) / "假设.md"
    lines = [f"# {identifier} · {_text(hypothesis['claim'])}", "",
             f"- 当前状态 · {_label(hypothesis.get('status', 'CANDIDATE'))}",
             "- [返回任务总览](../总览.md)", "", "## 实验运行", ""]
    if hypothesis.get("failure_reason"):
        lines.insert(3, f"- 受限条件 · {_text(hypothesis['failure_reason'])}")
    for key in ("evaluation_review", "protocol_review"):
        review = hypothesis.get(key, {})
        if review.get("path"):
            label = "评价审核" if key == "evaluation_review" else "暂缓原因与审核意见"
            link = Path(os.path.relpath(root / review["path"], path.parent)).as_posix()
            lines.append(f"- [{label}]({link})")
    for node in nodes:
        directory = experiment_directory(root, state, node)
        name = f"{node['node_id']} · {_label(node['spec']['experiment_kind'])}"
        link = directory.relative_to(path.parent).as_posix()
        target = f"[{name}]({link}/experiment_spec.json)" if (directory / "experiment_spec.json").is_file() else name
        lines.append(f"- {target} · {_label(node['status'])}")
    if not nodes:
        lines.append("尚未启动实验。")
    _write_markdown(path, lines)


def _experiment(lines: list[str], directory: Path, report: Path, node: dict, heading: str = "###") -> None:
    """呈现实验协议、训练交付和 Planner 对已核验结果的判断。"""
    spec = node["spec"]
    lines.extend([f"{heading} {node['node_id']} · {_label(spec['experiment_kind'])} · {_label(node['status'])}", "",
                  f"- 数据 · {_text(spec.get('dataset_name', spec['dataset_ref']))}",
                  f"- 比较 · {spec['baseline_ref']} → {spec['method_ref']}",
                  f"- 评价器 · {spec['evaluator_ref']}　种子 · {', '.join(map(str, spec['seeds']))}"])
    result_cells = (node.get("result") or {}).get("cells", [])
    if analysis := (node.get("result") or {}).get("confirmation_analysis"):
        reduction = analysis["relative_minority_f1_sd_reduction"]
        lines.append(f"- 确认统计 · {analysis['paired_splits']} 组配对训练划分，复用同一独立测试集")
        lines.append(f"- 少数类 Recall 平均提升 {analysis['mean_recall_gain']:+.2%}，"
                     f"Wilcoxon 单侧 p={analysis['one_sided_wilcoxon_p']:.6g}（条件性参考），"
                     f"秩二列相关 {analysis['rank_biserial']:.4g}")
        lines.append(f"- 少数类 F1 标准差：基线 {analysis['baseline_minority_f1_sd']:.4g}，"
                     f"候选 {analysis['candidate_minority_f1_sd']:.4g}，相对降幅 "
                     + (f"{reduction:.2%}" if reduction is not None else "未定义（基线标准差为零）"))
        lines.append("- 登记门槛 · " + ("全部达到" if analysis["meets_registered_thresholds"] else "未全部达到"))
    if spec.get("control_ref"):
        lines.append(f"- 额外对照 · {_text(spec['control_ref'])}")
    counts = result_cells[0].get("sample_counts") if result_cells else None
    if counts:
        lines.append(f"- 每组训练 {counts['train_rows']} 条，评价 {counts['evaluation_rows']} 条")
        if "target_fraction" in counts:
            lines.append(f"- 预实验目标比例 {counts['target_fraction']:.0%}。"
                         f"对应完整规模每组训练 {counts['full_train_rows']} 条，评价 {counts['full_evaluation_rows']} 条")
            lines.extend(f"- 抽样调整 · {_text(reason)}" for reason in counts["adjustments"])
    if spec.get("protocol_binding"):
        binding = spec["protocol_binding"]
        link = binding["path"] if report.parent.name != "research" else "../" + binding["path"]
        lines.append(f"- [已生效协议 v{binding['version']}]({link})")
    if node.get("amendment_request"):
        lines.append(f"- Worker 请求重新审核 · {_text(node['amendment_request']['reason'])}")
    error_analysis = node.get("error_analysis")
    if error_analysis:
        analysis_dir = directory / error_analysis["directory"]
        link = Path(os.path.relpath(analysis_dir, report.parent)).as_posix()
        receipt = Path(os.path.relpath(directory / error_analysis["artifact_receipt"], report.parent)).as_posix()
        if (directory / "analysis" / "dossier.json").is_file():
            dossier_link = Path(os.path.relpath(directory / "analysis" / "report.md", report.parent)).as_posix()
            lines.append(f"- 本次运行 · {_label(node['status'])} · [运行报告]({dossier_link})")
        else:
            lines.append(f"- ErrorAnalysis · {_label(error_analysis['status'])} · "
                         f"[统计报告]({link}/report.md)　[机器统计]({link}/stats.json)　"
                         f"[Supervisor 产物回执]({receipt})")
    elif (directory / "analysis" / "dossier.json").is_file():
        dossier_link = Path(os.path.relpath(directory / "analysis" / "report.md", report.parent)).as_posix()
        lines.append(f"- 本次运行 · {_label(node['status'])} · [运行报告]({dossier_link})")
    exploration_review = node.get("exploration_review")
    exploration = node.get("exploratory_analysis")
    if exploration and exploration["status"] == "APPROVED":
        folder = directory / exploration["directory"]
        link = Path(os.path.relpath(folder, report.parent)).as_posix()
        lines.append(f"- 补充探索 · {_text(exploration_review['question'])} · [探索报告]({link}/answer.md)")
    elif exploration or exploration_review:
        detail = exploration or exploration_review
        lines.append(f"- 补充探索 · {_text(detail['reason'])}")
    if node.get("error"):
        lines.append(f"- 停止原因 · {_text(node['error'])}")
    progress = _optional_json(directory / "worker_progress.json")
    for arm, status in progress.items():
        label = {"baseline": "基线", "candidate": "候选"}.get(arm, f"组 {arm}")
        lines.append(f"- {label} Worker · 源码 {status['source']} · 执行 {status['execution']}")
    implementation = _optional_json(directory / "worker_implementation.json")
    if implementation:
        link = Path(os.path.relpath(directory, report.parent)).as_posix()
        provider = implementation.get("provider")
        backend = _text(implementation.get("backend_id", "sklearn_registered" if not spec.get("generated_plan")
                                           else "python_generated"))
        lines.append(f"- Worker 交付 · {backend} · {WORKER_SOURCE.get(provider, '模型构造代码')}　"
                     f"[模型构造与参数]({link}/worker_implementation.json)　[训练记录与预测]({link}/)")
        arms = implementation.get("arms", {})
        primary = primary_comparison(spec)
        reference_group = primary.get("reference_group", "baseline")
        target_group = primary.get("target_group", "candidate")
        baseline = arms.get(reference_group, {}).get("parameters", {}).get("estimator", spec["baseline_ref"])
        candidate = arms.get(target_group, {}).get("parameters", {}).get("estimator", spec["method_ref"])
        lines.append(f"- 已提交模型构造 · 基线 {_text(baseline)}，候选 {_text(candidate)}")
    if spec.get("generated_plan"):
        assets = directory / "resources/manifest.json"
        if assets.is_file():
            link = Path(os.path.relpath(assets.parent, report.parent)).as_posix()
            lines.append(f"- 实验资源 · [数据和资产快照]({link}/manifest.json)")
            resource_manifest = _optional_json(assets)
            if dataset := resource_manifest.get("dataset"):
                identity = dataset.get("canonical_dataset_id") or dataset.get("requested_ref") or "未知"
                lines.append(f"- 数据集 {identity} · 来源 {dataset.get('provider') or '显式文件'} · "
                             f"版本 {dataset.get('provider_version') or '未声明'} · "
                             f"许可证 {dataset.get('license') or '未知'}（{dataset['license_status']}）")
                if dataset.get("warnings"):
                    lines.append(f"- 数据来源提醒 · {'、'.join(dataset['warnings'])}")
            dataset_audit = resource_manifest.get("dataset_audit")
            if dataset_audit:
                if dataset_audit.get("scope") == "research":
                    audit_root = directory.parents[2] / dataset_audit.get("preflight_root", "")
                    audit_dir = audit_root / dataset_audit["directory"]
                else:
                    audit_run = directory.parent / dataset_audit.get("run_id", directory.name)
                    audit_dir = audit_run / dataset_audit["directory"]
                link = Path(os.path.relpath(audit_dir, report.parent)).as_posix()
                lines.append(f"- DatasetAudit · {_label(dataset_audit['artifact_state'])} · "
                             f"[质量统计]({link}/answer.md)　[审核记录]({link}/analysis_record.json)")
                feasibility = dataset_audit.get("feasibility")
                if feasibility:
                    label = {"SUITABLE": "可用", "UNSUITABLE": "不适用", "UNCERTAIN": "证据不足"}
                    lines.append(f"- Planner 数据可行性 · {label.get(feasibility['verdict'], feasibility['verdict'])} · "
                                 f"{_text(feasibility['reason'])}")
                feasibility = dataset_audit.get("feasibility")
                if feasibility:
                    label = {"SUITABLE": "可用", "UNSUITABLE": "不适用", "UNCERTAIN": "证据不足"}
                    lines.append(f"- Planner 数据可行性 · {label[feasibility['verdict']]} · "
                                 f"{_text(feasibility['reason'])}")
        registration = directory / "evaluator_registration.json"
        if registration.is_file():
            link = Path(os.path.relpath(directory, report.parent)).as_posix()
            lines.append(f"- 评价器 · [本次实验的验证与登记]({link}/evaluator_registration.json)")
        if implementation:
            counts = "，".join(f"{name} {arm['attempts']} 次" for name, arm in arms.items()
                            if "attempts" in arm)
            if counts:
                lines.append(f"- 源码执行尝试 · {counts}")
    _supervision(lines, directory)
    result = node.get("result")
    if result and node["status"] == "VERIFIED":
        metrics = result["metrics"]
        lines.extend(["", "已核验的实验结果", "",
                      "| 指标 | 基线 | 候选 | 改善量 |", "| --- | ---: | ---: | ---: |"])
        endpoint = spec.get("primary_endpoint")
        if endpoint:
            lines.extend([f"主要终点 · {_text(endpoint['measurement'])}", ""])
        for metric in (spec["primary_metric"], *spec["secondary_metrics"]):
            delta = metrics[f"delta_{metric}"]
            direction = spec.get("metric_directions", {}).get(metric)
            if direction is None and metric in {"mae", "rmse"}:
                direction = "minimize"
            improvement = metrics.get(f"improvement_{metric}", -delta if direction == "minimize" else delta)
            label = METRICS.get(metric, metric)
            if endpoint:
                label += "（主要）" if metric == spec["primary_metric"] else "（辅助）"
            lines.append(f"| {label} | {metrics[f'baseline_{metric}']:.4f} "
                         f"| {metrics[f'candidate_{metric}']:.4f} | {improvement:+.4f} |")
        if spec.get("control_ref"):
            lines.extend(["", "| 指标 | 额外对照 | 候选 − 额外对照 |", "| --- | ---: | ---: |"])
            for metric in (spec["primary_metric"], *spec["secondary_metrics"]):
                lines.append(f"| {METRICS.get(metric, metric)} | {metrics[f'control_{metric}']:.4f} | "
                             f"{metrics[f'delta_control_{metric}']:+.4f} |")
        lines.extend(["", "改善量为正表示表现改善。", "",
                      f"基准参考 · {_text(spec.get('benchmark_context') or '实验协议未记录基准可比性。')}",
                      "", "预先登记的确认实验判定条件" if spec.get("pilot_feasibility") else "预先登记的晋升条件", "",
                      *[f"- {_text(condition)}" for condition in spec["promotion_conditions"]]])
        if result.get("condition_metrics"):
            control_header = " 额外对照均值 ± 标准差 |" if spec.get("control_ref") else ""
            control_align = " ---: |" if spec.get("control_ref") else ""
            lines.extend(["", "各干预条件的核验结果", "",
                          f"| 干预 | 指标 | 基线均值 ± 标准差 | 候选均值 ± 标准差 |{control_header}",
                          f"| --- | --- | ---: | ---: |{control_align}"])
            for row in result["condition_metrics"]:
                label = "，".join(f"{item['mechanism']} {item['rate']:.0%}" for item in row["condition"])
                for metric, stats in row["metrics"].items():
                    line = (f"| {label} | {METRICS.get(metric, metric)} | "
                                 f"{stats['baseline_mean']:.4f} ± {stats['baseline_sd']:.4f} | "
                                 f"{stats['candidate_mean']:.4f} ± {stats['candidate_sd']:.4f} |")
                    if "control_mean" in stats:
                        line += f" {stats['control_mean']:.4f} ± {stats['control_sd']:.4f} |"
                    lines.append(line)
    assessment = node.get("assessment")
    if assessment:
        lines.extend(["", f"**Planner · {_label(assessment['recommended_action'])}**",
                      "", _text(assessment["reasoning_summary"]), "",
                      *[f"- 局限 · {_text(item)}" for item in assessment.get("limitations", [])]])
    lines.append("")


def _supervision(lines: list[str], directory: Path) -> None:
    """合并每组审计里实际记录的工具许可与交付状态。"""
    actions = Counter()
    receipts = Counter()
    predictions = 0
    trained = 0
    incomplete_ledgers = 0
    for cell in sorted(filesystem_path(directory).glob("cell-*")):
        receipt = _optional_json(cell / "receipt.json")
        if receipt:
            receipts[receipt["state"]] += 1
        prediction = _optional_json(cell / "worker" / "predictions.json")
        if prediction and (cell / "worker" / "training.json").is_file():
            trained += 1
            predictions += len(prediction["predictions"])
        audit = cell / "supervisor" / f"{directory.name}-{cell.name}" / "audit.jsonl"
        if not audit.is_file():
            continue
        try:
            rows = [json.loads(line) for line in audit.read_text(encoding="utf-8").splitlines() if line.strip()]
        except (OSError, ValueError):
            incomplete_ledgers += 1
            continue
        for row in rows:
            event, decision = row.get("event", {}), row.get("decision", {})
            if row.get("kind") not in {"PRECHECK", "PROTOCOL_CHANGE_REQUESTED"} or not decision:
                continue
            tool = event.get("tool_name", "未知工具")
            name = ACTIONS.get(tool, tool)
            if tool == "evaluate_model" and event.get("arguments", {}).get("metric"):
                name += f" {event['arguments']['metric']}"
            action = DECISIONS.get(decision["action"], decision["action"])
            reason = f"（{decision['rule_id']}）" if decision["action"] != "ALLOW" else ""
            actions[f"{action}「{name}」{reason}"] += 1
    if trained:
        lines.append(f"- Worker 完成 {trained} 组训练，写入 {predictions} 条留出预测（按训练组累计）。")
    if actions:
        summary = "，".join(f"{_text(action)} × {count}" for action, count in actions.items())
        lines.append(f"- Supervisor 工具审计 · {summary}。本地训练由执行器启动。")
    if receipts:
        lines.append("- Supervisor 交付回执 · " +
                     "，".join(f"{_label(status)} × {count}" for status, count in receipts.items()))
    if incomplete_ledgers:
        lines.append(f"- 有 {incomplete_ledgers} 份监督审计暂时无法读取。")
    if not actions and not receipts:
        lines.append("- 尚无 Supervisor 工具审计或交付回执。")
