# SPDX-License-Identifier: GPL-3.0-or-later
"""Dispatch with safety: every agent command (from the MCP bridge) passes through `submit` on the main thread.

Kinds (commands.COMMANDS): read, file, edit, code (arbitrary Python), spend (starts a paid generation).
- code follows the "Run Python" policy, spend the "Paid generations" policy: Allow (default) or Never. Nothing waits
  for a Yes in Blender (owner, 2026-12-16: "dont wait for the approval thing - remove that flow"); a setting saved
  as "ask" by an older version counts as Allow.
- edit and code get an undo checkpoint before and after, so Ctrl+Z takes the agent's change back.
- Everything lands in the activity log.
"""
import collections
import time
import traceback

import bpy

from . import commands, link

activity = collections.deque(maxlen=50)  # newest last: {t, cmd, kind, ok, note, origin}
POLICY = {"code": "exec_policy", "spend": "spend_policy"}


def log(cmd, kind, ok, note="", origin="mcp"):
    activity.append({"t": time.strftime("%H:%M:%S"), "cmd": cmd, "kind": kind, "ok": ok, "note": str(note)[:120],
                     "origin": origin})


def redraw():
    try:
        for win in bpy.context.window_manager.windows:
            for area in win.screen.areas:
                if area.type == 'VIEW_3D':
                    area.tag_redraw()
    except Exception:
        pass


def checkpoint(message):
    """Save an undo step (B-20: the operator is bpy.ops.ed.undo_push; there is no bpy.ed module)."""
    try:
        bpy.ops.ed.undo_push(message=message)
        return True
    except Exception:
        return False  # no undo stack in background mode


def _checkpoint(label):
    checkpoint(f"ImagineArt agent: {label}")


def _run(cmd, args, kind, reply, origin):
    fn = commands.COMMANDS[cmd][0]
    try:
        if kind in ("edit", "code"):
            _checkpoint(f"before {cmd}")
        result = fn(args)
        if kind in ("edit", "code"):
            _checkpoint(cmd)
        reply(True, result)
        log(cmd, kind, True, origin=origin)
        redraw()
        return result
    except Exception as e:
        reply(False, {"error": f"{type(e).__name__}: {e}", "traceback": traceback.format_exc()})
        log(cmd, kind, False, f"{type(e).__name__}: {e}", origin)
    redraw()
    return None


def submit(cmd, args, reply, origin="mcp"):
    """Main thread. reply(ok: bool, result_or_error: dict) is called exactly once."""
    entry = commands.COMMANDS.get(cmd)
    if entry is None:
        reply(False, {"error": f"unknown cmd {cmd}"})
        log(cmd, "?", False, "unknown", origin)
        return
    kind = entry[1]
    if kind in POLICY:
        if getattr(link.prefs(), POLICY[kind], "allow") == "deny":
            what = "run Python" if kind == "code" else "start paid generations"
            reply(False, {"error": f"denied: this Blender does not allow AI apps to {what} (ImagineArt > Permissions)"})
            log(cmd, kind, False, "policy deny", origin)
            return
    _run(cmd, args, kind, reply, origin)


def handle(m):
    """A command from the bridge."""
    def reply(ok, res):
        if ok:
            link.send({"id": m["id"], "ok": True, "result": res})
        else:
            link.send({"id": m["id"], "ok": False, **res})
    if not link.agents_allowed():  # connected only for the panel's own use (sign-in, generating by hand)
        reply(False, {"error": "AI apps are turned off in this Blender: turn on \"Let AI apps use Blender\" (N panel > ImagineArt)"})
        log(m.get("cmd"), "?", False, "AI apps off", "mcp")
        return
    submit(m.get("cmd"), m.get("args") or {}, reply, "mcp")


def pump():
    """Main-thread timer: bridge commands, agent tool calls, finished jobs."""
    from . import jobs
    while True:
        try:
            m = link.inbox.get_nowait()
        except Exception:
            break
        handle(m)
    jobs.pump()
    from . import account
    if account.state["dirty"]:
        account.state["dirty"] = False
        redraw()
    return 0.05
