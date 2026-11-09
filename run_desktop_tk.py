#!/usr/bin/env python
"""Launch Alan Desktop (terminal-style GUI with tkinter)."""
import sys
from pathlib import Path

# Ensure src is on path
src = Path(__file__).parent / "src"
if str(src) not in sys.path:
    sys.path.insert(0, str(src))

from alan.desktop.main_tk import main

if __name__ == "__main__":
    main()
