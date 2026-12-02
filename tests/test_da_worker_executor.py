"""Generated Python executor tests."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from da_worker import (
    ExecutionError,
    PythonExecutor,
    RunPythonAction,
    RunSkillAction,
)


class PythonExecutorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        (self.workspace / "data").mkdir()
        (self.workspace / "data" / "input.csv").write_text(
            "a,b\n1,2\n", encoding="utf-8"
        )

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_success_persists_code_logs_and_result(self) -> None:
        action = RunPythonAction(
            "Inspect and write",
            (
                "from pathlib import Path\n"
                "content = Path('data/input.csv').read_text()\n"
                "Path('analysis.txt').write_text(content.upper())\n"
                "print('rows inspected')\n"
            ),
        )

        result = PythonExecutor().execute(action, workspace=self.workspace)

        self.assertTrue(result.ok)
        self.assertEqual(result.exit_code, 0)
        self.assertIn("rows inspected", result.stdout)
        self.assertIsNotNone(result.artifact_dir)
        artifact = result.artifact_dir
        self.assertTrue((artifact / "action.json").is_file())
        self.assertTrue((artifact / "code.py").is_file())
        self.assertTrue((artifact / "stdout.txt").is_file())
        self.assertTrue((artifact / "stderr.txt").is_file())
        self.assertTrue((artifact / "result.json").is_file())
        self.assertEqual(
            (self.workspace / "analysis.txt").read_text(encoding="utf-8"),
            "A,B\n1,2\n",
        )
        persisted = json.loads(
            (artifact / "result.json").read_text(encoding="utf-8")
        )
        self.assertTrue(persisted["ok"])
        self.assertEqual(persisted["artifact_dir"], str(artifact))

    def test_nonzero_exit_returns_output_and_code(self) -> None:
        action = RunPythonAction(
            "Fail",
            (
                "import sys\n"
                "print('partial output')\n"
                "print('failure detail', file=sys.stderr)\n"
                "raise SystemExit(3)\n"
            ),
        )

        result = PythonExecutor().execute(action, workspace=self.workspace)

        self.assertFalse(result.ok)
        self.assertEqual(result.exit_code, 3)
        self.assertIn("partial output", result.stdout)
        self.assertIn("failure detail", result.stderr)
        self.assertFalse(result.timed_out)

    def test_timeout_terminates_process(self) -> None:
        action = RunPythonAction(
            "Wait forever",
            "import time\nprint('started', flush=True)\ntime.sleep(10)\n",
        )

        result = PythonExecutor(timeout_seconds=0.2).execute(
            action, workspace=self.workspace
        )

        self.assertFalse(result.ok)
        self.assertTrue(result.timed_out)
        self.assertIn("started", result.stdout)
        self.assertIn("timed out", result.stderr)

    def test_missing_interpreter_returns_structured_failure(self) -> None:
        executor = PythonExecutor(
            python_executable=self.root / "missing-python"
        )
        result = executor.execute(
            RunPythonAction("Run", "print('never runs')"),
            workspace=self.workspace,
        )

        self.assertFalse(result.ok)
        self.assertIsNone(result.exit_code)
        self.assertIn("could not start Python", result.stderr)
        self.assertTrue((result.artifact_dir / "result.json").is_file())

    def test_returned_output_is_bounded_but_full_logs_are_kept(self) -> None:
        action = RunPythonAction(
            "Produce output",
            (
                "print('HEAD' + 'x' * 20000 + 'TAIL')\n"
                "import sys\n"
                "print('ERRHEAD' + 'y' * 20000 + 'ERRTAIL', file=sys.stderr)\n"
            ),
        )

        result = PythonExecutor(max_output_chars=300).execute(
            action, workspace=self.workspace
        )

        self.assertTrue(result.ok)
        self.assertIn("HEAD", result.stdout)
        self.assertIn("TAIL", result.stdout)
        self.assertIn("ERRHEAD", result.stderr)
        self.assertIn("ERRTAIL", result.stderr)
        self.assertIn("output truncated", result.stdout)
        self.assertLessEqual(len(result.stdout), 300)
        self.assertLessEqual(len(result.stderr), 300)
        self.assertGreater(
            (result.artifact_dir / "stdout.txt").stat().st_size, 20000
        )
        self.assertGreater(
            (result.artifact_dir / "stderr.txt").stat().st_size, 20000
        )

    def test_credentials_are_removed_from_child_environment(self) -> None:
        action = RunPythonAction(
            "Inspect environment",
            (
                "import os\n"
                "print(os.environ.get('DEEPSEEK_API_KEY', 'missing'))\n"
                "print(os.environ.get('SERVICE_TOKEN', 'missing'))\n"
                "print(os.environ.get('SAFE_VISIBLE', 'missing'))\n"
                "print(os.environ.get('TOKENIZERS_PARALLELISM', 'missing'))\n"
            ),
        )
        with patch.dict(
            os.environ,
            {
                "DEEPSEEK_API_KEY": "secret-api-key",
                "SERVICE_TOKEN": "secret-token",
                "SAFE_VISIBLE": "visible",
                "TOKENIZERS_PARALLELISM": "false",
            },
            clear=False,
        ):
            result = PythonExecutor().execute(
                action, workspace=self.workspace
            )

        self.assertTrue(result.ok)
        self.assertNotIn("secret-api-key", result.stdout)
        self.assertNotIn("secret-token", result.stdout)
        self.assertIn("visible", result.stdout)
        self.assertIn("false", result.stdout)

    def test_execution_artifacts_are_unique(self) -> None:
        executor = PythonExecutor()
        action = RunPythonAction("Run", "print('ok')")

        first = executor.execute(action, workspace=self.workspace)
        second = executor.execute(action, workspace=self.workspace)

        self.assertNotEqual(first.artifact_dir, second.artifact_dir)

    def test_invalid_actions_and_workspaces_raise(self) -> None:
        executor = PythonExecutor()
        with self.assertRaisesRegex(ExecutionError, "run_python"):
            executor.execute(
                RunSkillAction("Run tool", "inspect"),
                workspace=self.workspace,
            )
        with self.assertRaisesRegex(ExecutionError, "not a directory"):
            executor.execute(
                RunPythonAction("Run", "print('x')"),
                workspace=self.root / "missing",
            )

    def test_artifact_allocation_failure_raises(self) -> None:
        with patch(
            "da_worker.executor.tempfile.mkdtemp",
            side_effect=OSError("disk full"),
        ):
            with self.assertRaisesRegex(ExecutionError, "allocate"):
                PythonExecutor().execute(
                    RunPythonAction("Run", "print('x')"),
                    workspace=self.workspace,
                )

    def test_invalid_executor_configuration(self) -> None:
        cases = (
            {"timeout_seconds": 0},
            {"timeout_seconds": float("inf")},
            {"max_output_chars": 0},
            {"max_output_chars": True},
            {"python_executable": ""},
        )
        for kwargs in cases:
            with self.subTest(kwargs=kwargs), self.assertRaises(ExecutionError):
                PythonExecutor(**kwargs)


if __name__ == "__main__":
    unittest.main()
