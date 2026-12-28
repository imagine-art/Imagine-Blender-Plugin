# SPDX-License-Identifier: GPL-3.0-or-later
"""The link to the imagineart-blender bridge: Blender dials out to 127.0.0.1 (it opens no port).

TCP, newline-delimited JSON. The first line is a hello with the token from <state>/token. A socket thread only reads
and queues; every command runs on Blender's main thread from the `pump` timer (bpy is not thread safe).
Connect means "stay connected": a watch timer retries every RETRY_S until the user presses Disconnect.
Two reasons to connect: AI apps (the "Let AI apps use Blender" toggle) and the panel's own use (sign-in, the
account, generating from the sidebar). With only the second, commands from AI apps are refused (safety.handle).
When nothing answers, the plugin starts the bridge itself from <state>/install.json (written by the MCP).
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
         "for_user": False, "refused": False, "service_started": 0.0,
         "bridge_protocol": None, "agent": {"active": False, "name": ""}}
_lock = threading.Lock()


def prefs():
    """Add-on preferences; tests replace this with a plain namespace."""
    try:
        return bpy.context.preferences.addons[PACKAGE].preferences
    except (KeyError, AttributeError):
        return types.SimpleNamespace(port=int(os.environ.get("IAB_BLENDER_PORT", 9346)), agent_enabled=False,
                                     exec_policy="allow", exec_mode="guarded", spend_policy="allow", auto_connect=False)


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
        try:
            s = socket.create_connection(("127.0.0.1", port), timeout=5)
        except ConnectionRefusedError:
            state["refused"] = True  # nothing listening: the main thread may start the bridge (_watch)
            raise
        state["refused"] = False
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
                    for i, q in enumerate(queued):
                        if not send(q):  # the link is down again: this one and all after it wait for the next welcome
                            with _lock:
                                _outbox[:0] = queued[i:]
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
    if not getattr(prefs(), "agent_enabled", False) and not state["for_user"]:
        state["error"] = "AI apps are off (ImagineArt > Let AI apps use Blender)"
        return state["error"]
    if not getattr(bpy.app, "online_access", True):
        state["error"] = "Allow Online Access is off (Preferences > System > Network). The link is 127.0.0.1 only."
        return state["error"]
    tok_file = os.path.join(state_dir(), "token")
    if not os.path.exists(tok_file):
        msg = start_service()
        state["error"] = msg if msg != "starting" else "Starting the ImagineArt connection..."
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
        if state["refused"]:
            start_service()
        _start()
    return RETRY_S


def install_info():
    """{node, cli, version} the MCP left in <state>/install.json, or None (never installed on this computer)."""
    try:
        with open(os.path.join(state_dir(), "install.json"), encoding="utf-8") as f:
            d = json.load(f)
        return d if d.get("node") and d.get("cli") and os.path.exists(d["node"]) and os.path.exists(d["cli"]) else None
    except (OSError, ValueError):
        return None


def start_service():
    """Start the bridge in the background (the same one AI apps start), at most every 20 s. 'starting' or why not."""
    import subprocess
    import time as _t
    if _t.time() - state["service_started"] < 20:
        return "starting"
    info = install_info()
    if info is None:
        return "The ImagineArt connection isn't installed: Set up an AI app (the setup command installs it)"
    env = dict(os.environ)
    env.setdefault("IAB_STATE_DIR", state_dir())
    kw = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL, "env": env,
          "close_fds": True}
    if os.name == "nt":
        kw["creationflags"] = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    else:
        kw["start_new_session"] = True
    try:
        subprocess.Popen([info["node"], info["cli"], "bridge"], **kw)
    except OSError as e:
        return f"Could not start the ImagineArt connection: {e}"
    state["service_started"] = _t.time()
    state["refused"] = False
    return "starting"


def connect(for_user=False):
    """for_user: the panel needs the account or a generation (works with AI apps off)."""
    state["want"] = True
    state["for_user"] = state["for_user"] or for_user
    msg = _start()
    if not bpy.app.timers.is_registered(_watch):
        bpy.app.timers.register(_watch, first_interval=RETRY_S, persistent=True)
    return msg


def connect_then(fn, timeout=25.0):
    """Main thread: connect for the panel, then run fn() once connected (or fn(error) after timeout)."""
    import time as _t
    connect(for_user=True)
    t0 = _t.time()

    def tick():
        if state["status"] == "connected":
            fn(None)
            return None
        if _t.time() - t0 > timeout:
            fn(state["error"] or "could not reach the ImagineArt connection")
            return None
        return 0.25
    bpy.app.timers.register(tick, first_interval=0.1)


def agents_allowed():
    return bool(getattr(prefs(), "agent_enabled", False))


def disconnect():
    state["want"] = False
    state["for_user"] = False
    state["stop"] = True
    state["status"] = "disconnected"
    with _lock:
        if state["sock"]:
            try:
                state["sock"].shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
