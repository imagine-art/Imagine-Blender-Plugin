# SPDX-License-Identifier: GPL-3.0-or-later
"""macOS, Windows and Linux in one place: open a file, show it in the file browser."""
import os
import subprocess
import sys


def open_path(path):
    """Open a file or folder with the system's default app."""
    try:
        if sys.platform == "darwin":
            subprocess.Popen(["open", path])
        elif os.name == "nt":
            os.startfile(path)  # noqa: S606 (Windows only)
        else:
            subprocess.Popen(["xdg-open", path])
        return True
    except Exception:
        return False


def reveal(path):
    """Show a file selected in Finder / Explorer; on Linux open its folder."""
    try:
        if sys.platform == "darwin":
            subprocess.Popen(["open", "-R", path])
        elif os.name == "nt":
            subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])
        else:
            subprocess.Popen(["xdg-open", os.path.dirname(path)])
        return True
    except Exception:
        return False
