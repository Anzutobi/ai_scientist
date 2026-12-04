"""Command-line interface for da-worker."""

from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path
from typing import Optional, Sequence

from .configuration import ConfigurationError, DeepSeekConfig
from .contracts import ContractError, RunRequest, RunStatus
from .executor import ExecutionError, PythonExecutor, SkillExecutor
from .generator import DeepSeekGenerator, GeneratorError
from .llm import DeepSeekFlashClient, LLMError
from .loop import DispatchingExecutor, LoopError
from .prompting import PromptError
from .reviewer import ReviewerError
from .skill_registry import SkillError, discover_skills
from .worker import DataAnalysisWorker, FinalizationError
from .workspace import WorkspaceError, prepare_workspace

EXIT_RUN_FAILED = 1
EXIT_CONTRACT_ERROR = 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="da-worker",
        description="Minimal data-analysis worker framework.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    run_parser = subparsers.add_parser(
        "run", help="run one data-analysis attempt"
    )
    run_parser.add_argument("--question", required=True, help="analysis question")
    run_parser.add_argument(
        "--dataset", required=True, type=Path, help="dataset file or directory"
    )
    run_parser.add_argument(
        "--workspace",
        type=Path,
        default=None,
        help="run workspace (default: da_worker/runs/run-<timestamp>)",
    )
    run_parser.add_argument(
        "--skills-dir",
        type=Path,
        default=Path(__file__).resolve().parent / "skills",
        help="directory containing skill folders (default: bundled skills)",
    )
    run_parser.add_argument(
        "--max-actions",
        type=int,
        default=8,
        help="maximum generator/executor actions (default: 8)",
    )
    run_parser.add_argument(
        "--execution-timeout",
        type=float,
        default=60.0,
        help="per-execution timeout in seconds (default: 60)",
    )
    run_parser.set_defaults(handler=_cmd_run)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.handler(args))
    except (
        ConfigurationError,
        ContractError,
        ExecutionError,
        FinalizationError,
        GeneratorError,
        LLMError,
        LoopError,
        OSError,
        PromptError,
        ReviewerError,
        SkillError,
        WorkspaceError,
    ) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_CONTRACT_ERROR


def _cmd_run(args: argparse.Namespace) -> int:
    config = DeepSeekConfig.from_env()
    skills = discover_skills(args.skills_dir)

    workspace = args.workspace
    if workspace is None:
        timestamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        workspace = (
            Path(__file__).resolve().parent / "runs" / f"run-{timestamp}"
        )

    request = RunRequest(
        question=args.question,
        dataset=args.dataset,
        workspace=workspace,
        skills_dir=args.skills_dir,
        max_actions=args.max_actions,
        timeout_seconds=args.execution_timeout,
    )
    prepared = prepare_workspace(request)
    executor = DispatchingExecutor(
        PythonExecutor(timeout_seconds=request.timeout_seconds),
        SkillExecutor(
            skills,
            timeout_seconds=request.timeout_seconds,
        ),
    )
    worker = DataAnalysisWorker(
        generator=DeepSeekGenerator(DeepSeekFlashClient(config)),
        executor=executor,
    )
    result = worker.run(request, prepared, skills)

    print(f"workspace: {result.workspace}")
    if result.status is RunStatus.COMPLETED:
        if result.answer_path is None:
            raise FinalizationError("completed run has no answer path")
        print("status: completed")
        print(f"answer: {result.answer_path}")
        print()
        print(result.answer_path.read_text(encoding="utf-8"))
        return 0

    print("status: failed", file=sys.stderr)
    if result.error:
        print(f"error: {result.error}", file=sys.stderr)
    return EXIT_RUN_FAILED
