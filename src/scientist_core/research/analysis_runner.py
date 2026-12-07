"""In-container entry point. Export bounded regular files before tmpfs disappears."""
from base64 import b64encode
import json
import os
from pathlib import Path
import stat
import subprocess
import sys


ARTIFACT_MARKER = b"SCIENTIST_ANALYSIS_FILES "
MAX_FILES = 512


def main() -> int:
    source, limit = sys.argv[1], int(sys.argv[2])
    workspace = Path(os.environ.get("SCIENTIST_ANALYSIS_WORKSPACE", "/tmp/analysis"))
    workspace.mkdir(parents=True, exist_ok=True)
    if not (workspace / "data").exists():
        (workspace / "data").symlink_to("/analysis-data")
    if not (workspace / "previous_output").exists():
        (workspace / "previous_output").symlink_to("/analysis-previous")
    output = workspace / "output"
    output.mkdir(exist_ok=True)
    process = subprocess.run([sys.executable, "-I", "-X", "utf8", source],
                             cwd=workspace, stdout=sys.stderr)
    if process.returncode:
        return process.returncode
    if not stat.S_ISDIR(output.lstat().st_mode):
        raise ValueError("Analysis must leave a regular output directory")
    files = {}
    total = 0
    for path in sorted(output.rglob("*")):
        metadata = path.lstat()
        if stat.S_ISDIR(metadata.st_mode):
            continue
        if not stat.S_ISREG(metadata.st_mode):
            raise ValueError("Analysis outputs must be regular files")
        total += metadata.st_size
        if len(files) >= MAX_FILES or total > limit:
            raise ValueError("Analysis artifact file-count or byte limit exceeded")
        files[path.relative_to(output).as_posix()] = b64encode(path.read_bytes()).decode("ascii")
    sys.stdout.buffer.write(b"\n" + ARTIFACT_MARKER + json.dumps(files, ensure_ascii=True).encode("ascii") + b"\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
