#!/usr/bin/env python3
"""美股期权实数拉取与情景计算器命令行入口。"""

import os
import sys

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from optlib.cli import main

if __name__ == "__main__":
    sys.exit(main())
