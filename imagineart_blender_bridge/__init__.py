# SPDX-License-Identifier: GPL-3.0-or-later
"""ImagineArt for Blender: generate images, video, 3D and environments, and work with an AI agent, with the user in control.

Modules: link.py (outbound connection to the local MCP bridge), commands.py (what an agent can do), safety.py
(approvals, undo checkpoints, activity), jobs.py + catalog.py + providers/ (generation on fal), agent.py (the
prompt box's chat agent), this file (preferences, sidebar, operators).
"""
import json
import os
import textwrap

import bpy

from . import agent, catalog, commands, jobs, link, promptbar, safety
from .providers import ProviderError

link.PACKAGE = __package__


def _start_pump():
    if not bpy.app.timers.is_registered(safety.pump):
        bpy.app.timers.register(safety.pump, first_interval=0.05, persistent=True)


def connect():
    msg = link.connect()
    _start_pump()
    return msg


def _agent_toggled(self, context):
    if not self.agent_enabled:
        link.disconnect()
        for k, p in list(safety.pending.items()):
            if p["origin"] == "mcp":
                safety.decide(False, k)


POLICY_ITEMS = [("ask", "Ask me each time", "Show what the agent wants to do and wait for Yes / No"),
                ("allow", "Always allow", "No questions"),
                ("deny", "Never", "Refuse")]


# ---------------- preferences ----------------
class IAB_Prefs(bpy.types.AddonPreferences):
    bl_idname = __package__
    agent_enabled: bpy.props.BoolProperty(
        name="Allow external agents", default=False, update=_agent_toggled,
        description="Let AI agents outside Blender (Claude, Codex... through the imagineart-blender MCP) connect")
    exec_policy: bpy.props.EnumProperty(name="Run Python", default="ask", items=POLICY_ITEMS)
    spend_policy: bpy.props.EnumProperty(name="Agent generations", default="ask", items=POLICY_ITEMS,
                                         description="When an agent wants to start a paid generation")
    approval_timeout: bpy.props.IntProperty(name="Approval timeout (s)", default=90, min=10, max=900)
    port: bpy.props.IntProperty(name="Bridge port", default=9346, min=1024, max=65535)
    auto_connect: bpy.props.BoolProperty(name="Connect when Blender starts", default=False)
    show_prompt_bar: bpy.props.BoolProperty(name="Prompt box in the viewport", default=True,
                                            description="Show the ImagineArt prompt box at the bottom of 3D viewports",
                                            update=lambda self, ctx: promptbar.redraw_all())
    # Providers. Until ImagineArt sign-in exists these are the user's own keys (stored in Blender's preferences file).
    fal_key: bpy.props.StringProperty(name="fal key", subtype='PASSWORD', default="",
                                      description="Your fal.ai API key (or set FAL_KEY). Later: ImagineArt sign-in")
    fal_base: bpy.props.StringProperty(name="Generation endpoint", default="",
                                       description="Empty = https://queue.fal.run (later the ImagineArt gateway)")
    llm_key: bpy.props.StringProperty(name="Chat key", subtype='PASSWORD', default="",
                                      description="OpenRouter (or any OpenAI-compatible) key; later ImagineArt credits")
    llm_base: bpy.props.StringProperty(name="Chat endpoint", default="",
                                       description="Empty = https://openrouter.ai/api/v1 (later the ImagineArt gateway)")
    llm_model: bpy.props.StringProperty(name="Chat model", default="",
                                        description="Empty = anthropic/claude-sonnet-5.5")

    def draw(self, context):
        col = self.layout.column()
        for k in ("show_prompt_bar", "agent_enabled", "exec_policy", "spend_policy", "approval_timeout", "auto_connect", "port",
                  "fal_key", "fal_base", "llm_key", "llm_base", "llm_model"):
            col.prop(self, k)


# ---------------- per-scene UI state ----------------
_feature_items = []  # Blender needs these kept alive for dynamic enums


def _features_cb(self, context):
    _feature_items.clear()
    try:
        for f in catalog.in_group(self.group):
            _feature_items.append((f["id"], f["label"], f.get("description", "")))
    except Exception as e:
        _feature_items.append(("", f"catalog error: {e}", ""))
    return _feature_items or [("", "(none yet)", "")]


class IAB_State(bpy.types.PropertyGroup):
    group: bpy.props.EnumProperty(name="Group", items=[(g, n, "") for g, n in catalog.GROUPS])
    feature: bpy.props.EnumProperty(name="Model", items=_features_cb)
    prompt: bpy.props.StringProperty(name="Prompt", default="")
    source: bpy.props.EnumProperty(name="Input", default="none", items=[
        ("none", "None", "No input image"), ("viewport", "Viewport", "A capture of the 3D viewport"),
        ("camera", "Camera", "A render through the scene camera (OpenGL)"), ("file", "Image file", "A file on disk")])
    image_file: bpy.props.StringProperty(name="Image", subtype='FILE_PATH')
    aspect: bpy.props.StringProperty(name="Aspect", default="")
    duration: bpy.props.StringProperty(name="Duration", default="")
    seed: bpy.props.IntProperty(name="Seed", default=-1, min=-1, description="-1 = random")
    negative: bpy.props.StringProperty(name="Avoid", default="")
    extra: bpy.props.StringProperty(name="Extra JSON", default="", description='More provider fields, e.g. {"steps": 30}')
    chat_input: bpy.props.StringProperty(name="Ask", default="")


def _wrap(col, text, width=38, limit=40):
    n = 0
    for para in str(text).splitlines() or [""]:
        for line in textwrap.wrap(para, width) or [""]:
            col.label(text=line)
            n += 1
            if n >= limit:
                col.label(text="...")
                return


# ---------------- operators ----------------
class IAB_OT_connect(bpy.types.Operator):
    bl_idname = "iab.connect"
    bl_label = "Connect"
    bl_description = "Connect to the local imagineart-blender bridge and stay connected"

    def execute(self, context):
        msg = connect()
        self.report({'INFO'} if msg in ("connecting", "already connected") else {'WARNING'}, f"ImagineArt: {msg}")
        return {'FINISHED'}


class IAB_OT_disconnect(bpy.types.Operator):
    bl_idname = "iab.disconnect"
    bl_label = "Disconnect"

    def execute(self, context):
        link.disconnect()
        return {'FINISHED'}


class IAB_OT_approve(bpy.types.Operator):
    bl_idname = "iab.approve"
    bl_label = "Yes"
    bl_description = "Allow what the agent asked for (an undo step is saved first for edits)"

    def execute(self, context):
        safety.decide(True)
        return {'FINISHED'}


class IAB_OT_deny(bpy.types.Operator):
    bl_idname = "iab.deny"
    bl_label = "No"

    def execute(self, context):
        safety.decide(False)
        return {'FINISHED'}


class IAB_OT_generate(bpy.types.Operator):
    bl_idname = "iab.generate"
    bl_label = "Generate"
    bl_description = "Start this generation (it runs in the background; the result lands in the scene)"

    def execute(self, context):
        s = context.scene.iab
        try:
            f = catalog.get(s.feature)
            knobs = f.get("knobs", {})
            params = {}
            for k, prop in (("aspect", "aspect"), ("duration", "duration"), ("negative", "negative")):
                v = getattr(s, prop).strip()
                if k in knobs and v:
                    params[knobs[k]] = int(v) if v.isdigit() and k == "duration" else v
            if "seed" in knobs and s.seed >= 0:
                params[knobs["seed"]] = s.seed
            if s.extra.strip():
                params.update(json.loads(s.extra))
            files = [bpy.path.abspath(s.image_file)] if s.source == "file" and s.image_file else []
            src = s.source if s.source in ("viewport", "camera") else None
            jid = jobs.start(s.feature, s.prompt.strip(), files, src, params, origin="user")
            safety.log("generate", "spend", True, f"{f['label']} started", "user")
            self.report({'INFO'}, f"ImagineArt: {f['label']} started ({jid})")
        except (ProviderError, ValueError, KeyError, OSError, RuntimeError) as e:
            self.report({'ERROR'}, f"ImagineArt: {e}")
            return {'CANCELLED'}
        return {'FINISHED'}


class IAB_OT_cancel_job(bpy.types.Operator):
    bl_idname = "iab.cancel_job"
    bl_label = "Cancel"
    job: bpy.props.StringProperty()

    def execute(self, context):
        jobs.cancel(self.job)
        return {'FINISHED'}


class IAB_OT_chat_send(bpy.types.Operator):
    bl_idname = "iab.chat_send"
    bl_label = "Send"
    bl_description = "Send to the ImagineArt agent"

    def execute(self, context):
        s = context.scene.iab
        if agent.send(s.chat_input):
            s.chat_input = ""
        return {'FINISHED'}


class IAB_OT_chat_stop(bpy.types.Operator):
    bl_idname = "iab.chat_stop"
    bl_label = "Stop"

    def execute(self, context):
        agent.stop()
        return {'FINISHED'}


class IAB_OT_chat_new(bpy.types.Operator):
    bl_idname = "iab.chat_new"
    bl_label = "New chat"

    def execute(self, context):
        agent.new_chat()
        return {'FINISHED'}


# ---------------- sidebar ----------------
class _Base:
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "ImagineArt"


class IAB_PT_main(_Base, bpy.types.Panel):
    bl_label = "ImagineArt"

    def draw(self, context):
        col = self.layout.column()
        fal_key, _ = jobs.fal_settings()
        chat_key = agent.chat_settings()[0]
        if not fal_key or not chat_key:
            col.label(text="Add your keys in Settings below", icon='KEYINGSET')
        row = col.row()
        row.scale_y = 1.3
        row.operator("iab.prompt_focus", text="Describe what you'd want to generate", icon='ADD')
        col.prop(link.prefs(), "show_prompt_bar")
        running = [j for j in jobs.jobs.values() if j["status"] not in ("done", "failed", "import failed")]
        if running:
            col.label(text=f"{len(running)} generation(s) running", icon='SORTTIME')


class IAB_PT_approvals(_Base, bpy.types.Panel):
    bl_label = "Waiting for you"
    bl_parent_id = "IAB_PT_main"

    @classmethod
    def poll(cls, context):
        return bool(safety.pending)

    def draw(self, context):
        p = next(iter(safety.pending.values()))
        col = self.layout.column()
        who = "The chat agent" if p["origin"] == "chat" else "An external agent"
        col.label(text=f"{who} asks ({len(safety.pending)})", icon='QUESTION')
        col.label(text=safety.ASK_TEXT[p["kind"]])
        box = col.box()
        _wrap(box, p["summary"], 38, 25)
        row = col.row()
        row.scale_y = 1.3
        row.operator("iab.approve", text="Yes", icon='CHECKMARK')
        row.operator("iab.deny", text="No", icon='CANCEL')


class IAB_PT_agent(_Base, bpy.types.Panel):
    bl_label = "Conversation"
    bl_options = {'DEFAULT_CLOSED'}
    bl_parent_id = "IAB_PT_main"

    def draw(self, context):
        s = context.scene.iab
        col = self.layout.column()
        tr = agent.state["transcript"][-10:]
        if not tr:
            col.label(text="Ask for anything: build, light, generate...", icon='INFO')
        for e in tr:
            icon = {"user": 'USER', "assistant": 'OUTLINER_OB_LIGHT', "tool": 'TOOL_SETTINGS',
                    "error": 'ERROR'}.get(e["role"], 'INFO')
            box = col.box()
            box.label(text=e["role"] if e["role"] != "assistant" else "ImagineArt", icon=icon)
            _wrap(box, e["text"], 38, 14 if e["role"] == "assistant" else 3)
        if agent.state["busy"]:
            col.label(text=agent.state["status"] or "working...", icon='SORTTIME')
        row = col.row(align=True)
        row.prop(s, "chat_input", text="")
        row.operator("iab.chat_stop" if agent.state["busy"] else "iab.chat_send",
                     text="" , icon='CANCEL' if agent.state["busy"] else 'PLAY')
        row = col.row()
        row.operator("iab.chat_new", icon='FILE_NEW')
        u = agent.state["usage"]
        row.label(text=f"tokens {u['prompt'] + u['completion']:,}")


class IAB_PT_generate(_Base, bpy.types.Panel):
    bl_label = "Generate"
    bl_parent_id = "IAB_PT_main"

    def draw(self, context):
        s = context.scene.iab
        col = self.layout.column()
        col.row().prop(s, "group", expand=True)
        col.prop(s, "feature")
        try:
            f = catalog.get(s.feature) if s.feature else None
        except KeyError:
            f = None
        if not f:
            return
        if f.get("description"):
            _wrap(col, f["description"], 38, 3)
        inp, knobs = f.get("inputs", {}), f.get("knobs", {})
        if inp.get("prompt"):
            col.prop(s, "prompt")
        if inp.get("image") or inp.get("images"):
            col.prop(s, "source")
            if s.source == "file":
                col.prop(s, "image_file")
            if inp.get("image_required") and s.source == "none":
                col.label(text="This model needs an input image", icon='ERROR')
        if inp.get("mesh"):
            n = len([o for o in context.selected_objects if o.type == 'MESH'])
            col.label(text=f"Input: selected mesh ({n} selected)", icon='MESH_DATA' if n else 'ERROR')
        if f.get("license"):
            _wrap(col, f"Licence: {f['license']}", 38, 2)
        if "aspect" in knobs:
            col.prop(s, "aspect", text=f"Aspect ({', '.join(f.get('aspect_values', [])[:4])})")
        if "duration" in knobs:
            col.prop(s, "duration", text=f"Duration ({', '.join(map(str, f.get('duration_values', [])))})")
        if "negative" in knobs:
            col.prop(s, "negative")
        if "seed" in knobs:
            col.prop(s, "seed")
        col.prop(s, "extra")
        if f.get("price"):
            col.label(text=f"Cost: {f['price']}", icon='INFO')
        row = col.row()
        row.scale_y = 1.4
        row.operator("iab.generate", icon='PLAY')
        recent = list(jobs.jobs.values())[-6:][::-1]
        if recent:
            box = col.box()
            for j in recent:
                r = box.row()
                icon = {'done': 'CHECKMARK', 'failed': 'ERROR', 'import failed': 'ERROR'}.get(j["status"], 'SORTTIME')
                r.label(text=f"{j['label'][:22]}  {j['status']}", icon=icon)
                if icon == 'SORTTIME':
                    r.operator("iab.cancel_job", text="", icon='X').job = j["id"]
                if j.get("error"):
                    _wrap(box, j["error"], 38, 2)


class IAB_PT_connection(_Base, bpy.types.Panel):
    bl_label = "External agents (MCP)"
    bl_parent_id = "IAB_PT_main"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        p = link.prefs()
        st = link.state
        col = self.layout.column()
        col.prop(p, "agent_enabled")
        icon = {'connected': 'LINKED', 'reconnecting': 'FILE_REFRESH'}.get(st["status"], 'UNLINKED')
        col.label(text=f"Agent link: {st['status']}", icon=icon)
        if st["error"] and st["status"] != "connected":
            _wrap(col, st["error"], 38, 3)
        row = col.row()
        row.enabled = bool(p.agent_enabled)
        row.operator("iab.disconnect" if (st["sock"] or st["want"]) else "iab.connect")


class IAB_PT_safety(_Base, bpy.types.Panel):
    bl_label = "Safety"
    bl_parent_id = "IAB_PT_main"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        p = link.prefs()
        col = self.layout.column()
        col.prop(p, "exec_policy")
        col.prop(p, "spend_policy")
        col.prop(p, "approval_timeout")
        col.label(text="Agent edits are undoable (Ctrl+Z).", icon='LOOP_BACK')


class IAB_PT_settings(_Base, bpy.types.Panel):
    bl_label = "Settings"
    bl_parent_id = "IAB_PT_main"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        p = link.prefs()
        col = self.layout.column()
        col.label(text="Generation (fal.ai for now)")
        col.prop(p, "fal_key")
        col.prop(p, "fal_base")
        col.separator()
        col.label(text="Agent chat (OpenRouter for now)")
        col.prop(p, "llm_key")
        col.prop(p, "llm_base")
        col.prop(p, "llm_model")
        col.label(text="Keys are kept in Blender's preferences file.", icon='INFO')
        col.label(text="Results go to <blend folder>/imagineart/")


class IAB_PT_activity(_Base, bpy.types.Panel):
    bl_label = "Activity"
    bl_parent_id = "IAB_PT_main"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        col = self.layout.column()
        if not safety.activity:
            col.label(text="No agent activity yet")
        for a in list(safety.activity)[-12:][::-1]:
            col.label(text=f"{a['t']} {a['origin']}  {a['cmd']}  {a['note']}"[:80], icon='CHECKMARK' if a["ok"] else 'ERROR')


CLASSES = (IAB_Prefs, IAB_State, IAB_OT_connect, IAB_OT_disconnect, IAB_OT_approve, IAB_OT_deny, IAB_OT_generate,
           IAB_OT_cancel_job, IAB_OT_chat_send, IAB_OT_chat_stop, IAB_OT_chat_new,
           IAB_PT_main, IAB_PT_approvals, IAB_PT_agent, IAB_PT_generate, IAB_PT_connection, IAB_PT_safety,
           IAB_PT_settings, IAB_PT_activity)


def _auto():
    try:
        p = link.prefs()
        if p.auto_connect and p.agent_enabled:
            connect()
    except Exception:
        pass
    return None


def register():
    for c in CLASSES:
        bpy.utils.register_class(c)
    bpy.types.Scene.iab = bpy.props.PointerProperty(type=IAB_State)
    promptbar.register()
    jobs.load_history()
    agent.load()
    _start_pump()
    bpy.app.timers.register(_auto, first_interval=1.0)


def unregister():
    link.disconnect()
    agent.stop()
    for fn in (safety.pump, link._watch):
        if bpy.app.timers.is_registered(fn):
            bpy.app.timers.unregister(fn)
    promptbar.unregister()
    del bpy.types.Scene.iab
    for c in reversed(CLASSES):
        bpy.utils.unregister_class(c)
