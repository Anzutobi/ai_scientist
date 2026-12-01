"""CLI tests for the da-worker package foundation."""

from __future__ import annotations

import contextlib
import io
import os
import subprocess
import sys
import unittest
from pathlib import Path

from da_worker.cli import EXIT_CONTRACT_ERROR, EXIT_NOT_IMPLEMENTED, build_parser, main


PROJECT_ROOT = Path(__file__).resolve().parents[1]


class CliTests(unittest.TestCase):
    def test_parser_accepts_documented_arguments(self) -> None:
        args = build_parser().parse_args(
            [
                "run",
                "--question",
                "What is the trend?",
                "--dataset",
                "input.csv",
                "--workspace",
                "runs/test",
                "--skills-dir",
                "custom-skills",
                "--max-actions",
                "4",
                "--execution-timeout",
                "10.5",
            ]
        )
        self.assertEqual(args.command, "run")
        self.assertEqual(args.dataset, Path("input.csv"))
        self.assertEqual(args.workspace, Path("runs/test"))
        self.assertEqual(args.skills_dir, Path("custom-skills"))
        self.assertEqual(args.max_actions, 4)
        self.assertEqual(args.execution_timeout, 10.5)

    def test_help_exits_successfully(self) -> None:
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            with self.assertRaises(SystemExit) as raised:
                build_parser().parse_args(["--help"])
        self.assertEqual(raised.exception.code, 0)
        self.assertIn("data-analysis worker", stdout.getvalue())

    def test_run_is_explicitly_not_implemented(self) -> None:
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            exit_code = main(
                [
                    "run",
                    "--question",
                    "What is the trend?",
                    "--dataset",
                    "input.csv",
                    "--workspace",
                    "runs/test",
                ]
            )
        self.assertEqual(exit_code, EXIT_NOT_IMPLEMENTED)
        self.assertIn("not available", stderr.getvalue())

    def test_invalid_contract_arguments_return_contract_error(self) -> None:
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            exit_code = main(
                [
                    "run",
                    "--question",
                    " ",
                    "--dataset",
                    "input.csv",
                    "--workspace",
                    "runs/test",
                ]
            )
        self.assertEqual(exit_code, EXIT_CONTRACT_ERROR)
        self.assertIn("question must not be empty", stderr.getvalue())

    def test_module_entrypoint_starts(self) -> None:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(PROJECT_ROOT / "src")
        completed = subprocess.run(
            [sys.executable, "-m", "da_worker", "--help"],
            cwd=PROJECT_ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("da-worker", completed.stdout)


if __name__ == "__main__":
    unittest.main()
