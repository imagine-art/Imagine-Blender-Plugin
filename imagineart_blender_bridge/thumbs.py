# SPDX-License-Identifier: GPL-3.0-or-later
"""Gallery previews: made by a separate background Blender (thumb_worker.py) so the open session never stalls and
the user's file gets no extra data. Results sit next to the outputs in _thumbs/<id>.png (+ .rgba8 for drawing)."""
import json
import os
import struct
import subprocess
import tempfile
import threading

import bpy

_lock = threading.Lock()
_busy, _failed = set(), set()
WORKER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "thumb_worker.py")


def paths(item):
    """(png, raw) preview paths for a gallery item ({id, file})."""
    d = os.path.join(os.path.dirname(item["file"]), "_thumbs")
    return os.path.join(d, item["id"] + ".png"), os.path.join(d, item["id"] + ".rgba8")


def ready(item):
    return os.path.isfile(paths(item)[1])


def request(items):
    """Queue previews for items that have none yet (main thread; returns at once)."""
    todo = []
    with _lock:
        for it in items:
            if it["kind"] not in ("image", "video", "environment", "model"):
                continue
            if it["id"] in _busy or it["id"] in _failed or ready(it):
                continue
            src = it.get("thumb_src") or it["file"]
            kind = "image" if it.get("thumb_src") else it["kind"]
            _busy.add(it["id"])
            todo.append({"id": it["id"], "kind": kind, "src": src, "out": paths(it)[0], **({"size": it["size"]} if it.get("size") else {})})
    if todo:
        threading.Thread(target=_run, args=(todo, bpy.app.binary_path), daemon=True).start()
    return len(todo)


def _run(todo, binary):
    out = ""
    try:
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(todo, f)
            spec = f.name
        r = subprocess.run([binary, "-b", "--factory-startup", "--python", WORKER, "--", spec],
                           capture_output=True, text=True, timeout=90 + 30 * len(todo))
        out = r.stdout
        os.unlink(spec)
    except Exception:
        pass
    with _lock:
        for t in todo:
            _busy.discard(t["id"])
            if f"THUMB_OK {t['id']}" not in out:
                _failed.add(t["id"])  # don't retry every redraw; a restart retries


def busy():
    with _lock:
        return len(_busy)


def read_raw(raw):
    """(width, height, bytes) from a .rgba8 file."""
    with open(raw, "rb") as f:
        w, h = struct.unpack("<II", f.read(8))
        return w, h, f.read()
