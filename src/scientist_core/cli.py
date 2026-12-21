# -*- coding: utf-8 -*-
"""命令行入口：init / run / resume / inspect。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Optional, Sequence

from . import orchestrator
from .capabilities.query_planner import plan_query
from .capabilities.ranking import rank_papers
from .capabilities.search import save_search, search_all
from .capabilities.skills import list_skills, load_skill
from .capabilities.translate import translate_to_english
from .contracts.loader import ContractError, read_json
from .stages.registry import build_registry


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="scientist_core", description="AI Scientist 状态机骨架")
    sub = parser.add_subparsers(dest="command", required=True)

    study = sub.add_parser("study", help="交互填写研究问题并启动研究")
    study_input = study.add_mutually_exclusive_group()
    study_input.add_argument("--resume", type=Path, help="继续或查看已有研究文件夹")
    study_input.add_argument("--from-knowledge", type=Path, help="沿用已完成知识报告的文献建立实证研究")
    study.add_argument("--data", type=Path, help="为新任务选取本机 CSV、JSON 或 JSONL 数据文件")
    study.add_argument("--decision", choices=("approve", "stop", "supervision-reviewed", "protocol-reviewed"),
                       help="批准备选方向、停止研究，或声明已完成人工 Supervisor/Protocol 复核")
    study.add_argument("--add-minutes", type=float, default=0,
                       help="恢复研究前追加墙钟预算分钟数")
    study.add_argument("--add-cost-usd", type=float, default=0,
                       help="恢复研究前追加模型费用预算")
    study.add_argument("--add-cells", type=int, default=0,
                       help="恢复研究前追加配对实验单元预算")
    study.add_argument("--protocol-answers", type=Path,
                       help="无交互终端时，用与复核表单同构的 JSON 文件提交人工复核答复")
    study.add_argument("--dataset-answer", type=Path,
                       help="无交互终端时，提交数据约束歧义的确认答复 JSON")
    study.set_defaults(func=cmd_study)

    demo = sub.add_parser("demo", help="运行内置或模型生成的本地训练示例")
    demo.add_argument("dataset", nargs="?", choices=("iris", "diabetes", "generated", "pretrained"), default="iris", help="示例数据集")
    demo.add_argument("--output", type=Path, help="示例结果保存目录，默认在项目的 runs/demo 下")
    demo.set_defaults(func=cmd_demo)

    p_init = sub.add_parser("init", help="校验 task 并创建 run 目录")
    p_init.add_argument("--task", type=Path, required=True, help="task.yaml 路径")
    p_init.add_argument("--runs-root", type=Path, default=Path("runs"), help="run 根目录")
    p_init.set_defaults(func=cmd_init)

    p_run = sub.add_parser("run", help="推进文献检索或可行性研究")
    p_run.add_argument("--run", type=Path, required=True, help="run 目录")
    p_run.add_argument("--max-steps", type=int, default=100, help="防止死循环")
    p_run.add_argument("--verbose", action="store_true", help="打印每个阶段的结果")
    p_run.add_argument("--offline", action="store_true", help="使用空阶段，不联网检索")
    p_run.add_argument("--research", action="store_true", help="运行完整可行性研究，终止于 EXP")
    p_run.set_defaults(func=cmd_run)

    p_resume = sub.add_parser("resume", help="人工确认后继续")
    p_resume.add_argument("--run", type=Path, required=True, help="run 目录")
    p_resume.set_defaults(func=cmd_resume)

    p_inspect = sub.add_parser("inspect", help="查看当前状态与 gate 结果")
    p_inspect.add_argument("run_dir", type=Path, help="run 目录")
    p_inspect.set_defaults(func=cmd_inspect)

    p_validate = sub.add_parser("validate", help="按 schemas/ 校验 run 产物")
    p_validate.add_argument("--run", type=Path, required=True, help="run 目录")
    p_validate.set_defaults(func=cmd_validate)

    p_serve = sub.add_parser("serve", help="启动本地 Web 控制台")
    p_serve.add_argument("--runs-root", type=Path, default=Path("runs"), help="run 根目录")
    p_serve.add_argument("--host", default="127.0.0.1", help="监听地址（默认仅本机）")
    p_serve.add_argument("--port", type=int, default=8800, help="监听端口")
    p_serve.add_argument("--open", action="store_true", help="启动后打开默认浏览器")
    p_serve.set_defaults(func=cmd_serve)

    p_search = sub.add_parser("search", help="检索 OpenAlex / arXiv")
    p_search.add_argument("--query", required=True, help="研究问题或关键词")
    p_search.add_argument("--limit", type=int, default=10, help="每个源的条数")
    p_search.add_argument("--sources", default="openalex,arxiv", help="逗号分隔的检索源")
    p_search.add_argument("--timeout", type=float, default=30.0, help="单次请求超时（秒）")
    p_search.add_argument(
        "--translator",
        default="auto",
        choices=("auto", "google", "mymemory", "none"),
        help="中文查询翻译方式；none 表示不翻译",
    )
    p_search.add_argument(
        "--planner",
        default="auto",
        choices=("auto", "llm", "rules"),
        help="检索计划生成方式；auto 在配置了 LLM 时使用 LLM",
    )
    p_search.add_argument("--out", type=Path, default=None, help="保存目录（可选）")
    p_search.set_defaults(func=cmd_search)

    p_skills = sub.add_parser("skills", help="查看已加载的技能")
    p_skills.add_argument("action", choices=("list", "show"))
    p_skills.add_argument("name", nargs="?", help="show 时的技能名")
    p_skills.set_defaults(func=cmd_skills)

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")  # Windows 控制台默认 GBK
    except Exception:
        pass

    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args))
    except (ContractError, orchestrator.OrchestratorError, FileNotFoundError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


def cmd_init(args: argparse.Namespace) -> int:
    run_dir = orchestrator.create_run(args.task, args.runs_root)
    print(f"created {run_dir}")
    return 0


def cmd_study(args: argparse.Namespace) -> int:
    """通过中文访谈启动或恢复研究。"""
    from .study_cli import start

    return start(args.resume, data=args.data, from_knowledge=args.from_knowledge, decision=args.decision,
                 additional_wall_minutes=args.add_minutes, additional_cost_usd=args.add_cost_usd,
                 additional_experiment_cells=args.add_cells, protocol_answers=args.protocol_answers,
                 dataset_answer=args.dataset_answer)


def cmd_demo(args: argparse.Namespace) -> int:
    """运行内置离线示例并打印总览位置。"""
    from .research.demo import run_demo

    return run_demo(args.dataset, args.output)


def cmd_run(args: argparse.Namespace) -> int:
    on_event = _print_progress if args.verbose else None
    if args.research and args.offline:
        raise orchestrator.OrchestratorError("--research 与 --offline 不能同时使用")
    registry = build_registry(live=not args.offline, research=args.research)
    state = orchestrator.run(
        args.run, registry=registry, max_steps=args.max_steps, on_event=on_event,
        research=args.research,
    )
    _print_state(state)
    research_status = None
    if args.research and (args.run / "research" / "tree.json").is_file():
        research_status = read_json(args.run / "research" / "tree.json").get("status")
        print(f"research={research_status}")
    if args.research:
        from .research.layout import overview_path

        report = overview_path(args.run, state).resolve()
        if report.is_file():
            print(f"运行总览      {report}")
    if state["status"] == "WAITING_HUMAN":
        print(f"waiting for human; run: scientist_core resume --run {args.run}")
    return 2 if args.research and (
        state["status"] != "DONE" or research_status != "FEASIBILITY_COMPLETE"
    ) else 0


def cmd_resume(args: argparse.Namespace) -> int:
    state = orchestrator.resume(args.run)
    print("resumed")
    _print_state(state)
    return 0


def cmd_inspect(args: argparse.Namespace) -> int:
    summary = orchestrator.inspect(args.run_dir)
    state = summary["state"]
    print(f"run:    {state['run_id']}")
    print(f"stage:  {state['stage']}")
    print(f"status: {state['status']}")
    print(f"attempts: {json.dumps(state['attempts'], ensure_ascii=False, sort_keys=True)}")
    print("gates:")
    for gate in summary["gates"]:
        print(f"  {gate['file']:<16} {gate['stage']:<7} {gate['verdict']}")
    print("history (last 5):")
    for entry in summary["history_tail"]:
        print(f"  {entry.get('at')}  {entry.get('stage'):<8} {entry.get('event')}")
    return 0


def cmd_validate(args: argparse.Namespace) -> int:
    counts = orchestrator.validate_artifacts(args.run)
    if not counts:
        print("no artifacts to validate")
        return 0
    for name in sorted(counts):
        print(f"{name:<8} {counts[name]} item(s)")
    print("schema validation: OK")
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    from .web.server import serve

    serve(args.runs_root, host=args.host, port=args.port, open_browser=args.open)
    return 0


def cmd_search(args: argparse.Namespace) -> int:
    sources = tuple(item.strip().lower() for item in args.sources.split(",") if item.strip())
    unknown = sorted(set(sources) - {"openalex", "arxiv"})
    if unknown:
        print(f"error: unknown source(s): {', '.join(unknown)}", file=sys.stderr)
        return 2

    translator = (
        None
        if args.translator == "none"
        else lambda text, timeout: translate_to_english(
            text, provider=args.translator, timeout=timeout
        )
    )
    plan = plan_query(args.query, planner=args.planner, translator=translator)
    print(f"query:  {args.query}")
    print(f"plan:   {plan.provider}")
    if plan.query_en and plan.query_en != args.query:
        print(f"english: {plan.query_en}")
    if plan.keywords:
        print(f"keywords: {', '.join(plan.keywords)}")
    if plan.error:
        print(f"warning: planner fallback: {plan.error}", file=sys.stderr)

    source_queries = {
        "openalex": plan.openalex_queries or [plan.openalex_query],
        "arxiv": plan.arxiv_queries,
    }
    report = search_all(
        args.query,
        args.limit,
        sources=sources,
        timeout=args.timeout,
        translate=False,
        query_en=plan.query_en,
        source_queries=source_queries,
    )
    print(f"counts: {report.counts}")
    print(
        f"queries: openalex={len(source_queries['openalex'])}, "
        f"arxiv={len(source_queries['arxiv'])}"
    )

    ranked = rank_papers(
        report.papers, plan.keywords, plan.openalex_queries + plan.arxiv_queries
    )
    for index, (score, paper) in enumerate(ranked, start=1):
        print(f"[{index}] {paper.year or '----'} {paper.source:<8} {paper.title}  (rel={score:.2f})")
        print(f"    {paper.url}")

    for name, error in report.errors.items():
        print(f"warning: {name}: {error}", file=sys.stderr)

    if args.out:
        for name, path in save_search(report, args.out).items():
            print(f"saved {name}: {path}")

    if not report.papers and report.errors:
        return 2
    return 0


def cmd_skills(args: argparse.Namespace) -> int:
    if args.action == "list":
        items = list_skills()
        if not items:
            print("no skills found")
            return 0
        for skill in items:
            print(f"{skill.name:<22} {skill.description[:100]}")
        return 0

    if not args.name:
        print("error: skills show requires a name", file=sys.stderr)
        return 2
    skill = load_skill(args.name)
    if skill is None:
        print(f"error: skill not found: {args.name}", file=sys.stderr)
        return 2
    print(f"path: {skill.path}")
    print(f"name: {skill.name}")
    print(f"description: {skill.description}")
    print()
    print(skill.body)
    return 0


def _print_state(state: dict) -> None:
    print(f"stage={state['stage']} status={state['status']}")


def _print_progress(event: dict) -> None:
    """--verbose 的阶段输出。"""
    if event["type"] == "abort":
        print(f"[abort] {event['reason']}")
        return
    if event["type"] == "supplement":
        print(f"[plan] insufficient evidence -> targeted reading round {event['round']}")
        return
    if event["type"] == "deep_read":
        print(f"[plan] sufficient evidence -> deep reading round {event['round']} (methods/design)")
        return
    if event["type"] != "stage":
        return

    total = len(orchestrator.STAGES)
    index = orchestrator.STAGES.index(event["stage"]) + 1
    line = f"[{index}/{total}] {event['stage']:<7} {event['verdict']:<4}"
    if event.get("attempt") and event["verdict"] == "FAIL":
        line += f" attempt {event['attempt']}/{event['max_attempts']}"
    if event.get("status") == "WAITING_HUMAN" and event["verdict"] != "WAITING_HUMAN":
        line += " -> WAITING_HUMAN"
    print(line)


if __name__ == "__main__":
    raise SystemExit(main())
