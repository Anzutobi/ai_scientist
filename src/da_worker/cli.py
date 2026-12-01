"""Command-line interface for da-worker."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Optional, Sequence

from .contracts import ContractError, RunRequest

EXIT_CONTRACT_ERROR = 2
EXIT_NOT_IMPLEMENTED = 3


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
        required=True,
        help="new directory in which to prepare the run",
    )
    run_parser.add_argument(
        "--skills-dir",
        type=Path,
        default=Path("skills"),
        help="directory containing skill folders (default: skills)",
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
    except ContractError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_CONTRACT_ERROR


def _cmd_run(args: argparse.Namespace) -> int:
    RunRequest(
        question=args.question,
        dataset=args.dataset,
        workspace=args.workspace,
        skills_dir=args.skills_dir,
        max_actions=args.max_actions,
        timeout_seconds=args.execution_timeout,
    )
    print(
        "error: da-worker run is not available until the runtime milestones",
        file=sys.stderr,
    )
    return EXIT_NOT_IMPLEMENTED
