# SPDX-License-Identifier: GPL-3.0-or-later
"""Dispatch with safety: every agent command (from the MCP bridge) passes through `submit` on the main thread.

Kinds (commands.COMMANDS): read, file, edit, code (arbitrary Python), spend (starts a paid generation).
- code follows the "Run Python" policy: ask (default) / allow / deny.
- spend follows the "Agent generations" policy: ask (default) / allow / deny. Generations the user starts from the
  sidebar never ask: the click is the approval.
- Unanswered requests expire after approval_timeout seconds.
- edit and code get an undo checkpoint before and after, so Ctrl+Z takes the agent's change back.
- Everything lands in the activity log.
"""
import collections
import time
import traceback

import bpy

from . import commands, link

activity = collections.deque(maxlen=50)  # newest last: {t, cmd, kind, ok, note, origin}
pending = {}  # key -> {"cmd", "args", "kind", "reply", "t0", "summary", "origin"}
_seq = [0]
POLICY = {"code": "exec_policy", "spend": "spend_policy"}
ASK_TEXT = {"code": "Run Python?", "spend": "Start a paid generation?"}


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


def summary(cmd, args):
    if cmd == "exec":
        return args.get("code", "")
    if cmd == "generate":
        bits = [f"Feature: {args.get('feature')}"]
        if args.get("prompt"):
            bits.append(f"Prompt: {args['prompt']}")
        if args.get("source"):
            bits.append(f"Input: {args['source']}")
        return "\n".join(bits)
    return f"{cmd} {args}"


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
    except Exception as e:
        reply(False, {"error": f"{type(e).__name__}: {e}", "traceback": traceback.format_exc()})
        log(cmd, kind, False, f"{type(e).__name__}: {e}", origin)
    redraw()


def _ask_popup(kind, text):
    if bpy.app.background:
        return  # no UI: a popup here ends the process (B-10); the request waits until it expires
    def draw(self, context):
        lay = self.layout
        lay.label(text=f"An AI agent asks: {ASK_TEXT[kind]}")
        lines = text.strip().splitlines()
        for line in lines[:8]:
            lay.label(text=line[:90])
        if len(lines) > 8:
            lay.label(text="... (full text in the ImagineArt sidebar)")
        row = lay.row()
        row.operator("iab.approve", text="Yes", icon='CHECKMARK')
        row.operator("iab.deny", text="No", icon='CANCEL')
    try:
        wm = bpy.context.window_manager
        with bpy.context.temp_override(window=wm.windows[0]):
            wm.popup_menu(draw, title="ImagineArt agent", icon='QUESTION')
    except Exception:
        pass  # the sidebar still shows the request


def submit(cmd, args, reply, origin="mcp"):
    """Main thread. reply(ok: bool, result_or_error: dict) is called exactly once, maybe later (after approval)."""
    entry = commands.COMMANDS.get(cmd)
    if entry is None:
        reply(False, {"error": f"unknown cmd {cmd}"})
        log(cmd, "?", False, "unknown", origin)
        return
    kind = entry[1]
    if kind in POLICY:
        policy = getattr(link.prefs(), POLICY[kind], "ask")
        if policy == "deny":
            what = "run Python" if kind == "code" else "start paid generations"
            reply(False, {"error": f"denied: this Blender does not allow agents to {what} (ImagineArt > Safety)"})
            log(cmd, kind, False, "policy deny", origin)
            return
        if policy == "ask":
            _seq[0] += 1
            text = summary(cmd, args)
            pending[_seq[0]] = {"cmd": cmd, "args": args, "kind": kind, "reply": reply, "t0": time.time(),
                                "summary": text, "origin": origin}
            log(cmd, kind, True, "waiting for approval", origin)
            _ask_popup(kind, text)
            redraw()
            return
    _run(cmd, args, kind, reply, origin)


def handle(m):
    """A command from the bridge."""
    def reply(ok, res):
        if ok:
            link.send({"id": m["id"], "ok": True, "result": res})
        else:
            link.send({"id": m["id"], "ok": False, **res})
    submit(m.get("cmd"), m.get("args") or {}, reply, "mcp")


def decide(approve, key=None):
    """Answer the oldest pending request (or key)."""
    if not pending:
        return False
    k = key if key in pending else next(iter(pending))
    p = pending.pop(k)
    link.event("approval", cmd=p["cmd"], kind=p["kind"], approved=bool(approve), summary=p["summary"][:300])
    if approve:
        _run(p["cmd"], p["args"], p["kind"], p["reply"], p["origin"])
    else:
        p["reply"](False, {"error": "denied by the user in Blender"})
        log(p["cmd"], p["kind"], False, "denied by user", p["origin"])
    redraw()
    return True


def _expire():
    limit = float(getattr(link.prefs(), "approval_timeout", 90))
    for k, p in list(pending.items()):
        if time.time() - p["t0"] > limit:
            pending.pop(k)
            p["reply"](False, {"error": f"approval timed out after {int(limit)} s (nobody answered in Blender)"})
            link.event("approval", cmd=p["cmd"], kind=p["kind"], approved=False, reason="timed out")
            log(p["cmd"], p["kind"], False, "approval timed out", p["origin"])
            redraw()


def pump():
    """Main-thread timer: bridge commands, agent tool calls, finished jobs, approval expiry."""
    from . import jobs
    while True:
        try:
            m = link.inbox.get_nowait()
        except Exception:
            break
        handle(m)
    jobs.pump()
    _expire()
    return 0.05
