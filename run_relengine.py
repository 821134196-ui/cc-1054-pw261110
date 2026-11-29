#!/usr/bin/env python3 -I
"""relengine 命令行启动器（固定包路径，支持 -I 隔离模式）。

用法：
  python3 -I run_relengine.py -f examples/demo.sql --report
  python3 -I run_relengine.py --strategy on_demand -f examples/demo.sql
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from relengine.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
