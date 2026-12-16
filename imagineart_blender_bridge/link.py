# SPDX-License-Identifier: GPL-3.0-or-later
"""The link to the imagineart-blender bridge: Blender dials out to 127.0.0.1 (it opens no port).

TCP, newline-delimited JSON. The first line is a hello with the token from <state>/token. A socket thread only reads
and queues; every command runs on Blender's main thread from the `pump` timer (bpy is not thread safe).
Connect means "stay connected": a watch timer retries every RETRY_S until the user presses Disconnect.
"""
import json
import os
import queue
import socket
import sys
import threading
import types

import bpy

PROTOCOL = 7
RETRY_S = 3.0
PACKAGE = __package__

inbox = queue.Queue()
state = {"sock": None, "thread": None, "status": "disconnected", "error": "", "stop": False, "want": False,
         "bridge_protocol": None, "agent": {"active": False, "name": ""}}
_lock = threading.Lock()


def prefs():
    """Add-on preferences; tests replace this with a plain namespace."""
    try:
        return bpy.context.preferences.addons[PACKAGE].preferences
    except (KeyError, AttributeError):
        return types.SimpleNamespace(port=int(os.environ.get("IAB_BLENDER_PORT", 9346)), agent_enabled=False,
                                     exec_policy="allow", spend_policy="allow", auto_connect=False)


def state_dir():
    if os.environ.get("IAB_STATE_DIR"):
        return os.environ["IAB_STATE_DIR"]
    if sys.platform == "darwin":
        return os.path.expanduser("~/Library/Application Support/ImagineArtBlender")
    if os.name == "nt":
        return os.path.join(os.environ.get("APPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Roaming"),
                            "ImagineArtBlender")
    # same rule as the MCP's config.js defaultStateDir
    return os.path.join(os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"), "ImagineArtBlender")


_outbox = []  # events made while the link was down; sent after the next welcome (last 100)


def event(event_kind, /, **data):
    """Blender -> agent: queued by the bridge until the agent reads blender_live_events. If the link is down the
    event waits here and goes out on reconnect, so a finished job is never lost."""
    msg = {"type": "event", "kind": event_kind, "data": data}
    if not send(msg):
        with _lock:
            _outbox.append(msg)
            del _outbox[:-100]


def send(obj):
    """True if it went out."""
    with _lock:
        s = state["sock"]
        if s:
            try:
                s.sendall((json.dumps(obj, default=str) + "\n").encode())
                return True
            except OSError:
                pass
    return False


def _reader(port, token, info):
    try:
        s = socket.create_connection(("127.0.0.1", port), timeout=5)
        s.settimeout(None)
        with _lock:
            state["sock"] = s
        send({"type": "hello", "token": token, "blender": info})
        state["status"], state["error"] = "connected", ""
        buf = b""
        while not state["stop"]:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                if not line.strip():
                    continue
                m = json.loads(line)
                t = m.get("type")
                if t == "ping":
                    send({"type": "pong"})
                elif t == "welcome":
                    state["bridge_protocol"] = m.get("protocol")
                    from . import account
                    account.state.update(status="idle", dirty=True)  # reload the account on (re)connect
                    with _lock:
                        queued = _outbox[:]
                        del _outbox[:]
                    for q in queued:
                        if not send(q):
                            with _lock:
                                _outbox.insert(0, q)
                            break
                elif t == "ia":
                    from .providers import imagineart
                    imagineart.on_answer(m)
                elif t == "account":
                    from . import account
                    account.on_answer(m)
                elif t == "agent":
                    state["agent"] = {"active": bool(m.get("active")), "name": m.get("name") or ""}
                elif "cmd" in m:
                    inbox.put(m)
    except Exception as e:
        state["error"] = str(e)
    finally:
        with _lock:
            if state["sock"]:
                try:
                    state["sock"].close()
                except OSError:
                    pass
            state["sock"] = None
        state["status"] = "reconnecting" if state["want"] else "disconnected"


def _start():
    if state["sock"]:
        return "already connected"
    if not getattr(prefs(), "agent_enabled", False):
        state["error"] = "Agent connections are off (ImagineArt > Agent > Allow agent connections)"
        return state["error"]
    if not getattr(bpy.app, "online_access", True):
        state["error"] = "Allow Online Access is off (Preferences > System > Network). The link is 127.0.0.1 only."
        return state["error"]
    tok_file = os.path.join(state_dir(), "token")
    if not os.path.exists(tok_file):
        state["error"] = "Bridge not running yet: start it from your AI tool (blender_status), then connect"
        return state["error"]
    with open(tok_file) as f:
        token = f.read().strip()
    info = {"version": bpy.app.version_string, "file": bpy.data.filepath, "pid": os.getpid(), "protocol": PROTOCOL}
    state["stop"] = False
    t = threading.Thread(target=_reader, args=(int(prefs().port), token, info), daemon=True)
    state["thread"] = t
    t.start()
    return "connecting"


def _watch():
    if not state["want"]:
        return None
    t = state["thread"]
    if state["sock"] is None and not (t and t.is_alive()):
        _start()
    return RETRY_S


def connect():
    state["want"] = True
    msg = _start()
    if not bpy.app.timers.is_registered(_watch):
        bpy.app.timers.register(_watch, first_interval=RETRY_S, persistent=True)
    return msg


def disconnect():
    state["want"] = False
    state["stop"] = True
    state["status"] = "disconnected"
    with _lock:
        if state["sock"]:
            try:
                state["sock"].shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
