"""Workspace preparation tests for the da-worker."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from da_worker import (
    ConfigurationError,
    RunRequest,
    WorkspaceError,
    initialize_run,
    prepare_workspace,
)


class WorkspaceTests(unittest.TestCase):
    def test_file_dataset_is_copied_with_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "sales.csv"
            source.write_text("region,amount\neast,10\n", encoding="utf-8")
            request = RunRequest(
                question="  Which region leads?  ",
                dataset=source,
                workspace=root / "run",
                skills_dir="custom-skills",
                max_actions=4,
                timeout_seconds=12.5,
            )

            prepared = prepare_workspace(request)

            self.assertEqual(
                prepared.dataset_path.read_text(encoding="utf-8"),
                source.read_text(encoding="utf-8"),
            )
            self.assertEqual(prepared.history_path.read_text(encoding="utf-8"), "")
            self.assertTrue((prepared.workspace / "executions").is_dir())
            payload = json.loads(prepared.input_path.read_text(encoding="utf-8"))
            self.assertEqual(payload["schema_version"], 1)
            self.assertEqual(payload["question"], "Which region leads?")
            self.assertEqual(payload["dataset"]["kind"], "file")
            self.assertEqual(payload["dataset"]["workspace_path"], "data/sales.csv")
            self.assertEqual(payload["dataset"]["sha256"], prepared.dataset_sha256)
            self.assertEqual(payload["skills_dir"], "custom-skills")
            self.assertEqual(payload["iteration"], 1)
            self.assertEqual(payload["max_actions"], 4)
            self.assertEqual(payload["timeout_seconds"], 12.5)

    def test_directory_dataset_hash_is_stable(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "dataset"
            (source / "nested").mkdir(parents=True)
            (source / "b.csv").write_text("b\n2\n", encoding="utf-8")
            (source / "nested" / "a.csv").write_text(
                "a\n1\n", encoding="utf-8"
            )

            first = prepare_workspace(
                RunRequest("Question", source, root / "run-one")
            )
            second = prepare_workspace(
                RunRequest("Question", source, root / "run-two")
            )

            self.assertEqual(first.dataset_sha256, second.dataset_sha256)
            self.assertTrue((first.dataset_path / "nested" / "a.csv").is_file())

            (source / "b.csv").write_text("b\n3\n", encoding="utf-8")
            changed = prepare_workspace(
                RunRequest("Question", source, root / "run-three")
            )
            self.assertNotEqual(first.dataset_sha256, changed.dataset_sha256)

    def test_existing_empty_workspace_is_populated(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "input.txt"
            source.write_text("data", encoding="utf-8")
            workspace = root / "run"
            workspace.mkdir()

            prepared = prepare_workspace(
                RunRequest("Question", source, workspace)
            )
            self.assertEqual(prepared.workspace, workspace.resolve())
            self.assertTrue(prepared.input_path.is_file())

    def test_missing_and_nonempty_workspaces_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            missing = root / "missing.csv"
            with self.assertRaises(WorkspaceError):
                prepare_workspace(
                    RunRequest("Question", missing, root / "run-missing")
                )

            source = root / "input.csv"
            source.write_text("x\n1\n", encoding="utf-8")
            workspace = root / "run-nonempty"
            workspace.mkdir()
            (workspace / "existing.txt").write_text("x", encoding="utf-8")
            with self.assertRaises(WorkspaceError):
                prepare_workspace(RunRequest("Question", source, workspace))

            file_workspace = root / "workspace-file"
            file_workspace.write_text("not a directory", encoding="utf-8")
            with self.assertRaises(WorkspaceError):
                prepare_workspace(RunRequest("Question", source, file_workspace))

    def test_overlapping_paths_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "dataset"
            source.mkdir()
            (source / "data.csv").write_text("x\n1\n", encoding="utf-8")
            with self.assertRaises(WorkspaceError):
                prepare_workspace(
                    RunRequest("Question", source, source / "run")
                )

    @unittest.skipUnless(hasattr(os, "symlink"), "symlinks unavailable")
    def test_symlinked_dataset_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "source.csv"
            source.write_text("x\n1\n", encoding="utf-8")
            link = root / "linked.csv"
            try:
                link.symlink_to(source)
            except OSError:
                self.skipTest("symlink creation is not permitted")
            with self.assertRaises(WorkspaceError):
                prepare_workspace(
                    RunRequest("Question", link, root / "run")
                )

    @unittest.skipUnless(hasattr(os, "symlink"), "symlinks unavailable")
    def test_nested_symlink_inside_dataset_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "dataset"
            source.mkdir()
            (source / "data.csv").write_text("x\n1\n", encoding="utf-8")
            link = source / "linked.csv"
            try:
                link.symlink_to(source / "data.csv")
            except OSError:
                self.skipTest("symlink creation is not permitted")
            with self.assertRaises(WorkspaceError):
                prepare_workspace(
                    RunRequest("Question", source, root / "run")
                )

    def test_failed_copy_does_not_publish_partial_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "input.csv"
            source.write_text("x\n1\n", encoding="utf-8")
            workspace = root / "run"
            request = RunRequest("Question", source, workspace)

            with patch(
                "da_worker.workspace.shutil.copy2",
                side_effect=OSError("copy failed"),
            ):
                with self.assertRaises(WorkspaceError):
                    prepare_workspace(request)

            self.assertFalse(workspace.exists())
            self.assertEqual(
                list(root.glob(".run.staging-*")),
                [],
            )

    def test_initialize_run_validates_configuration_first(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "da_worker.workspace.DeepSeekConfig.from_env",
            side_effect=ConfigurationError("missing key"),
        ) as load_config, patch(
            "da_worker.workspace.prepare_workspace"
        ) as prepare:
            root = Path(temp)
            source = root / "input.csv"
            source.write_text("x\n1\n", encoding="utf-8")
            request = RunRequest("Question", source, root / "run")

            with self.assertRaises(ConfigurationError):
                initialize_run(request)
            load_config.assert_called_once_with(None)
            prepare.assert_not_called()
            self.assertFalse((root / "run").exists())


if __name__ == "__main__":
    unittest.main()
