"""Declared skill-script executor tests."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import da_worker
from da_worker import (
    ExecutionError,
    RunPythonAction,
    RunSkillAction,
    SkillExecutor,
    discover_skills,
)


def write_skill(root: Path, name: str, tools: str) -> tuple[Path, Path]:
    skill_dir = root / name
    (skill_dir / "scripts").mkdir(parents=True)
    skill_file = skill_dir / "SKILL.md"
    skill_file.write_text(
        "---\n"
        f"name: {name}\n"
        "description: Temporary executor fixture.\n"
        "tools:\n"
        f"{tools}"
        "---\n"
        "# Fixture\n\nRun the declared fixture tool.\n",
        encoding="utf-8",
    )
    return skill_dir, skill_file


class SkillExecutorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        (self.workspace / "data").mkdir()
        (self.workspace / "data" / "sample.csv").write_text(
            "region,amount\neast,10\nwest,12\n", encoding="utf-8"
        )

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_bundled_csv_tool_receives_json_and_returns_json(self) -> None:
        skills_dir = Path(da_worker.__file__).resolve().parent / "skills"
        registry = discover_skills(skills_dir)
        action = RunSkillAction(
            "Summarize dataset",
            "summarize_csv",
            {"path": "data/sample.csv", "preview_rows": 1},
        )

        result = SkillExecutor(registry).execute(
            action, workspace=self.workspace
        )

        self.assertTrue(result.ok)
        output = json.loads(result.stdout)
        self.assertEqual(output["row_count"], 2)
        self.assertEqual(output["columns"], ["region", "amount"])
        self.assertEqual(output["preview"], [{"region": "east", "amount": "10"}])
        artifact = result.artifact_dir
        self.assertTrue((artifact / "action.json").is_file())
        self.assertTrue((artifact / "input.json").is_file())
        self.assertTrue((artifact / "tool.json").is_file())
        self.assertTrue((artifact / "stdout.txt").is_file())
        self.assertTrue((artifact / "stderr.txt").is_file())
        self.assertTrue((artifact / "result.json").is_file())
        self.assertEqual(
            json.loads((artifact / "input.json").read_text(encoding="utf-8")),
            {
                "arguments": {
                    "path": "data/sample.csv",
                    "preview_rows": 1,
                }
            },
        )
        tool_metadata = json.loads(
            (artifact / "tool.json").read_text(encoding="utf-8")
        )
        self.assertEqual(tool_metadata["skill"], "sample-data-summary")
        self.assertEqual(tool_metadata["tool"], "summarize_csv")

    def test_plain_text_tool_receives_stdin_and_runs_in_workspace(self) -> None:
        skills_dir = self.root / "skills"
        skill_dir = skills_dir / "fixture-skill"
        script = skill_dir / "scripts" / "echo.py"
        script.parent.mkdir(parents=True)
        skill_dir.joinpath("SKILL.md").write_text(
            "---\n"
            "name: fixture-skill\n"
            "description: Executor fixture.\n"
            "tools:\n"
            "  - name: echo_arguments\n"
            "    description: Echo arguments.\n"
            "    script: scripts/echo.py\n"
            "---\n"
            "# Instructions\n\nEcho the invocation.\n",
            encoding="utf-8",
        )
        script.write_text(
            "import json, os\n"
            "from pathlib import Path\n"
            "payload = json.load(__import__('sys').stdin)\n"
            "Path('skill-result.json').write_text(json.dumps(payload))\n"
            "print('plain-text-output')\n"
            "print(Path.cwd().resolve())\n",
            encoding="utf-8",
        )
        registry = discover_skills(skills_dir)

        result = SkillExecutor(registry).execute(
            RunSkillAction("Echo", "echo_arguments", {"value": 7}),
            workspace=self.workspace,
        )

        self.assertTrue(result.ok)
        self.assertIn("plain-text-output", result.stdout)
        self.assertIn(str(self.workspace.resolve()), result.stdout)
        self.assertEqual(
            json.loads(
                (self.workspace / "skill-result.json").read_text(
                    encoding="utf-8"
                )
            ),
            {"arguments": {"value": 7}},
        )

    def test_nonzero_exit_and_timeout_are_reported(self) -> None:
        skills_dir = self.root / "skills"
        write_skill(
            skills_dir,
            "failure-skill",
            (
                "  - name: fail_tool\n"
                "    description: Fail.\n"
                "    script: scripts/fail.py\n"
                "  - name: slow_tool\n"
                "    description: Wait.\n"
                "    script: scripts/slow.py\n"
            ),
        )
        (skills_dir / "failure-skill" / "scripts" / "fail.py").write_text(
            "import sys\nprint('failed', file=sys.stderr)\nraise SystemExit(4)\n",
            encoding="utf-8",
        )
        (skills_dir / "failure-skill" / "scripts" / "slow.py").write_text(
            "import time\nprint('started', flush=True)\ntime.sleep(10)\n",
            encoding="utf-8",
        )
        registry = discover_skills(skills_dir)

        failed = SkillExecutor(registry).execute(
            RunSkillAction("Fail", "fail_tool"), workspace=self.workspace
        )
        timed_out = SkillExecutor(
            registry, timeout_seconds=0.2
        ).execute(
            RunSkillAction("Wait", "slow_tool"), workspace=self.workspace
        )

        self.assertFalse(failed.ok)
        self.assertEqual(failed.exit_code, 4)
        self.assertIn("failed", failed.stderr)
        self.assertFalse(timed_out.ok)
        self.assertTrue(timed_out.timed_out)
        self.assertIn("timed out", timed_out.stderr)

    def test_output_truncation_and_credentials_are_handled(self) -> None:
        skills_dir = self.root / "skills"
        skill_dir, _ = write_skill(
            skills_dir,
            "output-skill",
            (
                "  - name: output_tool\n"
                "    description: Produce output.\n"
                "    script: scripts/output.py\n"
            ),
        )
        (skill_dir / "scripts" / "output.py").write_text(
            "print('HEAD' + 'x' * 20000 + 'TAIL')\n",
            encoding="utf-8",
        )
        registry = discover_skills(skills_dir)
        with patch.dict(
            os.environ, {"DEEPSEEK_API_KEY": "hidden-key"}, clear=False
        ):
            result = SkillExecutor(
                registry, max_output_chars=300
            ).execute(
                RunSkillAction("Output", "output_tool"),
                workspace=self.workspace,
            )

        self.assertTrue(result.ok)
        self.assertIn("HEAD", result.stdout)
        self.assertIn("TAIL", result.stdout)
        self.assertIn("output truncated", result.stdout)
        self.assertLessEqual(len(result.stdout), 300)
        self.assertGreater(
            (result.artifact_dir / "stdout.txt").stat().st_size, 20000
        )

        environment_script = skill_dir / "scripts" / "environment.py"
        environment_script.write_text(
            "import os\nprint(os.environ.get('DEEPSEEK_API_KEY', 'missing'))\n",
            encoding="utf-8",
        )
        skill_file = skill_dir / "SKILL.md"
        text = skill_file.read_text(encoding="utf-8").replace(
            "  - name: output_tool\n"
            "    description: Produce output.\n"
            "    script: scripts/output.py\n",
            "  - name: output_tool\n"
            "    description: Produce output.\n"
            "    script: scripts/output.py\n"
            "  - name: environment_tool\n"
            "    description: Inspect environment.\n"
            "    script: scripts/environment.py\n",
        )
        skill_file.write_text(text, encoding="utf-8")
        registry = discover_skills(skills_dir)
        with patch.dict(
            os.environ, {"DEEPSEEK_API_KEY": "hidden-key"}, clear=False
        ):
            environment_result = SkillExecutor(registry).execute(
                RunSkillAction("Environment", "environment_tool"),
                workspace=self.workspace,
            )
        self.assertEqual(environment_result.stdout.strip(), "missing")

    def test_missing_script_after_discovery_returns_failure(self) -> None:
        skills_dir = self.root / "skills"
        skill_dir, _ = write_skill(
            skills_dir,
            "missing-script",
            (
                "  - name: removed_tool\n"
                "    description: Script will be removed.\n"
                "    script: scripts/removed.py\n"
            ),
        )
        script = skill_dir / "scripts" / "removed.py"
        script.write_text("print('present')\n", encoding="utf-8")
        registry = discover_skills(skills_dir)
        script.unlink()

        result = SkillExecutor(registry).execute(
            RunSkillAction("Run removed", "removed_tool"),
            workspace=self.workspace,
        )

        self.assertFalse(result.ok)
        self.assertNotEqual(result.exit_code, 0)
        self.assertTrue(result.stderr)

    def test_missing_interpreter_returns_structured_failure(self) -> None:
        skills_dir = self.root / "skills"
        skill_dir, _ = write_skill(
            skills_dir,
            "interpreter-skill",
            (
                "  - name: normal_tool\n"
                "    description: Normal tool.\n"
                "    script: scripts/normal.py\n"
            ),
        )
        (skill_dir / "scripts" / "normal.py").write_text(
            "print('ok')\n", encoding="utf-8"
        )
        registry = discover_skills(skills_dir)
        result = SkillExecutor(
            registry, python_executable=self.root / "missing-python"
        ).execute(
            RunSkillAction("Run", "normal_tool"), workspace=self.workspace
        )

        self.assertFalse(result.ok)
        self.assertIsNone(result.exit_code)
        self.assertIn("could not start Python", result.stderr)

    def test_invalid_requests_raise(self) -> None:
        with self.assertRaisesRegex(ExecutionError, "SkillRegistry"):
            SkillExecutor("not-a-registry")

        registry = discover_skills(self.root / "empty-skills")
        executor = SkillExecutor(registry)
        with self.assertRaisesRegex(ExecutionError, "unknown skill tool"):
            executor.execute(
                RunSkillAction("Unknown", "missing_tool"),
                workspace=self.workspace,
            )
        with self.assertRaisesRegex(ExecutionError, "run_skill"):
            executor.execute(
                RunPythonAction("Wrong", "print('x')"),
                workspace=self.workspace,
            )

    def test_nonserializable_arguments_raise(self) -> None:
        skills_dir = self.root / "skills"
        skill_dir, _ = write_skill(
            skills_dir,
            "args-skill",
            (
                "  - name: args_tool\n"
                "    description: Arguments tool.\n"
                "    script: scripts/args.py\n"
            ),
        )
        (skill_dir / "scripts" / "args.py").write_text(
            "print('ok')\n", encoding="utf-8"
        )
        registry = discover_skills(skills_dir)
        action = RunSkillAction(
            "Invalid arguments", "args_tool", {"value": object()}
        )

        with self.assertRaisesRegex(ExecutionError, "persist skill invocation"):
            SkillExecutor(registry).execute(
                action, workspace=self.workspace
            )


if __name__ == "__main__":
    unittest.main()
