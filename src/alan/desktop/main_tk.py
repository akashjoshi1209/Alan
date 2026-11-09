"""Main entry point for Alan Desktop (tkinter fallback)."""
import sys
from pathlib import Path

# Ensure src is on path
src = Path(__file__).parent.parent.parent
if str(src) not in sys.path:
    sys.path.insert(0, str(src))

from alan.desktop.window_tk import main

if __name__ == "__main__":
    main()
