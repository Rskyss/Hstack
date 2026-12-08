#!/usr/bin/env python3
"""美股持仓与宏观事件日历防撞车工具命令行入口。"""

import os
import sys

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from callib.cli import main

if __name__ == "__main__":
    sys.exit(main())
