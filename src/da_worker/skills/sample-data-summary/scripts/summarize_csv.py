#!/usr/bin/env python3
"""Return a compact summary of one CSV file in the current workspace."""

from __future__ import annotations

import csv
import json
import sys
from pathlib import Path
from typing import Any


def main() -> int:
    try:
        payload = json.load(sys.stdin)
        arguments = payload.get("arguments", {})
        if not isinstance(arguments, dict):
            return fail("arguments must be a JSON object")

        path, preview_rows = _parse_arguments(arguments)
        return summary(path, preview_rows)
    except (csv.Error, OSError, UnicodeError, ValueError) as exc:
        return fail(str(exc))


def _parse_arguments(arguments: dict[str, Any]) -> tuple[Path, int]:
    raw_path = arguments.get("path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ValueError("path must be a non-empty string")
    relative = Path(raw_path)
    if relative.is_absolute():
        raise ValueError("path must be relative to the workspace")

    raw_preview = arguments.get("preview_rows", 5)
    if isinstance(raw_preview, bool):
        raise ValueError("preview_rows must be an integer")
    try:
        preview_rows = int(raw_preview)
    except (TypeError, ValueError) as exc:
        raise ValueError("preview_rows must be an integer") from exc
    if not 0 <= preview_rows <= 20:
        raise ValueError("preview_rows must be between 0 and 20")
    return relative, preview_rows


def summary(relative: Path, preview_rows: int) -> int:
    workspace = Path.cwd().resolve()
    unresolved = workspace / relative
    if not unresolved.resolve(strict=False).is_relative_to(workspace):
        return fail("path escapes the workspace")
    path = unresolved.resolve(strict=True)
    if not path.is_relative_to(workspace):
        return fail("path escapes the workspace")
    if not path.is_file():
        return fail("path is not a file")

    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        columns = [str(column) for column in (reader.fieldnames or [])]
        preview = []
        row_count = 0
        for row in reader:
            row_count += 1
            if len(preview) < preview_rows:
                preview.append(
                    {
                        str(key): value
                        for key, value in row.items()
                        if key is not None
                    }
                )

    emit(
        {
            "ok": True,
            "path": relative.as_posix(),
            "row_count": row_count,
            "columns": columns,
            "preview": preview,
        }
    )
    return 0


def fail(message: str) -> int:
    emit({"ok": False, "error": message})
    return 2


def emit(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False))


if __name__ == "__main__":
    raise SystemExit(main())
