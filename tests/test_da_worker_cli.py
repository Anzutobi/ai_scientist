"""End-to-end CLI tests for da-worker."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime as RealDatetime
from pathlib import Path
from typing import Mapping, Sequence
from unittest.mock import patch

from da_worker import ConfigurationError, DeepSeekConfig, LLMResponse
from da_worker.cli import (
    EXIT_CONTRACT_ERROR,
    EXIT_RUN_FAILED,
    build_parser,
    main,
)


PROJECT_ROOT = Path(__file__).resolve().parents[1]
PACKAGE_ROOT = PROJECT_ROOT / "src" / "da_worker"


class FakeLLM:
    def __init__(self, actions: Sequence[Mapping[str, object]]):
        self.actions = iter(actions)

    def complete_json(
        self, messages: Sequence[Mapping[str, str]]
    ) -> LLMResponse:
        data = dict(next(self.actions))
        return LLMResponse(
            data=data,
            content=json.dumps(data),
            model="stub-model",
            finish_reason="stop",
        )


def answer(message: str) -> dict[str, object]:
    return {"plan": "Finish.", "action": "answer", "answer": message}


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

    def test_workspace_is_optional_and_skills_default_is_bundled(self) -> None:
        args = build_parser().parse_args(
            [
                "run",
                "--question",
                "What is the trend?",
                "--dataset",
                "input.csv",
            ]
        )
        self.assertIsNone(args.workspace)
        self.assertEqual(args.skills_dir, PACKAGE_ROOT / "skills")

    def test_help_exits_successfully(self) -> None:
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            with self.assertRaises(SystemExit) as raised:
                build_parser().parse_args(["--help"])
        self.assertEqual(raised.exception.code, 0)
        self.assertIn("data-analysis worker", stdout.getvalue())

    def test_fake_backed_end_to_end_run(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            dataset = root / "input.csv"
            dataset.write_text("name,value\na,1\nb,2\n", encoding="utf-8")
            workspace = root / "workspace"
            fake = FakeLLM(
                [
                    {
                        "plan": "Summarize the dataset.",
                        "action": "run_skill",
                        "tool": "summarize_csv",
                        "arguments": {"path": "data/input.csv"},
                    },
                    {
                        "plan": "Create an output file.",
                        "action": "run_python",
                        "code": "from pathlib import Path\n"
                        "Path('analysis.txt').write_text('complete')\n",
                    },
                    answer("# CLI result"),
                ]
            )
            stdout = io.StringIO()
            stderr = io.StringIO()
            with patch(
                "da_worker.cli.DeepSeekConfig.from_env",
                return_value=DeepSeekConfig(api_key="test"),
            ), patch(
                "da_worker.cli.DeepSeekFlashClient", return_value=fake
            ), contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(
                stderr
            ):
                exit_code = main(
                    [
                        "run",
                        "--question",
                        "Summarize the dataset.",
                        "--dataset",
                        str(dataset),
                        "--workspace",
                        str(workspace),
                    ]
                )

            self.assertEqual(exit_code, 0, stderr.getvalue())
            self.assertIn("status: completed", stdout.getvalue())
            self.assertIn(f"workspace: {workspace.resolve()}", stdout.getvalue())
            self.assertIn("# CLI result", stdout.getvalue())
            self.assertEqual(
                (workspace / "answer.md").read_text(encoding="utf-8"),
                "# CLI result",
            )
            self.assertTrue((workspace / "run.json").is_file())
            self.assertTrue((workspace / "history.jsonl").is_file())
            self.assertEqual(
                (workspace / "analysis.txt").read_text(encoding="utf-8"),
                "complete",
            )

    def test_timestamped_default_workspace(self) -> None:
        class FixedDatetime:
            @classmethod
            def now(cls):
                return RealDatetime(2026, 12, 2, 10, 11, 12, 123456)

        expected = (
            PACKAGE_ROOT / "runs" / "run-20261202-101112-123456"
        )
        try:
            with tempfile.TemporaryDirectory() as temp:
                dataset = Path(temp) / "input.csv"
                dataset.write_text("x\n1\n", encoding="utf-8")
                fake = FakeLLM([answer("done")])
                with patch(
                    "da_worker.cli.DeepSeekConfig.from_env",
                    return_value=DeepSeekConfig(api_key="test"),
                ), patch(
                    "da_worker.cli.DeepSeekFlashClient", return_value=fake
                ), patch(
                    "da_worker.cli.datetime", FixedDatetime
                ), contextlib.redirect_stdout(io.StringIO()):
                    exit_code = main(
                        [
                            "run",
                            "--question",
                            "Question",
                            "--dataset",
                            str(dataset),
                        ]
                    )
                self.assertEqual(exit_code, 0)
                self.assertTrue((expected / "answer.md").is_file())
        finally:
            if expected.is_dir():
                shutil.rmtree(expected)

    def test_missing_key_returns_contract_error(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            dataset = root / "input.csv"
            dataset.write_text("x\n1\n", encoding="utf-8")
            stderr = io.StringIO()
            with patch(
                "da_worker.cli.DeepSeekConfig.from_env",
                side_effect=ConfigurationError("missing key"),
            ), contextlib.redirect_stderr(stderr):
                exit_code = main(
                    [
                        "run",
                        "--question",
                        "Question",
                        "--dataset",
                        str(dataset),
                        "--workspace",
                        str(root / "workspace"),
                    ]
                )
            self.assertEqual(exit_code, EXIT_CONTRACT_ERROR)
            self.assertIn("missing key", stderr.getvalue())

    def test_dataset_error_and_overwrite_refusal_return_contract_error(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            stderr = io.StringIO()
            config = DeepSeekConfig(api_key="test")
            with patch(
                "da_worker.cli.DeepSeekConfig.from_env",
                return_value=config,
            ), contextlib.redirect_stderr(stderr):
                exit_code = main(
                    [
                        "run",
                        "--question",
                        "Question",
                        "--dataset",
                        str(root / "missing.csv"),
                        "--workspace",
                        str(root / "workspace"),
                    ]
                )
            self.assertEqual(exit_code, EXIT_CONTRACT_ERROR)
            self.assertIn("dataset does not exist", stderr.getvalue())

            dataset = root / "input.csv"
            dataset.write_text("x\n1\n", encoding="utf-8")
            workspace = root / "nonempty"
            workspace.mkdir()
            (workspace / "old.txt").write_text("old", encoding="utf-8")
            with patch(
                "da_worker.cli.DeepSeekConfig.from_env",
                return_value=config,
            ), contextlib.redirect_stderr(stderr):
                exit_code = main(
                    [
                        "run",
                        "--question",
                        "Question",
                        "--dataset",
                        str(dataset),
                        "--workspace",
                        str(workspace),
                    ]
                )
            self.assertEqual(exit_code, EXIT_CONTRACT_ERROR)
            self.assertIn("not empty", stderr.getvalue())

    def test_action_limit_returns_run_failure(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            dataset = root / "input.csv"
            dataset.write_text("x\n1\n", encoding="utf-8")
            workspace = root / "workspace"
            fake = FakeLLM(
                [
                    {
                        "plan": "Print.",
                        "action": "run_python",
                        "code": "print('again')",
                    }
                ]
            )
            stdout = io.StringIO()
            stderr = io.StringIO()
            with patch(
                "da_worker.cli.DeepSeekConfig.from_env",
                return_value=DeepSeekConfig(api_key="test"),
            ), patch(
                "da_worker.cli.DeepSeekFlashClient", return_value=fake
            ), contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(
                stderr
            ):
                exit_code = main(
                    [
                        "run",
                        "--question",
                        "Question",
                        "--dataset",
                        str(dataset),
                        "--workspace",
                        str(workspace),
                        "--max-actions",
                        "1",
                    ]
                )
            self.assertEqual(exit_code, EXIT_RUN_FAILED)
            self.assertIn("workspace:", stdout.getvalue())
            self.assertIn("action limit", stderr.getvalue())
            self.assertTrue((workspace / "run.json").is_file())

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

    def test_missing_required_argument_exits_with_usage_error(self) -> None:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(PROJECT_ROOT / "src")
        completed = subprocess.run(
            [sys.executable, "-m", "da_worker", "run", "--dataset", "input.csv"],
            cwd=PROJECT_ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(completed.returncode, 2)
        self.assertIn("--question", completed.stderr)


if __name__ == "__main__":
    unittest.main()
