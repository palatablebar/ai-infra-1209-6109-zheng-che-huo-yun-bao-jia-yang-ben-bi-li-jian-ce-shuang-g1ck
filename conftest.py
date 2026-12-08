"""pytest 引导：把 src 布局加入 sys.path，使测试无需手动设置 PYTHONPATH。"""

from __future__ import annotations

import sys
from pathlib import Path

SRC = Path(__file__).resolve().parent / "src"
if SRC.is_dir() and str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))
