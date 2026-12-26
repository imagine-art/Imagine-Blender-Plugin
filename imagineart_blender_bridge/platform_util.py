# SPDX-License-Identifier: GPL-3.0-or-later
"""macOS, Windows and Linux in one place: open a file, show it in the file browser."""
import os
import re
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


def find_tool(name):
    """node / npx: on PATH, or where installers put them (apps started from the Dock or Finder get a short PATH)."""
    import shutil
    exe = name + (".cmd" if os.name == "nt" and name == "npx" else ".exe" if os.name == "nt" else "")
    found = shutil.which(exe)
    if found:
        return found
    home = os.path.expanduser("~")
    places = (["/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", os.path.join(home, ".volta", "bin")]
              if os.name != "nt" else [os.path.join(os.environ.get("ProgramFiles", "C:\\Program Files"), "nodejs"),
                                       os.path.join(os.environ.get("APPDATA", ""), "npm")])
    nvm = os.path.join(home, ".nvm", "versions", "node")
    if os.path.isdir(nvm):
        newest = sorted(os.listdir(nvm), key=lambda v: [int(n) for n in re.findall(r"\d+", v)], reverse=True)
        places += [os.path.join(nvm, v, "bin") for v in newest]
    for d in places:
        f = os.path.join(d, exe)
        if os.path.isfile(f):
            return f
    return None

