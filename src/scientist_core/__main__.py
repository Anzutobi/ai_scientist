# -*- coding: utf-8 -*-
"""入口。

推荐：``python -m scientist_core``（或安装后的 ``scientist-core``）。
直接执行本文件时（例如 IDE 的 Run 按钮）做一次路径兜底，避免相对导入失败。
"""

from __future__ import annotations

import sys
from pathlib import Path

if __package__ in (None, ""):
    # python path/to/scientist_core/__main__.py：把 src/ 加进 sys.path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from scientist_core.cli import main
else:
    from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
