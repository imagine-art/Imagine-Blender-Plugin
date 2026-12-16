# SPDX-License-Identifier: GPL-3.0-or-later
"""The in-Blender agent: the prompt box in the ImagineArt sidebar talks to a chat model (OpenAI-compatible:
OpenRouter now, the ImagineArt gateway billed in credits later) that can use the same commands an external MCP
agent can, through the same safety rules (Python and paid generations need the user's yes by default).

The conversation runs on a worker thread; each tool call is handed to the main thread (pump) and the worker waits.
"""
import base64
import json
import os
import queue
import threading
import time

from . import link
from .providers import ProviderError
from .providers.llm import DEFAULT_BASE, DEFAULT_MODEL, ChatClient

SYSTEM = """You are the ImagineArt assistant inside Blender. You help the user build and change their scene and \
generate images, video, 3D models and environments.
- Look before you act: call get_scene (and look for a picture) before editing; check results after.
- Prefer the typed tools. Use run_python only when no tool fits; keep the code short and readable, because the user \
reads and approves it. Blender's Python API: bpy, C = bpy.context, D = bpy.data.
- generate starts a paid job: pick the feature with list_features, write a clear prompt, and say what you are making.
- Units: Blender works in metres internally. Never change Unit Scale.
- Reply briefly: what you did, what you saw, what the user could do next."""

TOOLS = [
    ("get_scene", "Summary of the open scene: objects, collections, render settings, selection.",
     {"limit": {"type": "integer", "description": "max objects, default 200"}}, [], "scene_summary"),
    ("get_object", "One object in detail: transform, bounds, materials, modifiers, mesh stats.",
     {"name": {"type": "string"}}, ["name"], "object_detail"),
    ("look", "See the scene: a picture of the 3D viewport (what the user sees) or through the scene camera.",
     {"view": {"type": "string", "enum": ["viewport", "camera"]}}, [], "screenshot"),
    ("import_model", "Import a model file (.glb .gltf .fbx .obj .stl .ply .usd .blend) into its own collection.",
     {"file": {"type": "string", "description": "absolute path"}}, ["file"], "import_asset"),
    ("run_python", "Run Python in Blender (the user approves it first). Last expression is returned.",
     {"code": {"type": "string"}}, ["code"], "exec"),
    ("list_features", "List generation features (image, video, model3d, environment, tools) with their inputs.",
     {"group": {"type": "string", "enum": ["image", "video", "model3d", "environment", "tools"]}}, [], "list_features"),
    ("generate", "Start a paid generation and wait for the result to land in the scene (the user approves it first).",
     {"feature": {"type": "string", "description": "feature id from list_features"},
      "prompt": {"type": "string"},
      "source": {"type": "string", "enum": ["none", "viewport", "camera"],
                 "description": "use a capture of the viewport or camera as the input image"},
      "image_files": {"type": "array", "items": {"type": "string"}, "description": "absolute paths of input images"},
      "params": {"type": "object", "description": "extra provider fields, optional"}}, ["feature"], "generate"),
    ("save_version", "Save the file as the next free name_v### (never overwrites).", {}, [], "save_version"),
]
TOOL_CMD = {t[0]: t[4] for t in TOOLS}

state = {"messages": [], "transcript": [], "busy": False, "status": "", "usage": {"prompt": 0, "completion": 0},
         "stop": False}
_calls = queue.Queue()  # (cmd, args, holder dict with Event)


def chat_settings():
    p = link.prefs()
    key = (getattr(p, "llm_key", "") or os.environ.get("IAB_LLM_KEY") or os.environ.get("OPENROUTER_API_KEY") or "").strip()
    base = (getattr(p, "llm_base", "") or os.environ.get("IAB_LLM_BASE") or DEFAULT_BASE).strip()
    model = (getattr(p, "llm_model", "") or os.environ.get("IAB_LLM_MODEL") or DEFAULT_MODEL).strip()
    return key, base, model


def _tool_specs():
    return [{"type": "function", "function": {"name": n, "description": d,
             "parameters": {"type": "object", "properties": props, "required": req}}}
            for n, d, props, req, _ in TOOLS]


def _file():
    return os.path.join(link.state_dir(), "chat.json")


def save():
    try:
        os.makedirs(link.state_dir(), exist_ok=True)
        with open(_file(), "w") as f:
            json.dump({"messages": state["messages"][-200:], "transcript": state["transcript"][-200:],
                       "usage": state["usage"]}, f)
    except OSError:
        pass


def load():
    try:
        with open(_file()) as f:
            d = json.load(f)
        state.update(messages=d.get("messages", []), transcript=d.get("transcript", []),
                     usage=d.get("usage", state["usage"]))
    except (OSError, ValueError):
        pass


def new_chat():
    if state["busy"]:
        return False
    state.update(messages=[], transcript=[], status="")
    save()
    return True


def _say(role, text):
    state["transcript"].append({"role": role, "text": text, "t": time.strftime("%H:%M")})


def _main(cmd, args, timeout):
    """Worker thread: run a command on the main thread through safety and wait for its reply."""
    holder = {"ev": threading.Event()}
    _calls.put((cmd, args, holder))
    if not holder["ev"].wait(timeout):
        return False, {"error": f"{cmd} timed out"}
    return holder["ok"], holder["res"]


def pump():
    """Main thread: hand queued tool calls to safety."""
    from . import safety
    while True:
        try:
            cmd, args, holder = _calls.get_nowait()
        except queue.Empty:
            return

        def reply(ok, res, holder=holder):
            holder["ok"], holder["res"] = ok, res
            holder["ev"].set()
        safety.submit(cmd, args, reply, origin="chat")


def _call_tool(name, args):
    """Worker thread. Returns (text for the model, optional image path to show it)."""
    approval = float(getattr(link.prefs(), "approval_timeout", 90)) + 30
    cmd = TOOL_CMD.get(name)
    if not cmd:
        return json.dumps({"error": f"unknown tool {name}"}), None
    if name == "look":
        shot = os.path.join(link.state_dir(), "captures", f"agent_{time.strftime('%Y%m%d_%H%M%S')}_{os.getpid()}.png")
        os.makedirs(os.path.dirname(shot), exist_ok=True)
        ok, res = _main(cmd, {"file": shot, "view": args.get("view", "viewport"), "percentage": 50}, 120)
        return json.dumps(res if not ok else {"ok": True, "note": "picture attached below"}), (shot if ok else None)
    if name == "generate":
        a = {"feature": args.get("feature"), "prompt": args.get("prompt", ""), "params": args.get("params") or {},
             "_origin": "chat"}
        if args.get("source") in ("viewport", "camera"):
            a["source"] = args["source"]
        if args.get("image_files"):
            a["image_files"] = args["image_files"]
        ok, res = _main(cmd, a, approval)
        if not ok:
            return json.dumps(res), None
        jid = res["job"]
        state["status"] = f"generating ({args.get('feature')})..."
        t0 = time.time()
        while time.time() - t0 < 1200 and not state["stop"]:
            time.sleep(2)
            ok, j = _main("job_status", {"job": jid}, 30)
            if ok and j["status"] in ("done", "failed", "import failed"):
                return json.dumps({k: j.get(k) for k in ("status", "imported", "files", "error")}), None
        return json.dumps({"job": jid, "status": "still running; check job_status later"}), None
    timeout = approval if cmd == "exec" else 300
    ok, res = _main(cmd, args, timeout)
    text = json.dumps(res, default=str)
    if len(text) > 30000:
        text = text[:30000] + "... (truncated)"
    return text, None


def _worker(prompt):
    try:
        key, base, model = chat_settings()
        client = ChatClient(key, base, model)
        if not state["messages"]:
            state["messages"].append({"role": "system", "content": SYSTEM})
        state["messages"].append({"role": "user", "content": prompt})
        for _ in range(24):  # tool rounds per prompt
            if state["stop"]:
                _say("system", "Stopped.")
                break
            state["status"] = "thinking..."
            msg, usage = client.chat(state["messages"], _tool_specs())
            state["usage"]["prompt"] += int(usage.get("prompt_tokens", 0) or 0)
            state["usage"]["completion"] += int(usage.get("completion_tokens", 0) or 0)
            calls = msg.get("tool_calls") or []
            entry = {"role": "assistant", "content": msg.get("content") or ""}
            if calls:
                entry["tool_calls"] = calls
            state["messages"].append(entry)
            if msg.get("content"):
                _say("assistant", msg["content"])
            if not calls:
                break
            images = []
            for c in calls:
                fn = c.get("function", {})
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except ValueError:
                    args = {}
                state["status"] = f"{fn.get('name')}..."
                _say("tool", f"{fn.get('name')} {json.dumps(args)[:160]}")
                text, img = _call_tool(fn.get("name"), args)
                state["messages"].append({"role": "tool", "tool_call_id": c.get("id"), "content": text})
                if img:
                    images.append(img)
            for img in images:  # pictures go back as a user turn (tool results are text only)
                with open(img, "rb") as f:
                    uri = "data:image/png;base64," + base64.b64encode(f.read()).decode()
                state["messages"].append({"role": "user", "content": [
                    {"type": "text", "text": "Picture from the look tool:"},
                    {"type": "image_url", "image_url": {"url": uri}}]})
        else:
            _say("system", "Stopped after 24 tool rounds.")
    except ProviderError as e:
        _say("error", str(e))
    except Exception as e:
        _say("error", f"{type(e).__name__}: {e}")
    finally:
        # images are large: keep them out of the saved history, the model has already seen them
        for m in state["messages"]:
            if isinstance(m.get("content"), list):
                m["content"] = [x if x.get("type") == "text" else {"type": "text", "text": "[picture]"} for x in m["content"]]
        state["busy"] = False
        state["status"] = ""
        save()


ATTACH_NOTE = {
    "viewport": "The user attached the 3D viewport as the reference: for image, video or 3D from it, call generate "
                "with source=\"viewport\" (look with view=\"viewport\" to see it).",
    "camera": "The user attached the scene camera view as the reference: use source=\"camera\" in generate "
              "(look with view=\"camera\" to see it).",
    "selection": "The user attached the selected mesh: tools features (retexture, remesh, rig) use the selection.",
}


def send(prompt, attach=None):
    """Main thread (UI). Starts a turn; returns False if one is running. attach: viewport | camera | selection."""
    prompt = (prompt or "").strip()
    if not prompt or state["busy"]:
        return False
    state["busy"], state["stop"] = True, False
    _say("user", prompt + (f"  [{attach}]" if attach else ""))
    full = prompt + (f"\n\n[{ATTACH_NOTE[attach]}]" if attach in ATTACH_NOTE else "")
    threading.Thread(target=_worker, args=(full,), daemon=True).start()
    return True


def stop():
    state["stop"] = True
