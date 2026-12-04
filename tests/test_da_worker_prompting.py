"""Generator prompt-context tests."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import da_worker
from da_worker import (
    PreparedWorkspace,
    PromptError,
    PromptLimits,
    RunRequest,
    SkillRegistry,
    build_generator_messages,
    discover_skills,
    prepare_workspace,
)


class PromptTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        source = root / "input.csv"
        source.write_text("a,b\n1,2\n", encoding="utf-8")
        self.request = RunRequest(
            question="Which column is larger?",
            dataset=source,
            workspace=root / "run",
        )
        self.prepared = prepare_workspace(self.request)
        skills_dir = Path(da_worker.__file__).resolve().parent / "skills"
        self.skills = discover_skills(skills_dir)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_builds_system_and_user_messages(self) -> None:
        messages = build_generator_messages(
            self.request, self.prepared, self.skills
        )

        self.assertEqual([message["role"] for message in messages], ["system", "user"])
        system = messages[0]["content"]
        user = messages[1]["content"]
        self.assertIn('"action": "run_python"', system)
        self.assertIn('"action": "run_skill"', system)
        self.assertIn('"action": "answer"', system)
        self.assertIn("sample-data-summary", system)
        self.assertIn("summarize_csv", system)
        self.assertIn("Return CSV row count", system)
        self.assertIn("Which column is larger?", user)
        self.assertIn("`data/input.csv`", user)
        self.assertIn("No prior actions.", user)
        self.assertNotIn(str(self.prepared.workspace), user)

    def test_empty_skill_registry_omits_skill_section(self) -> None:
        messages = build_generator_messages(
            self.request, self.prepared, SkillRegistry()
        )
        self.assertNotIn("# Available skills", messages[0]["content"])

    def test_history_keeps_latest_entries_in_chronological_order(self) -> None:
        history = tuple({"step": index, "stdout": f"result-{index}"} for index in range(1, 11))
        messages = build_generator_messages(
            self.request,
            self.prepared,
            self.skills,
            history,
            PromptLimits(max_history_entries=3),
        )
        user = messages[1]["content"]
        self.assertNotIn("result-7", user)
        self.assertLess(user.index("result-8"), user.index("result-9"))
        self.assertLess(user.index("result-9"), user.index("result-10"))

    def test_oversized_entry_preserves_head_and_tail(self) -> None:
        history = ({"stdout": "HEAD" + ("x" * 5000) + "TAIL"},)
        messages = build_generator_messages(
            self.request,
            self.prepared,
            self.skills,
            history,
            PromptLimits(max_entry_chars=300),
        )
        user = messages[1]["content"]
        self.assertIn("HEAD", user)
        self.assertIn("TAIL", user)
        self.assertIn("...[truncated]...", user)

    def test_total_history_budget_prefers_newest_entries(self) -> None:
        history = tuple({"stdout": f"entry-{index}-" + ("x" * 200)} for index in range(6))
        messages = build_generator_messages(
            self.request,
            self.prepared,
            self.skills,
            history,
            PromptLimits(
                max_history_entries=6,
                max_entry_chars=200,
                max_history_chars=300,
            ),
        )
        user = messages[1]["content"]
        self.assertIn("entry-5", user)
        self.assertNotIn("entry-0", user)
        self.assertIn("...[truncated]...", user)

    def test_sensitive_history_fields_are_redacted(self) -> None:
        secret = "do-not-leak"
        history = (
            {
                "api_key": secret,
                "Authorization": f"Bearer {secret}",
                "nested": {"password": secret, "safe": "visible"},
            },
        )
        messages = build_generator_messages(
            self.request, self.prepared, self.skills, history
        )
        user = messages[1]["content"]
        self.assertNotIn(secret, user)
        self.assertIn("[redacted]", user)
        self.assertIn("visible", user)

    def test_invalid_context_fails(self) -> None:
        cases = (
            lambda: build_generator_messages(
                self.request, self.prepared, self.skills, ["bad"]
            ),
            lambda: build_generator_messages(
                self.request,
                self.prepared,
                self.skills,
                ({"value": float("nan")},),
            ),
            lambda: build_generator_messages(
                self.request, self.prepared, self.skills, ({"value": object()},)
            ),
            lambda: PromptLimits(max_history_entries=0),
            lambda: PromptLimits(max_entry_chars=True),
        )
        for case in cases:
            with self.subTest(case=case), self.assertRaises(PromptError):
                case()

    def test_circular_history_fails(self) -> None:
        circular: list[object] = []
        circular.append(circular)
        with self.assertRaisesRegex(PromptError, "circular"):
            build_generator_messages(
                self.request,
                self.prepared,
                self.skills,
                ({"values": circular},),
            )

    def test_dataset_outside_workspace_fails(self) -> None:
        root = Path(self.temp.name)
        invalid = PreparedWorkspace(
            workspace=self.prepared.workspace,
            dataset_path=root / "outside.csv",
            dataset_sha256=self.prepared.dataset_sha256,
            input_path=self.prepared.input_path,
            history_path=self.prepared.history_path,
        )
        with self.assertRaisesRegex(PromptError, "inside the workspace"):
            build_generator_messages(self.request, invalid, self.skills)


if __name__ == "__main__":
    unittest.main()
