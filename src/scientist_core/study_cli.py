"""面向研究者的终端访谈与结果摘要。"""
from __future__ import annotations

import math
import json
import re
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

import yaml

from . import orchestrator
from .contracts.loader import ContractError, read_json, read_yaml, sha256_file, validate_jsonl, write_json_atomic
from .research.budget import active_wall_seconds, effective_task
from .research.dataset_clarification import answer_from_text, apply_dataset_answer, load_clarification
from .research.intent import EXPERIMENTAL, KNOWLEDGE, MODE_PATH, load_research_mode
from .research.knowledge import MARKDOWN_PATH, REPORT_PATH, load_knowledge_report
from .research.layout import overview_path
from .research.naming import study_title
from .research.report import write_report
from .research.human_review import (load_review_form, review_form_session, save_review_form,
                                    submit_review_form, validate_review_answers)

PROJECT = Path(__file__).resolve().parents[2]
STAGES = {"LIT": "查找并阅读文献", "PLAN": "整理证据与研究意图",
          "EXP": "运行并核验实验", "DIAG": "汇总实验诊断", "WRITE": "生成研究报告"}
STAGE_START = {"EXP": "准备实验并审核候选协议"}
OUTCOMES = {
    "PROTOCOL_BLOCKED": "协议受阻，尚未形成可用于最终结论的确认结果。",
    "BUDGET_PAUSED": "预算已用尽，检查点可在追加预算后恢复。",
    "COMPONENT_PAUSED": "组件暂时不可用，已保留研究检查点。",
    "SUPERVISION_BLOCKED": "监督或协议完整性检查阻断了本次研究。",
    "FEASIBILITY_COMPLETE": "完成可行性研究，确认实验结果支持在当前范围内继续。",
    "INCONCLUSIVE": "研究已结束，现有实验不足以得出明确结论。",
    "CONDITIONS_LIMITED": "研究方向受当前资源或执行条件限制，已记录具体条件。",
    "BUDGET_EXHAUSTED": "预算已用尽，已保存目前的结果。",
}


def start(existing: Path | None = None, *, data: Path | None = None,
          from_knowledge: Path | None = None, decision: str | None = None,
          additional_wall_minutes: float = 0, additional_cost_usd: float = 0,
          additional_experiment_cells: int = 0, protocol_answers: Path | None = None,
          dataset_answer: Path | None = None) -> int:
    """新建任务，或使用同一入口恢复和查看已有研究。"""
    run_dir = None
    try:
        if (not math.isfinite(additional_wall_minutes) or additional_wall_minutes < 0
                or not math.isfinite(additional_cost_usd) or additional_cost_usd < 0
                or type(additional_experiment_cells) is not int or additional_experiment_cells < 0):
            raise ContractError("追加的时间、费用和实验单元预算必须是有限的非负数")
        if not existing and (additional_wall_minutes or additional_cost_usd or additional_experiment_cells):
            raise ContractError("追加预算仅用于恢复已有研究，请使用 --resume")
        if decision and (additional_wall_minutes or additional_cost_usd or additional_experiment_cells):
            raise ContractError("一次恢复操作只能选择路线决策或追加预算")
        if existing and (data or from_knowledge):
            raise ContractError("恢复研究时沿用输入快照。若需选择数据，请新建研究。")
        if decision and not existing:
            raise ContractError("--decision 只能与 --resume 一起使用")
        if protocol_answers and not existing:
            raise ContractError("--protocol-answers 只能用于恢复待人工复核的研究")
        if dataset_answer and not existing:
            raise ContractError("--dataset-answer 只能用于恢复待确认数据源的研究")
        if from_knowledge:
            from_knowledge = from_knowledge.expanduser().resolve()
        run_dir = existing.expanduser().resolve() if existing else _interview(data, from_knowledge=from_knowledge)
        if run_dir is None:
            return 0
        print(f"\n本次研究文件夹  {run_dir}")
        print(f"初始任务协议    {run_dir / 'task.yaml'}")
        if existing:
            state = orchestrator.load_state(run_dir)
            if state.get("workflow") != "research":
                raise orchestrator.OrchestratorError("请选择由研究入口创建的运行文件夹")
            clarification = load_clarification(run_dir)
            if (state.get("status") == "WAITING_HUMAN" and clarification
                    and clarification.get("status") == "PENDING"):
                if dataset_answer is not None:
                    apply_dataset_answer(run_dir, read_json(dataset_answer))
                elif not _dataset_clarification_dialog(run_dir):
                    return _summarize(run_dir, state)
            elif dataset_answer is not None:
                raise ContractError("当前研究没有等待确认的数据源歧义")
            tree_path = run_dir / "research" / "tree.json"
            if protocol_answers and state.get("stage") == "PLAN" and state.get("status") == "WAITING_HUMAN":
                from .research.scientific_protocol import submit_scientific_feedback

                submit_scientific_feedback(run_dir, read_json(protocol_answers))
            if tree_path.is_file() and read_json(tree_path).get("status") == "SUPERVISION_BLOCKED":
                if decision != "supervision-reviewed":
                    print("Supervisor/Protocol 产物曾触发完整性或策略阻断。请先复核并修复相关文件，然后明确使用 --decision supervision-reviewed。")
                    print(f'恢复示例  python -m scientist_core study --resume "{run_dir}" --decision supervision-reviewed')
                    return 2
                from .research.manager import apply_user_research_decision

                apply_user_research_decision(run_dir, decision)
            elif decision == "supervision-reviewed":
                raise ContractError("当前研究没有待复核的 Supervisor 阻断")
            elif tree_path.is_file() and read_json(tree_path).get("status") == "WAITING_HUMAN":
                if read_json(tree_path).get("pending_protocol_review") and decision in (None, "protocol-reviewed"):
                    if protocol_answers is not None:
                        _apply_protocol_answers(run_dir, protocol_answers)
                    elif not _protocol_form_dialog(run_dir):
                        return _summarize(run_dir, state)
                elif decision is None:
                    pending = read_json(tree_path).get("pending_decision", {})
                    if pending:
                        print(f"研究等待用户决定：{pending.get('reason', '请检查 Research Tree。')}")
                        if pending.get("proposed_action") == "SWITCH_HYPOTHESIS":
                            print(f'批准切换：python -m scientist_core study --resume "{run_dir}" --decision approve')
                        print(f'停止研究：python -m scientist_core study --resume "{run_dir}" --decision stop')
                        return 2
                else:
                    from .research.manager import apply_user_research_decision

                    apply_user_research_decision(run_dir, decision)
            elif decision is not None:
                raise ContractError("当前研究没有等待用户确认的 ResearchDecision")
            if state["status"] == "WAITING_HUMAN":
                if not (additional_wall_minutes or additional_cost_usd or additional_experiment_cells):
                    if _budget_request(run_dir, state):
                        return _summarize(run_dir, _checkpoint_dialog(run_dir, state))
                orchestrator.resume(run_dir, additional_wall_minutes=additional_wall_minutes,
                                    additional_cost_usd=additional_cost_usd,
                                    additional_experiment_cells=additional_experiment_cells)
            elif state["status"] in {"DONE", "ABORTED"}:
                write_report(run_dir, state)
                return _summarize(run_dir, state)
        state = orchestrator.run(run_dir, research=True, on_event=_progress)
        state = _checkpoint_dialog(run_dir, state)
        return _summarize(run_dir, state)
    except (EOFError, KeyboardInterrupt):
        print("\n已停止。")
        if run_dir:
            print(f'继续研究  python -m scientist_core study --resume "{run_dir}"')
        return 130
    except (ContractError, orchestrator.OrchestratorError, OSError, ValueError) as exc:
        print(f"\n无法继续研究。{exc}", file=sys.stderr)
        if run_dir:
            try:
                state = orchestrator.load_state(run_dir)
            except (ContractError, orchestrator.OrchestratorError, OSError, ValueError):
                state = None
            if state and state["status"] == "RUNNING":
                print("检查点已保留。修复或恢复网络后继续研究")
                print(f'python -m scientist_core study --resume "{run_dir}"')
        return 2


def _interview(data: Path | None = None, *, from_knowledge: Path | None = None) -> Path | None:
    """问清问题和可选背景后，将默认预算与输出位置交给研究者确认。"""
    task = read_yaml(PROJECT / "configs" / "feasibility_task.yaml")
    origin = _knowledge_origin(from_knowledge) if from_knowledge else None
    if data is not None:
        data = data.expanduser().resolve()
        if not data.is_file() or data.suffix.lower() not in {".csv", ".tsv", ".json", ".jsonl", ".arff", ".parquet"}:
            raise ContractError("请通过 --data 选择一个存在的 CSV、TSV、JSON、JSONL、ARFF 或 Parquet 文件")
        if data.stat().st_size > task["constraints"].get("max_dataset_gb", 1) * 10**9:
            raise ContractError("选择的数据文件超过本次任务的数据容量限制")
    print("您好，欢迎使用 AI Scientist。")
    if origin:
        print(f"对应知识报告  {origin['question']}")
        print("请描述要实测的对照、数据和评价目标。原文献证据可供新研究引用。")
    while True:
        question = input("您想探索什么问题？\n> ").strip()
        if len(question) >= 8:
            break
        print("请再具体一点，例如您想比较哪些方法，或者想改善什么结果。")
    default_domain = str(task.get("domain") or "machine-learning")
    domain = input(f"这属于什么研究领域？（例如机器学习、回归分析；回车使用 {default_domain}）\n> ").strip()
    task["domain"] = domain or default_domain
    background = input("您有想补充的背景吗？例如已有数据、参考论文或研究范围（直接回车可跳过）。\n> ").strip()
    if background.rstrip("。！.!").casefold() not in {"", "无", "没有", "没什么补充", "没什么补充的", "暂无", "none"}:
        task["background"] = background
    else:
        task.pop("background", None)
    budget = task["budget"]
    budget["max_wall_minutes"] = _number("最多运行多少分钟", budget["max_wall_minutes"], 1)
    budget["max_cost_usd"] = _number("模型 API 费用上限（美元，0 表示仅用零费用端点）", budget["max_cost_usd"], 0)
    task["constraints"]["no_paid_apis"] = budget["max_cost_usd"] == 0
    default_root = PROJECT / "runs"
    folder = input(f"结果想保存到哪个文件夹？（回车使用 {default_root}）\n> ").strip()
    runs_root = Path(folder.strip('"')).expanduser().resolve() if folder else default_root
    task.update(question=question, task_id=f"study-{uuid4().hex[:12]}")
    print(f"\n研究问题  {question}")
    print(f"时间上限  {budget['max_wall_minutes']:g} 分钟")
    print(f"费用上限  {budget['max_cost_usd']:g} 美元")
    print(f"API 配置    {PROJECT / '.env'}")
    if data is not None:
        print(f"数据文件  {data}")
    print(f"保存位置  {runs_root}")
    if input("按回车开始研究，输入 q 取消。\n> ").strip().casefold() not in {"", "y", "yes", "是"}:
        print("已取消。")
        return None
    with TemporaryDirectory(prefix="scientist-task-") as temporary:
        source = Path(temporary) / "task.yaml"
        snapshot = None
        if data is not None:
            snapshot = Path(temporary) / "dataset"
            shutil.copyfile(data, snapshot)
            task["dataset_input"] = {"format": data.suffix.lower()[1:], "sha256": sha256_file(snapshot)}
        source.write_text(yaml.safe_dump(task, allow_unicode=True, sort_keys=False), encoding="utf-8")
        run_dir = orchestrator.create_run(source, runs_root, dataset_snapshot=snapshot)
    state = orchestrator.load_state(run_dir)
    state["workflow"] = "research"
    state["scientific_protocol_version"] = 1
    if origin:
        literature = run_dir / "literature"
        literature.mkdir()
        for name in ("evidence.jsonl", "paper_evidence.jsonl", "candidates.jsonl", "queries.json",
                     "query_plan.json", "deep_read_index.json"):
            source = from_knowledge / "literature" / name
            if source.is_file():
                shutil.copyfile(source, literature / name)
        shutil.copyfile(from_knowledge / REPORT_PATH, literature / "prior_knowledge_report.json")
        write_json_atomic(run_dir / MODE_PATH, {
            "mode": EXPERIMENTAL, "reason": "用户明确要求验证已有知识报告", "source": "EXPLICIT_REQUEST",
        })
        state.update(stage="PLAN", knowledge_origin=origin)
        orchestrator.append_history(state, "LIT", "LITERATURE_REUSED", detail=origin["run_id"])
    orchestrator.save_state(run_dir, state)
    print("正在整理任务标题……", flush=True)
    try:
        title = study_title(run_dir, question, task["domain"])
    except KeyboardInterrupt:
        print(f'继续研究  python -m scientist_core study --resume "{run_dir}"')
        raise
    return orchestrator.name_research_run(run_dir, state, title)


def _knowledge_origin(root: Path) -> dict:
    state = orchestrator.load_state(root)
    mode = load_research_mode(root)
    if state["status"] != "DONE" or not mode or mode["mode"] != KNOWLEDGE:
        raise ContractError("请指定已完成知识综合的研究目录")
    report = load_knowledge_report(root)
    for name in ("evidence", "paper_evidence"):
        source = root / "literature" / f"{name}.jsonl"
        if source.is_file():
            validate_jsonl(source, name)
    return {"run_id": state["run_id"], "question": report["question"],
            "report_sha256": sha256_file(root / REPORT_PATH)}


def _number(label: str, default: float, minimum: float) -> float:
    """读取可留空的有限非负预算，输入错误时重新询问。"""
    while True:
        value = input(f"{label}？（回车使用 {default:g}）\n> ").strip()
        if not value:
            return default
        try:
            amount = float(value)
        except ValueError:
            amount = math.nan
        if math.isfinite(amount) and amount >= minimum:
            return amount
        print(f"请输入不小于 {minimum:g} 的数字，或按回车使用默认值。")


def _progress(event: dict) -> None:
    """展示当前实际工作和已经写入的检查点。"""
    kind = event["type"]
    if kind == "stage_started":
        stage = event["stage"]
        print(f"正在{STAGE_START.get(stage, STAGES[stage])}……", flush=True)
    elif kind == "experiment_started":
        label = "预实验" if event["experiment_kind"] == "PILOT" else "确认实验"
        print(f"正在运行{label} {event['experiment_id']}，训练基线和候选方法。", flush=True)
    elif kind == "experiment_verified":
        print(f"实验 {event['experiment_id']} 已通过核验，正在分析结果。", flush=True)
    elif kind == "supplement":
        print("现有资料不足，正在补查相关文献。", flush=True)
    elif kind == "deep_read":
        print("正在阅读论文原文，核对数据、对照方法和评价指标。", flush=True)
    elif kind == "stage" and event["verdict"] == "WAITING_HUMAN":
        print("本阶段等待人工处理。", flush=True)
    elif kind == "stage" and event["verdict"] == "FAIL" and event["status"] != "WAITING_HUMAN":
        print("本阶段遇到问题，正在按任务设置重试。", flush=True)


def _budget_request(run_dir: Path, state: dict) -> tuple[str, dict] | None:
    """从当前暂停门禁和下一步预算估算得出增量，兼容没有研究树的阶段。"""
    if state["status"] != "WAITING_HUMAN":
        return None
    gate_path = run_dir / "gates" / orchestrator.GATE_FILES[state["stage"]]
    if not gate_path.is_file():
        return None
    failed = [item for item in read_json(gate_path)["checks"] if not item["ok"]]
    innovation_budget = any(item.get("id") == "INNOVATION-BUDGET" for item in failed)
    reasons = [item.get("detail", "") for item in failed]
    reason = "；".join(reasons)
    tree_path = run_dir / "research/tree.json"
    tree = read_json(tree_path) if tree_path.is_file() else {}
    if not (innovation_budget or tree.get("status") in {"BUDGET_PAUSED", "BUDGET_EXHAUSTED"}
            or any(text in reason for text in ("全局墙钟预算耗尽", "研究时间预算已耗尽", "API 费用预算不足", "实际用量超过费用预算"))):
        return None
    budget = effective_task(run_dir)["budget"]
    minutes_left = budget["max_wall_minutes"] - active_wall_seconds(state) / 60
    ledger = run_dir / "research/llm_budget.json"
    usd_left = budget["max_cost_usd"] - (read_json(ledger)["cost_usd"] if ledger.exists() else 0)
    cells_left = budget.get("max_experiment_cells", 24) - tree.get("budget", {}).get("cells_used", 0)
    candidates = [h for h in tree.get("hypotheses", [])
                  if h.get("candidate_experiment_id") != "unsupported"
                  and "容量" not in h.get("failure_reason", "")
                  and (h["hypothesis_id"] == tree.get("current_hypothesis_id")
                       or h.get("status") == "INFEASIBLE_RESOURCE")]
    # Manager 已按推荐顺序排列，本轮只申请一个可恢复方向的缺口。
    candidate = next(iter(candidates), {})
    expected = candidate.get("expected_cost", {})
    if innovation_budget and (run_dir / "plan/innovation_discovery.json").is_file():
        ideas = read_json(run_dir / "plan/innovation_discovery.json")["ideas"]
        expected = next((idea["feasibility"]["expected_cost"] for idea in ideas
                         if (idea.get("feasibility") or {}).get("budget_only")), expected)
    required_minutes = max(expected.get("wall_minutes", 0), candidate.get("required_seconds", 0) / 60)
    if minutes_left <= 0 and not required_minutes:
        # 全局超时但尚未选题时，只请求一段和本次初始时限相同的执行窗口。
        required_minutes = read_yaml(run_dir / "task.yaml")["budget"]["max_wall_minutes"]
        reason += f"；尚无候选耗时估算，建议再运行一个初始时间窗口（{required_minutes:g} 分钟）"
    fee = re.search(r"缺口 ([0-9.]+) 美元", reason)
    minutes = max(0, math.ceil(required_minutes - minutes_left))
    if "剩余时间不足" in reason and not minutes:
        minutes = 1
    difference = max(0, expected.get("api_cost_usd", 0) - usd_left, float(fee[1]) if fee else 0)
    cells = max(0, candidate.get("required_cells", 0) - cells_left)
    return reason, {"additional_wall_minutes": minutes, "additional_cost_usd": math.ceil(difference * 100) / 100,
                    "additional_experiment_cells": cells}


def _protocol_form_dialog(run_dir: Path) -> bool:
    """展示所有候选并逐项保存用户输入；非交互终端只显示恢复方法。"""
    with review_form_session(run_dir):
        while True:
            submitted = _edit_protocol_form(run_dir)
            if submitted is not None:
                return submitted


def _apply_protocol_answers(run_dir: Path, path: Path) -> None:
    """从文件提交逐字段复核答复，走与交互终端相同的校验和提交路径。

    无交互终端（批处理、评测脚本）时用 `--protocol-answers` 指向一个与表单同构的
    JSON，避免只能手工改 research/tree.json。
    """
    answers = read_json(path)
    with review_form_session(run_dir):
        tree, form = load_review_form(run_dir)
        expected = {row["hypothesis_id"] for row in form["candidates"]}
        if not isinstance(answers, dict) or set(answers) != expected:
            raise ContractError("复核答复必须覆盖表单中的全部候选：" + "、".join(sorted(expected)))
        # 澄清表单已保留其他答案，文件提交也可只补交缺少的字段。
        for identifier, answer in answers.items():
            prior = form["answers"].get(identifier, {})
            if (isinstance(answer, dict) and answer.get("decision") == "continue"
                    and isinstance(answer.get("fields", {}), dict)):
                answer["fields"] = {**prior.get("fields", {}), **answer.get("fields", {})}
        form["answers"] = answers
        validate_review_answers(form)
        save_review_form(run_dir, tree)
        submit_review_form(run_dir)
    print(f"已提交人工复核答复  {path}")


def _edit_protocol_form(run_dir: Path) -> bool | None:
    """在独占的复核会话内填写；重新编辑某个候选时从已保存草稿刷新。"""
    tree, form = load_review_form(run_dir)
    print("\n协议人工复核 · " + "、".join(row["hypothesis_id"] for row in form["candidates"]))
    for row in form["candidates"]:
        print(f"  {row['hypothesis_id']}  {row['claim']}（{len(row['questions'])} 项）")
    print("意见直接填在终端，草稿保存在 research/tree.json。输入 /pause 可保存并退出。")
    if not sys.stdin.isatty():
        return False

    def ask(prompt):
        value = input(prompt + "\n> ").strip()
        if value == "/pause":
            raise EOFError
        return value

    try:
        for row in form["candidates"]:
            identifier = row["hypothesis_id"]
            answer = form["answers"].setdefault(identifier, {})
            print(f"\n{identifier} · {row['reason']}")
            while not answer.get("decision"):
                choice = ask("输入 c 填写本候选，输入 x 终止本候选的后续研究").casefold()
                if choice in {"c", "x"}:
                    answer.update(decision="continue" if choice == "c" else "stop", fields={})
                    save_review_form(run_dir, tree)
            if answer["decision"] == "stop":
                print(f"{identifier} 已选择终止，提交后生效。")
                continue
            for q in row["questions"]:
                key = q["issue_id"]
                if key in answer["fields"]:
                    print(f"  已保存 {q['field']} · {answer['fields'][key]['value']}")
                    continue
                print(f"  字段  {q['field']}（{key}）\n  用途  {q['description']}\n  待解决  {q['reason']}")
                if q["current_value"] is not None:
                    print("  当前值  " + json.dumps(q["current_value"], ensure_ascii=False)[:350])
                print("  推荐  " + (q["recommended_value"] or "暂无可用推荐"))
                while True:
                    hint = "必填，请输入你的意见" if q["required"] else "可输入自己的意见，回车采用推荐"
                    value = ask(f"  {q['question']}（{hint}）")
                    if value or not q["required"]:
                        break
                    print("此项需要研究者明确作答。")
                answer["fields"][key] = {"value": value or q["recommended_value"],
                                         "source": "user" if value else "recommended"}
                save_review_form(run_dir, tree)
        while True:
            print("\n待提交：" + "，".join(f"{key} {'终止' if val['decision']=='stop' else '继续'}"
                                       for key, val in form["answers"].items()))
            choice = ask("输入 y 提交给 Reviewer，或输入候选编号重新填写；回车保存退出")
            if choice.casefold() == "y":
                submit_review_form(run_dir)
                return True
            if not choice:
                return False
            if choice.upper() in form["answers"]:
                del form["answers"][choice.upper()]
                save_review_form(run_dir, tree)
                return None
    except (EOFError, KeyboardInterrupt):
        print("\n人工复核草稿已保留。")
        return False


def _dataset_clarification_dialog(run_dir: Path) -> bool:
    """在终端确认数据约束歧义，并保存确认结果。"""
    clarification = load_clarification(run_dir)
    if not clarification or clarification.get("status") != "PENDING":
        return True
    print("\n数据源确认 · " + clarification["question"])
    if clarification.get("reason"):
        print("原因：" + str(clarification["reason"]))
    recommended = clarification.get("recommended")
    if recommended:
        print("推荐数据源  " + str(recommended.get("label") or recommended.get("ref") or recommended.get("source")))
        if recommended.get("source"):
            print("来源        " + str(recommended["source"]))
    if not sys.stdin.isatty():
        print("当前不是交互终端，请通过 --dataset-answer 提交 JSON 确认文件。")
        return False
    hint = ("确认使用推荐数据源请输入 y；输入其他数据集名称/ID/URL；输入 n 放弃确定数据源；/pause 保存退出"
            if recommended else "请输入明确的数据集名称、UCI/OpenML ID 或 URL；输入 n 放弃确定数据源；/pause 保存退出")
    try:
        while True:
            value = input(hint + "\n> ").strip()
            if value == "/pause":
                raise EOFError
            try:
                answer = answer_from_text(value, recommended)
                result = apply_dataset_answer(run_dir, answer)
            except ContractError as exc:
                print(str(exc))
                continue
            print("数据源确认已保存："
                  + ("使用推荐或指定数据源。" if result.get("status") == "CONFIRMED"
                     else "不使用确定数据源，恢复后按知识综合处理。"))
            return True
    except (EOFError, KeyboardInterrupt):
        print("\n数据源确认已保留为待确认状态。")
        return False


def _checkpoint_dialog(run_dir: Path, state: dict) -> dict:
    """交互运行跨越多次预算或协议暂停，每次继续都从原检查点推进。"""
    while state.get("status") == "WAITING_HUMAN":
        state = _budget_dialog(run_dir, state)
        clarification = load_clarification(run_dir)
        if clarification and clarification.get("status") == "PENDING":
            if not _dataset_clarification_dialog(run_dir):
                break
            orchestrator.resume(run_dir)
            state = orchestrator.run(run_dir, research=True, on_event=_progress)
            continue
        path = run_dir / "research/tree.json"
        if (state.get("status") != "WAITING_HUMAN" or not path.is_file()
                or not read_json(path).get("pending_protocol_review") or not _protocol_form_dialog(run_dir)):
            break
        orchestrator.resume(run_dir)
        state = orchestrator.run(run_dir, research=True, on_event=_progress)
    return state


def _budget_dialog(run_dir: Path, state: dict) -> dict:
    """交互环境逐次确认预算缺口；批处理和输入中断保留暂停记录。"""
    while (request := _budget_request(run_dir, state)) is not None:
        reason, values = request
        minutes, usd, cells = values.values()
        print(f"\n{reason}")
        if not any(values.values()):
            print("旧记录没有具体缺口，请核对后用 --resume 和所需预算增量恢复。")
            return state
        print(f"建议追加 {minutes:g} 分钟、{usd:g} 美元、{cells} 个实验单元。")
        if not sys.stdin.isatty():
            return state
        try:
            answer = input("同意并继续请输入 y，拒绝并终止请输入 n；回车保留暂停。\n> ").strip().casefold()
        except EOFError:
            return state
        if answer in {"n", "no", "否"}:
            state["status"] = "ABORTED"
            orchestrator.append_history(state, state["stage"], "ABORT", detail="用户拒绝追加预算，停止研究")
            orchestrator.save_state(run_dir, state)
            write_report(run_dir, state)
            return state
        if answer not in {"y", "yes", "是"}:
            return state
        orchestrator.resume(run_dir, **values)
        state = orchestrator.run(run_dir, research=True, on_event=_progress)
    return state


def _summarize(run_dir: Path, state: dict) -> int:
    """用中文呈现终态、原因、产物核对和可直接使用的继续命令。"""
    tree_path = run_dir / "research" / "tree.json"
    tree = read_json(tree_path) if tree_path.is_file() else {}
    outcome = tree.get("status")
    if state["status"] == "WAITING_HUMAN":
        print(f"\n研究暂停于「{STAGES.get(state['stage'], state['stage'])}」。")
        gate = read_json(run_dir / "gates" / orchestrator.GATE_FILES[state["stage"]])
        for check in gate["checks"]:
            if not check["ok"] and check["severity"] == "fail" and check.get("detail"):
                print(f"  {check['detail']}")
            if check["id"] == "RESEARCH-MODEL-BUDGET":
                print(f"模型设置文件  {PROJECT / '.env'}")
                print(f"配置示例      {PROJECT / '.env.example'}")
        clarification = load_clarification(run_dir)
        pending = tree.get("pending_decision")
        if clarification and clarification.get("status") == "PENDING":
            print("等待数据源确认。")
            print(f'交互终端恢复  python -m scientist_core study --resume "{run_dir}"')
            print(f'非交互提交  python -m scientist_core study --resume "{run_dir}" --dataset-answer answers.json')
        elif pending:
            print(f"等待研究路线决定  {pending['proposed_action']} · {pending['reason']}")
            if pending["proposed_action"] in {"SWITCH_HYPOTHESIS", "SPAWN_HYPOTHESIS"}:
                print(f'批准推荐路线  python -m scientist_core study --resume "{run_dir}" --decision approve')
            print(f'停止研究  python -m scientist_core study --resume "{run_dir}" --decision stop')
        elif tree.get("pending_protocol_review"):
            print(f'在交互终端继续填写协议复核表单  python -m scientist_core study --resume "{run_dir}"')
            print(f'非交互提交复核答复  python -m scientist_core study --resume "{run_dir}" --protocol-answers answers.json')
            print(f'停止研究  python -m scientist_core study --resume "{run_dir}" --decision stop')
        elif (request := _budget_request(run_dir, state)) is not None:
            _, values = request
            flags = ("--add-minutes", "--add-cost-usd", "--add-cells")
            args = " ".join(f"{flag} {amount:g}" for flag, amount in zip(flags, values.values()) if amount)
            print(f'核对预算后恢复  python -m scientist_core study --resume "{run_dir}" {args}')
        else:
            print(f'修复问题后恢复  python -m scientist_core study --resume "{run_dir}"')
    elif state["status"] == "ABORTED":
        print("\n研究已终止。", state["history"][-1].get("detail", ""))
    elif (mode := load_research_mode(run_dir)) and mode["mode"] == KNOWLEDGE:
        report = load_knowledge_report(run_dir)
        print("\n知识综合已结束。未执行实验。")
        print(f"知识报告      {run_dir / MARKDOWN_PATH}")
        if report["summary"] is not None:
            outcome = "KNOWLEDGE_READY"
        else:
            print("已记录无法由现有证据回答的问题。")
    else:
        print("\n" + OUTCOMES.get(outcome, "本次运行已结束。"))
        if tree.get("termination_reason"):
            print(tree["termination_reason"])
    report = overview_path(run_dir, state)
    if report.is_file():
        print(f"运行总览      {report}")
    print(f"完整文件夹    {run_dir}")
    counts = orchestrator.validate_artifacts(run_dir)
    print(f"已核对 {sum(counts.values())} 条已生成记录的文件格式。")
    return 0 if state["status"] == "DONE" and outcome in {
        "FEASIBILITY_COMPLETE", "INCONCLUSIVE", "CONDITIONS_LIMITED", "KNOWLEDGE_READY",
    } else 2
