"""Skill discovery and registry tests."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from da_worker import (
    SKILL_FILENAME,
    Skill,
    SkillError,
    SkillRegistry,
    SkillTool,
    discover_skills,
)


def write_skill(
    root: Path,
    directory: str,
    *,
    name: str | None = None,
    description: str = "A test skill.",
    tools: str = "",
    body: str = "# Instructions\n\nInspect the data.",
    scripts: tuple[str, ...] = (),
) -> Path:
    skill_dir = root / directory
    skill_dir.mkdir(parents=True)
    for script in scripts:
        script_path = skill_dir.joinpath(*script.split("/"))
        script_path.parent.mkdir(parents=True, exist_ok=True)
        script_path.write_text("# test skill script\n", encoding="utf-8")
    path = skill_dir / SKILL_FILENAME
    path.write_text(
        "---\n"
        f"name: {name or directory}\n"
        f"description: {description}\n"
        f"{tools}"
        "---\n"
        f"{body}\n",
        encoding="utf-8",
    )
    return path


class SkillDiscoveryTests(unittest.TestCase):
    def test_discovers_valid_skills_in_directory_order(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            zeta_path = write_skill(
                root,
                "zeta",
                tools=(
                    "tools:\n"
                    "  - name: profile_csv\n"
                    "    description: Profile a CSV.\n"
                    "    script: scripts/profile.py\n"
                    "  - name: summarize_table\n"
                    "    description: Summarize a table.\n"
                    "    script: scripts/summary.py\n"
                ),
                body="# Zeta\n\nUse the profiler.",
                scripts=("scripts/profile.py", "scripts/summary.py"),
            )
            alpha_path = write_skill(root, "alpha")
            (root / "ignore.txt").write_text("ignored", encoding="utf-8")
            (root / "no-skill").mkdir()
            nested = root / "nested" / "child"
            nested.mkdir(parents=True)
            (nested / SKILL_FILENAME).write_text("not discovered", encoding="utf-8")

            registry = discover_skills(root)

        self.assertEqual(len(registry), 2)
        self.assertTrue(registry)
        self.assertEqual([skill.name for skill in registry], ["alpha", "zeta"])
        self.assertEqual(registry.skills[1].path, zeta_path)
        self.assertEqual(registry.skills[0].path, alpha_path)
        self.assertEqual(registry.skills[1].instructions, "# Zeta\n\nUse the profiler.")
        self.assertEqual(
            [tool.name for tool in registry.skills[1].tools],
            ["profile_csv", "summarize_table"],
        )
        self.assertEqual(registry.get_skill("alpha"), registry.skills[0])
        self.assertIsNone(registry.get_skill("missing"))
        self.assertEqual(
            registry.get_tool("profile_csv"),
            SkillTool(
                "profile_csv",
                "Profile a CSV.",
                "scripts/profile.py",
                (zeta_path.parent / "scripts" / "profile.py").resolve(),
            ),
        )
        self.assertIsNone(registry.get_tool("missing"))

    def test_missing_and_empty_directories_are_empty_registries(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            self.assertEqual(discover_skills(root / "missing"), SkillRegistry())
            self.assertEqual(discover_skills(root), SkillRegistry())
            self.assertFalse(discover_skills(root))

    def test_non_directory_skills_path_fails(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "skills"
            path.write_text("not a directory", encoding="utf-8")
            with self.assertRaises(SkillError):
                discover_skills(path)

    def test_unreadable_skill_file_fails(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_skill(root, "analysis")
            with patch.object(
                Path, "read_text", side_effect=OSError("permission denied")
            ):
                with self.assertRaisesRegex(SkillError, "could not read skill"):
                    discover_skills(root)

    def test_unknown_frontmatter_fields_are_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            skill_dir = root / "analysis"
            skill_dir.mkdir()
            (skill_dir / SKILL_FILENAME).write_text(
                "---\n"
                "name: analysis\n"
                "description: Analyze data.\n"
                "future_setting: enabled\n"
                "---\n"
                "# Analysis\n",
                encoding="utf-8",
            )
            registry = discover_skills(root)
        self.assertEqual(registry.skills[0].name, "analysis")

    def test_duplicate_tool_names_across_skills_fail(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            tool = (
                "tools:\n"
                "  - name: inspect_data\n"
                "    description: Inspect data.\n"
                "    script: scripts/inspect.py\n"
            )
            write_skill(
                root, "alpha", tools=tool, scripts=("scripts/inspect.py",)
            )
            write_skill(
                root, "beta", tools=tool, scripts=("scripts/inspect.py",)
            )
            with self.assertRaisesRegex(SkillError, "duplicate tool name"):
                discover_skills(root)

    def test_duplicate_registry_entries_fail(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = write_skill(Path(temp), "analysis")
            skill = Skill(
                name="analysis",
                description="Analyze.",
                instructions="Do analysis.",
                path=path,
            )
            with self.assertRaisesRegex(SkillError, "duplicate skill name"):
                SkillRegistry((skill, skill))


class MalformedSkillTests(unittest.TestCase):
    def _assert_malformed(self, text: str, directory: str = "bad") -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            skill_dir = root / directory
            skill_dir.mkdir()
            (skill_dir / SKILL_FILENAME).write_text(text, encoding="utf-8")
            with self.assertRaises(SkillError):
                discover_skills(root)

    def test_missing_opening_delimiter(self) -> None:
        self._assert_malformed("name: bad\n---\n# Instructions\n")

    def test_missing_closing_delimiter(self) -> None:
        self._assert_malformed(
            "---\nname: bad\ndescription: Bad skill.\n# Instructions\n"
        )

    def test_invalid_yaml(self) -> None:
        self._assert_malformed(
            "---\nname: [\ndescription: Bad skill.\n---\n# Instructions\n"
        )

    def test_non_mapping_metadata(self) -> None:
        self._assert_malformed("---\n- name\n---\n# Instructions\n")

    def test_missing_or_empty_required_fields(self) -> None:
        cases = (
            "---\ndescription: Bad skill.\n---\n# Instructions\n",
            "---\nname: bad\ndescription: ''\n---\n# Instructions\n",
            "---\nname: bad\ndescription: Bad skill.\n---\n   \n",
        )
        for text in cases:
            with self.subTest(text=text):
                self._assert_malformed(text)

    def test_invalid_skill_name_and_directory_mismatch(self) -> None:
        self._assert_malformed(
            "---\nname: Bad_Name\ndescription: Bad skill.\n---\n# Instructions\n",
            directory="Bad_Name",
        )
        self._assert_malformed(
            "---\nname: other\ndescription: Bad skill.\n---\n# Instructions\n",
            directory="bad",
        )

    def test_invalid_tools(self) -> None:
        cases = (
            "tools:\n  - bad\n",
            "tools:\n  - name: inspect\n    description: Inspect.\n",
            (
                "tools:\n  - name: bad name\n"
                "    description: Inspect.\n"
                "    script: scripts/inspect.py\n"
            ),
        )
        for tools in cases:
            with self.subTest(tools=tools):
                with tempfile.TemporaryDirectory() as temp:
                    root = Path(temp)
                    write_skill(root, "bad", tools=tools)
                    with self.assertRaises(SkillError):
                        discover_skills(root)

    def test_invalid_script_paths(self) -> None:
        cases = (
            ("scripts/missing.py", ()),
            ("scripts/tool.txt", ("scripts/tool.txt",)),
            ("/tmp/tool.py", ()),
            ("C:/tmp/tool.py", ()),
            ("scripts\\tool.py", ("scripts/tool.py",)),
            ("../outside.py", ()),
        )
        for declaration, scripts in cases:
            with self.subTest(declaration=declaration):
                with tempfile.TemporaryDirectory() as temp:
                    root = Path(temp)
                    write_skill(
                        root,
                        "bad",
                        tools=(
                            "tools:\n"
                            "  - name: inspect\n"
                            "    description: Inspect.\n"
                            f"    script: {declaration}\n"
                        ),
                        scripts=scripts,
                    )
                    with self.assertRaises(SkillError):
                        discover_skills(root)

    def test_directory_is_not_a_script(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = write_skill(
                root,
                "bad",
                tools=(
                    "tools:\n"
                    "  - name: inspect\n"
                    "    description: Inspect.\n"
                    "    script: scripts/tool.py\n"
                ),
            )
            (path.parent / "scripts" / "tool.py").mkdir(parents=True)
            with self.assertRaisesRegex(SkillError, "not a file"):
                discover_skills(root)

    def test_valid_scripts_may_be_nested_and_use_dot_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = write_skill(
                root,
                "analysis",
                tools=(
                    "tools:\n"
                    "  - name: inspect\n"
                    "    description: Inspect.\n"
                    "    script: ./scripts/deep/inspect.py\n"
                ),
                scripts=("scripts/deep/inspect.py",),
            )
            registry = discover_skills(root)
            tool = registry.get_tool("inspect")
            self.assertIsNotNone(tool)
            self.assertEqual(
                tool.script_path,
                (path.parent / "scripts" / "deep" / "inspect.py").resolve(),
            )

    def test_direct_skill_construction_rejects_unvalidated_path(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = write_skill(root, "analysis")
            script = path.parent / "scripts" / "inspect.py"
            script.parent.mkdir()
            script.write_text("# script\n", encoding="utf-8")
            with self.assertRaisesRegex(SkillError, "does not match safe"):
                Skill(
                    name="analysis",
                    description="Analyze.",
                    instructions="Do analysis.",
                    tools=(
                        SkillTool(
                            name="inspect",
                            description="Inspect.",
                            script="scripts/inspect.py",
                            script_path=script.parent,
                        ),
                    ),
                    path=path,
                )

    @unittest.skipUnless(hasattr(Path, "symlink_to"), "symlinks unavailable")
    def test_symlink_escape_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = write_skill(
                root,
                "bad",
                tools=(
                    "tools:\n"
                    "  - name: inspect\n"
                    "    description: Inspect.\n"
                    "    script: scripts/tool.py\n"
                ),
            )
            outside = root / "outside.py"
            outside.write_text("# outside\n", encoding="utf-8")
            link = path.parent / "scripts" / "tool.py"
            link.parent.mkdir()
            try:
                link.symlink_to(outside)
            except OSError:
                self.skipTest("symlink creation is not permitted")
            with self.assertRaisesRegex(SkillError, "escapes"):
                discover_skills(root)

    @unittest.skipUnless(hasattr(Path, "symlink_to"), "symlinks unavailable")
    def test_contained_script_symlink_is_resolved(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = write_skill(
                root,
                "analysis",
                tools=(
                    "tools:\n"
                    "  - name: inspect\n"
                    "    description: Inspect.\n"
                    "    script: scripts/tool.py\n"
                ),
            )
            actual = path.parent / "scripts" / "actual.py"
            actual.parent.mkdir()
            actual.write_text("# actual\n", encoding="utf-8")
            link = path.parent / "scripts" / "tool.py"
            try:
                link.symlink_to(actual)
            except OSError:
                self.skipTest("symlink creation is not permitted")
            registry = discover_skills(root)
            self.assertEqual(
                registry.get_tool("inspect").script_path, actual.resolve()
            )


if __name__ == "__main__":
    unittest.main()
