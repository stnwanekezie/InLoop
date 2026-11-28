"""Double-click launcher for the native attention board window (runs under pythonw, no console)."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import ui  # noqa: E402

if __name__ == "__main__":
    sys.exit(ui.main())
