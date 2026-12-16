# SPDX-License-Identifier: GPL-3.0-or-later
"""Dispatch with safety: every agent command passes through here on the main thread.

- Code (arbitrary Python) follows the user's policy: "ask" (default: the user approves each run in Blender),
  "allow", or "deny". Unanswered requests expire after approval_timeout seconds.
- Edits and approved code get an undo checkpoint first, so Ctrl+Z takes the agent's change back.
- Every command lands in an activity log the sidebar shows.
"""
import collections
import time
import traceback

import bpy

from . import commands, link

activity = collections.deque(maxlen=50)  # newest last: {t, cmd, kind, ok, note}
pending = {}  # request id -> {"msg", "t0", "code"}


def _log(cmd, kind, ok, note=""):
    activity.append({"t": time.strftime("%H:%M:%S"), "cmd": cmd, "kind": kind, "ok": ok, "note": note[:120]})


def _redraw():
    try:
        for win in bpy.context.window_manager.windows:
            for area in win.screen.areas:
                if area.type == 'VIEW_3D':
                    area.tag_redraw()
    except Exception:
        pass


def _checkpoint(label):
    try:
        bpy.ed.undo_push(message=f"ImagineArt agent: {label}")
    except Exception:
        pass  # no undo stack in background mode


def _run(m, fn, kind):
    cmd = m["cmd"]
    try:
        if kind in ("edit", "code"):
            _checkpoint(f"before {cmd}")
        result = fn(m.get("args") or {})
        if kind in ("edit", "code"):
            _checkpoint(cmd)
        link.send({"id": m["id"], "ok": True, "result": result})
        _log(cmd, kind, True)
    except Exception as e:
        link.send({"id": m["id"], "ok": False, "error": f"{type(e).__name__}: {e}", "traceback": traceback.format_exc()})
        _log(cmd, kind, False, f"{type(e).__name__}: {e}")
    _redraw()


def _ask_popup(code):
    def draw(self, context):
        lay = self.layout
        lay.label(text="An AI agent wants to run Python in this Blender:")
        for line in code.strip().splitlines()[:8]:
            lay.label(text=line[:90])
        if len(code.strip().splitlines()) > 8:
            lay.label(text="... (full code in the ImagineArt sidebar)")
        row = lay.row()
        row.operator("iab.approve", text="Run it", icon='CHECKMARK')
        row.operator("iab.deny", text="Deny", icon='CANCEL')
    if bpy.app.background:
        return  # no UI: a popup here ends the process (B-10); the request waits in the queue until it expires
    try:
        wm = bpy.context.window_manager
        with bpy.context.temp_override(window=wm.windows[0]):
            wm.popup_menu(draw, title="ImagineArt agent", icon='QUESTION')
    except Exception:
        pass  # the sidebar still shows the request


def handle(m):
    cmd = m.get("cmd")
    entry = commands.COMMANDS.get(cmd)
    if entry is None:
        link.send({"id": m["id"], "ok": False, "error": f"unknown cmd {cmd}"})
        _log(cmd, "?", False, "unknown")
        return
    fn, kind = entry
    if kind == "code":
        policy = getattr(link.prefs(), "exec_policy", "ask")
        if policy == "deny":
            link.send({"id": m["id"], "ok": False, "error": "denied: this Blender does not allow agents to run Python "
                       "(ImagineArt > Agent > Run Python)"})
            _log(cmd, kind, False, "policy deny")
            return
        if policy == "ask":
            code = (m.get("args") or {}).get("code", "")
            pending[m["id"]] = {"msg": m, "t0": time.time(), "code": code}
            _log(cmd, kind, True, "waiting for approval")
            _ask_popup(code)
            _redraw()
            return
    _run(m, fn, kind)


def decide(approve, req_id=None):
    """Answer the oldest pending request (or req_id)."""
    if not pending:
        return False
    rid = req_id if req_id in pending else next(iter(pending))
    p = pending.pop(rid)
    m = p["msg"]
    if approve:
        _run(m, commands.COMMANDS[m["cmd"]][0], "code")
    else:
        link.send({"id": m["id"], "ok": False, "error": "denied by the user in Blender"})
        _log(m["cmd"], "code", False, "denied by user")
    _redraw()
    return True


def _expire():
    limit = float(getattr(link.prefs(), "approval_timeout", 90))
    for rid, p in list(pending.items()):
        if time.time() - p["t0"] > limit:
            pending.pop(rid)
            link.send({"id": rid, "ok": False, "error": f"approval timed out after {int(limit)} s (nobody answered in Blender)"})
            _log(p["msg"]["cmd"], "code", False, "approval timed out")
            _redraw()


def pump():
    """Main-thread timer: run queued commands, expire unanswered approvals."""
    try:
        while True:
            handle(link.inbox.get_nowait())
    except Exception as e:
        if type(e).__name__ != "Empty":
            _log("pump", "?", False, str(e))
    _expire()
    return 0.05 if link.state.get("want", True) else None
