# SPDX-License-Identifier: GPL-3.0-or-later
"""ImagineArt Blender Bridge: dials out to the imagineart-blender bridge on 127.0.0.1 (Blender opens no port).

Protocol (docs/ARCHITECTURE.md): TCP, newline-delimited JSON. First line is a hello with the token from
<state>/token. Commands arrive on a socket thread, are queued, and run on Blender's main thread through
bpy.app.timers (bpy is not thread safe). Replies go back on the same socket.
"""
import contextlib
import io
import json
import os
import queue
import re
import socket
import sys
import threading
import traceback

import bpy

PROTOCOL = 1
_q = queue.Queue()
_state = {"sock": None, "thread": None, "status": "disconnected", "error": "", "stop": False, "want": False}
_lock = threading.Lock()


def _state_dir():
    if os.environ.get("IAB_STATE_DIR"):
        return os.environ["IAB_STATE_DIR"]
    if sys.platform == "darwin":
        return os.path.expanduser("~/Library/Application Support/ImagineArtBlender")
    if os.name == "nt":
        return os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "ImagineArtBlender")
    return os.path.expanduser("~/.local/share/ImagineArtBlender")


def _prefs():
    return bpy.context.preferences.addons[__package__].preferences


def _send(obj):
    with _lock:
        s = _state["sock"]
        if s:
            try:
                s.sendall((json.dumps(obj, default=str) + "\n").encode())
            except OSError:
                pass


# ---------------- commands (main thread) ----------------
def cmd_info(args):
    C, sc = bpy.context, bpy.context.scene
    us = sc.unit_settings
    return {
        "file": bpy.data.filepath, "dirty": bpy.data.is_dirty, "version": bpy.app.version_string,
        "scene": sc.name, "frame": sc.frame_current, "frames": [sc.frame_start, sc.frame_end],
        "fps": sc.render.fps / sc.render.fps_base, "engine": sc.render.engine,
        "camera": sc.camera.name if sc.camera else None,
        "active": C.view_layer.objects.active.name if C.view_layer.objects.active else None,
        "selected": [o.name for o in C.view_layer.objects if o.select_get()][:100],
        "counts": {"objects": len(bpy.data.objects), "materials": len(bpy.data.materials),
                   "collections": len(bpy.data.collections)},
        "units": {"system": us.system, "length": us.length_unit, "scale_length": us.scale_length},
    }


def cmd_exec(args):
    import ast
    code = args.get("code", "")
    ns = {"bpy": bpy, "C": bpy.context, "D": bpy.data, "__name__": "__iab__"}
    tree = ast.parse(code, "<iab>", "exec")
    last = None
    if tree.body and isinstance(tree.body[-1], ast.Expr):
        last = ast.Expression(tree.body.pop().value)
    out, err = io.StringIO(), io.StringIO()
    result = None
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        exec(compile(tree, "<iab>", "exec"), ns)
        if last is not None:
            result = eval(compile(last, "<iab>", "eval"), ns)
    try:
        json.dumps(result)
    except (TypeError, ValueError):
        result = repr(result)
    return {"result": result, "stdout": out.getvalue()[-20000:], "stderr": err.getvalue()[-20000:]}


def _view3d():
    for win in bpy.context.window_manager.windows:
        for area in win.screen.areas:
            if area.type == 'VIEW_3D':
                region = next((r for r in area.regions if r.type == 'WINDOW'), None)
                if region:
                    return win, area, region
    return None


def cmd_screenshot(args):
    file = args["file"]
    if os.path.exists(file):
        raise FileExistsError(f"{file} exists")
    v = _view3d()
    if not v:
        raise RuntimeError("no 3D viewport open")
    win, area, region = v
    sc = bpy.context.scene
    pct, fmt = sc.render.resolution_percentage, sc.render.image_settings.file_format
    try:
        sc.render.resolution_percentage = int(args.get("percentage", 50))
        sc.render.image_settings.file_format = 'PNG'
        with bpy.context.temp_override(window=win, area=area, region=region):
            bpy.ops.render.opengl(view_context=True)
        img = bpy.data.images.get("Render Result")
        img.save_render(file)
    finally:
        sc.render.resolution_percentage, sc.render.image_settings.file_format = pct, fmt
    return {"file": file}


_VER = re.compile(r"^(.*)_v(\d{3})\.blend$")


def cmd_save_version(args):
    fp = bpy.data.filepath
    if not fp:
        raise RuntimeError("file was never saved: save it once as <name>_v001.blend")
    d, name = os.path.split(fp)
    m = _VER.match(name)
    base = m.group(1) if m else name[:-6]
    top = 0
    for sub in (d, os.path.join(d, "_archive"), os.path.join(d, "_archive", "previous-versions")):
        try:
            names = os.listdir(sub)
        except OSError:
            continue
        for n in names:
            mm = re.match(re.escape(base) + r"_v(\d{3})\.", n)
            if mm:
                top = max(top, int(mm.group(1)))
    new = os.path.join(d, f"{base}_v{top + 1:03d}.blend")
    if os.path.exists(new):
        raise FileExistsError(new)
    bpy.ops.wm.save_as_mainfile(filepath=new, relative_remap=True)
    return {"file": new, "previous": fp}


COMMANDS = {"info": cmd_info, "exec": cmd_exec, "screenshot": cmd_screenshot, "save_version": cmd_save_version}


def _pump():
    """Timer on the main thread: run queued commands."""
    try:
        while True:
            m = _q.get_nowait()
            fn = COMMANDS.get(m.get("cmd"))
            try:
                if not fn:
                    raise KeyError(f"unknown cmd {m.get('cmd')}")
                _send({"id": m["id"], "ok": True, "result": fn(m.get("args") or {})})
            except Exception as e:
                _send({"id": m["id"], "ok": False, "error": f"{type(e).__name__}: {e}",
                       "traceback": traceback.format_exc()})
    except queue.Empty:
        pass
    return 0.05 if _state.get("want", True) else None


# ---------------- socket thread ----------------
def _reader(port, token, info):
    try:
        s = socket.create_connection(("127.0.0.1", port), timeout=5)
        s.settimeout(None)
        with _lock:
            _state["sock"] = s
        _send({"type": "hello", "token": token, "blender": info})
        _state["status"], _state["error"] = "connected", ""
        buf = b""
        while not _state["stop"]:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                if not line.strip():
                    continue
                m = json.loads(line)
                if m.get("type") == "ping":
                    _send({"type": "pong"})
                elif "cmd" in m:
                    _q.put(m)
    except Exception as e:
        _state["error"] = str(e)
    finally:
        with _lock:
            if _state["sock"]:
                try:
                    _state["sock"].close()
                except OSError:
                    pass
            _state["sock"] = None
        _state["status"] = "disconnected"


RETRY_S = 3.0


def connect():
    """User intent: stay connected. Retries every RETRY_S while wanted (bridge restarts, late bridge start)."""
    _state["want"] = True
    msg = _start()
    if not bpy.app.timers.is_registered(_watch):
        bpy.app.timers.register(_watch, first_interval=RETRY_S, persistent=True)
    return msg


def _watch():
    """Main-thread timer: reconnect when the link dropped and the user has not pressed Disconnect."""
    if not _state.get("want"):
        return None
    t = _state.get("thread")
    if _state["sock"] is None and not (t and t.is_alive()):
        _state["status"] = "reconnecting"
        _start()
    return RETRY_S


def _start():
    if _state["sock"]:
        return "already connected"
    if not getattr(bpy.app, "online_access", True):
        _state["error"] = "Allow Online Access is off (Preferences > System > Network). The bridge is 127.0.0.1 only."
        return _state["error"]
    tok_file = os.path.join(_state_dir(), "token")
    if not os.path.exists(tok_file):
        _state["error"] = f"no token at {tok_file}: start the bridge first (blender_status or blender_bridge_start)"
        return _state["error"]
    with open(tok_file) as f:
        token = f.read().strip()
    info = {"version": bpy.app.version_string, "file": bpy.data.filepath, "pid": os.getpid(), "protocol": PROTOCOL}
    _state["stop"] = False
    t = threading.Thread(target=_reader, args=(_prefs().port, token, info), daemon=True)
    _state["thread"] = t
    t.start()
    if not bpy.app.timers.is_registered(_pump):
        bpy.app.timers.register(_pump, first_interval=0.05, persistent=True)
    return "connecting"


def disconnect():
    _state["want"] = False
    _state["stop"] = True
    with _lock:
        if _state["sock"]:
            try:
                _state["sock"].shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


# ---------------- UI ----------------
class IAB_Prefs(bpy.types.AddonPreferences):
    bl_idname = __package__
    port: bpy.props.IntProperty(name="Bridge port", default=int(os.environ.get("IAB_BLENDER_PORT", 9346)), min=1024, max=65535)
    auto_connect: bpy.props.BoolProperty(name="Connect when Blender starts", default=False)

    def draw(self, context):
        self.layout.prop(self, "port")
        self.layout.prop(self, "auto_connect")


class IAB_OT_connect(bpy.types.Operator):
    bl_idname = "iab.connect"
    bl_label = "Connect"
    bl_description = "Connect to the local imagineart-blender bridge"

    def execute(self, context):
        self.report({'INFO'}, f"ImagineArt Bridge: {connect()}")
        return {'FINISHED'}


class IAB_OT_disconnect(bpy.types.Operator):
    bl_idname = "iab.disconnect"
    bl_label = "Disconnect"

    def execute(self, context):
        disconnect()
        return {'FINISHED'}


class IAB_PT_panel(bpy.types.Panel):
    bl_label = "ImagineArt Bridge"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "ImagineArt"

    def draw(self, context):
        col = self.layout.column()
        col.label(text=f"Status: {_state['status']}")
        if _state["error"]:
            col.label(text=_state["error"][:80], icon='ERROR')
        col.operator("iab.disconnect" if (_state["sock"] or _state.get("want")) else "iab.connect")


CLASSES = (IAB_Prefs, IAB_OT_connect, IAB_OT_disconnect, IAB_PT_panel)


def _auto():
    try:
        if _prefs().auto_connect:
            connect()
    except Exception:
        pass
    return None


def register():
    for c in CLASSES:
        bpy.utils.register_class(c)
    bpy.app.timers.register(_auto, first_interval=1.0)


def unregister():
    disconnect()
    if bpy.app.timers.is_registered(_pump):
        bpy.app.timers.unregister(_pump)
    for c in reversed(CLASSES):
        bpy.utils.unregister_class(c)
