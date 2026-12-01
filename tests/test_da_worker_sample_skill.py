"""Integration tests for the bundled sample skill."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import da_worker
from da_worker import discover_skills


SKILLS_DIR = Path(da_worker.__file__).resolve().parent / "skills"


class SampleSkillTests(unittest.TestCase):
    def test_sample_skill_is_discovered_and_validated(self) -> None:
        registry = discover_skills(SKILLS_DIR)

        skill = registry.get_skill("sample-data-summary")
        self.assertIsNotNone(skill)
        tool = registry.get_tool("summarize_csv")
        self.assertIsNotNone(tool)
        self.assertTrue(tool.script_path.is_file())
        self.assertEqual(tool.script, "scripts/summarize_csv.py")

    def test_sample_tool_summarizes_csv_in_workspace(self) -> None:
        registry = discover_skills(SKILLS_DIR)
        tool = registry.get_tool("summarize_csv")
        self.assertIsNotNone(tool)

        with tempfile.TemporaryDirectory() as temp:
            workspace = Path(temp)
            data_dir = workspace / "data"
            data_dir.mkdir()
            (data_dir / "example.csv").write_text(
                "region,amount\n"
                "east,10\n"
                "west,12\n"
                "north,8\n",
                encoding="utf-8",
            )
            completed = subprocess.run(
                [sys.executable, str(tool.script_path)],
                cwd=workspace,
                input=json.dumps(
                    {
                        "arguments": {
                            "path": "data/example.csv",
                            "preview_rows": 2,
                        }
                    }
                ),
                text=True,
                capture_output=True,
                timeout=10,
                check=False,
            )

        self.assertEqual(completed.returncode, 0, completed.stderr)
        result = json.loads(completed.stdout)
        self.assertTrue(result["ok"])
        self.assertEqual(result["row_count"], 3)
        self.assertEqual(result["columns"], ["region", "amount"])
        self.assertEqual(
            result["preview"],
            [
                {"region": "east", "amount": "10"},
                {"region": "west", "amount": "12"},
            ],
        )

    def test_sample_tool_rejects_paths_outside_workspace(self) -> None:
        registry = discover_skills(SKILLS_DIR)
        tool = registry.get_tool("summarize_csv")
        self.assertIsNotNone(tool)

        with tempfile.TemporaryDirectory() as temp:
            completed = subprocess.run(
                [sys.executable, str(tool.script_path)],
                cwd=temp,
                input=json.dumps(
                    {"arguments": {"path": "../outside.csv"}}
                ),
                text=True,
                capture_output=True,
                timeout=10,
                check=False,
            )

        self.assertEqual(completed.returncode, 2)
        result = json.loads(completed.stdout)
        self.assertFalse(result["ok"])
        self.assertIn("escapes the workspace", result["error"])


if __name__ == "__main__":
    unittest.main()
