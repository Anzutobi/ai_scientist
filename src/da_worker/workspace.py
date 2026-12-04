"""Workspace preparation for one isolated analysis run."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional

from .configuration import DeepSeekConfig
from .contracts import RunRequest

INPUT_SCHEMA_VERSION = 1


class WorkspaceError(RuntimeError):
    """Raised when a run workspace cannot be prepared safely."""


@dataclass(frozen=True, slots=True)
class PreparedWorkspace:
    """Paths and immutable dataset metadata for a prepared run."""

    workspace: Path
    dataset_path: Path
    dataset_sha256: str
    input_path: Path
    history_path: Path

    def to_dict(self) -> Dict[str, Any]:
        return {
            "workspace": str(self.workspace),
            "dataset_path": str(self.dataset_path),
            "dataset_sha256": self.dataset_sha256,
            "input_path": str(self.input_path),
            "history_path": str(self.history_path),
        }


def initialize_run(
    request: RunRequest, env_file: Optional[Path | str] = None
) -> PreparedWorkspace:
    """Validate provider configuration before touching the filesystem."""

    DeepSeekConfig.from_env(env_file)
    return prepare_workspace(request)


def prepare_workspace(request: RunRequest) -> PreparedWorkspace:
    """Copy the dataset and metadata into a new, isolated workspace."""

    if not isinstance(request, RunRequest):
        raise WorkspaceError("request must be a RunRequest")

    source = Path(request.dataset)
    try:
        if not source.exists():
            raise WorkspaceError(f"dataset does not exist: {source}")
        if source.is_symlink():
            raise WorkspaceError("symlinked dataset roots are not supported")
        if not source.is_file() and not source.is_dir():
            raise WorkspaceError(f"dataset is not a file or directory: {source}")
        source_resolved = source.resolve(strict=True)
    except OSError as exc:
        raise WorkspaceError(f"could not inspect dataset: {source}") from exc
    except WorkspaceError:
        raise

    if source_resolved.is_dir():
        _reject_symlinks(source_resolved)

    workspace = Path(request.workspace)
    try:
        workspace_resolved = workspace.resolve(strict=False)
    except OSError as exc:
        raise WorkspaceError(f"could not resolve workspace: {workspace}") from exc
    if workspace.is_symlink():
        raise WorkspaceError("symlinked workspaces are not supported")
    _reject_overlap(source_resolved, workspace_resolved)

    if workspace_resolved.exists():
        if not workspace_resolved.is_dir():
            raise WorkspaceError(f"workspace is not a directory: {workspace}")
        try:
            if any(workspace_resolved.iterdir()):
                raise WorkspaceError(
                    f"workspace is not empty: {workspace_resolved}"
                )
        except OSError as exc:
            raise WorkspaceError(
                f"could not inspect workspace: {workspace_resolved}"
            ) from exc

    dataset_kind = "directory" if source_resolved.is_dir() else "file"
    dataset_sha256 = ""
    parent = workspace_resolved.parent
    workspace_existed = workspace_resolved.exists()
    target_removed = False
    staging: Optional[Path] = None
    try:
        parent.mkdir(parents=True, exist_ok=True)
        prefix = f".{workspace_resolved.name or 'workspace'}.staging-"
        staging = Path(tempfile.mkdtemp(prefix=prefix, dir=parent))

        data_root = staging / "data"
        data_root.mkdir()
        dataset_name = source_resolved.name or "dataset"
        destination = data_root / dataset_name
        if source_resolved.is_file():
            shutil.copy2(source_resolved, destination)
        else:
            shutil.copytree(source_resolved, destination)
        dataset_sha256 = _hash_dataset(destination)

        (staging / "executions").mkdir()
        history_path = staging / "history.jsonl"
        history_path.touch()
        input_path = staging / "input.json"
        input_payload = {
            "schema_version": INPUT_SCHEMA_VERSION,
            "question": request.question,
            "dataset": {
                "source_path": str(source_resolved),
                "workspace_path": destination.relative_to(staging).as_posix(),
                "kind": dataset_kind,
                "sha256": dataset_sha256,
            },
            "skills_dir": str(request.skills_dir),
            "iteration": request.iteration,
            "max_actions": request.max_actions,
            "timeout_seconds": request.timeout_seconds,
        }
        _write_json(input_path, input_payload)

        if workspace_resolved.exists():
            workspace_resolved.rmdir()
            target_removed = True
        os.replace(staging, workspace_resolved)
        staging = None
    except WorkspaceError:
        raise
    except (OSError, shutil.Error) as exc:
        raise WorkspaceError(f"could not prepare workspace: {exc}") from exc
    finally:
        if staging is not None:
            shutil.rmtree(staging, ignore_errors=True)
        if target_removed and not workspace_resolved.exists():
            try:
                workspace_resolved.mkdir()
            except OSError:
                pass

    if workspace_existed and not workspace_resolved.is_dir():
        raise WorkspaceError("workspace publication did not produce a directory")

    published_dataset = (
        workspace_resolved / "data" / (source_resolved.name or "dataset")
    )
    return PreparedWorkspace(
        workspace=workspace_resolved,
        dataset_path=published_dataset,
        dataset_sha256=dataset_sha256,
        input_path=workspace_resolved / "input.json",
        history_path=workspace_resolved / "history.jsonl",
    )


def _reject_overlap(source: Path, workspace: Path) -> None:
    if (
        workspace == source
        or workspace.is_relative_to(source)
        or source.is_relative_to(workspace)
    ):
        raise WorkspaceError("workspace and dataset must not overlap")


def _reject_symlinks(directory: Path) -> None:
    try:
        for root, dir_names, file_names in os.walk(directory):
            for name in (*dir_names, *file_names):
                if (Path(root) / name).is_symlink():
                    raise WorkspaceError(
                        f"dataset contains a symlink: {Path(root) / name}"
                    )
    except OSError as exc:
        raise WorkspaceError("could not inspect dataset for symlinks") from exc


def _hash_dataset(dataset: Path) -> str:
    if dataset.is_file():
        return _hash_file(dataset)

    digest = hashlib.sha256()
    files = sorted(
        (path for path in dataset.rglob("*") if path.is_file()),
        key=lambda path: path.relative_to(dataset).as_posix(),
    )
    for path in files:
        relative = path.relative_to(dataset).as_posix().encode("utf-8")
        digest.update(len(relative).to_bytes(8, "big"))
        digest.update(relative)
        digest.update(path.stat().st_size.to_bytes(8, "big"))
        _update_digest_from_file(digest, path)
    return digest.hexdigest()


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    _update_digest_from_file(digest, path)
    return digest.hexdigest()


def _update_digest_from_file(digest: Any, path: Path) -> None:
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)


def _write_json(path: Path, payload: Dict[str, Any]) -> None:
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
