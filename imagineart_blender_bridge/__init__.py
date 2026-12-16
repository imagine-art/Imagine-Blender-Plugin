# SPDX-License-Identifier: GPL-3.0-or-later
"""ImagineArt for Blender: let any AI agent (Claude, ChatGPT or any MCP client) drive Blender and generate images,
video, 3D and environments, with the user in control.

The model lives in the user's own AI app; it directs the work through MCP tool calls. Blender answers each call and
pushes events back (jobs finished, approvals answered) through the local bridge.

Modules: link.py (outbound connection to the local MCP bridge), commands.py (what an agent can do), safety.py
(approvals, undo checkpoints, activity), jobs.py + catalog.py + providers/ (generation on fal), this file
(preferences, sidebar, operators).
"""
import json
import os
import textwrap

import bpy
import bpy.utils.previews

from . import account, catalog, commands, gallery, jobs, link, safety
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
    # Providers. Until ImagineArt sign-in exists these are the user's own keys (stored in Blender's preferences file).
    fal_key: bpy.props.StringProperty(name="fal key", subtype='PASSWORD', default="",
                                      description="Your fal.ai API key (or set FAL_KEY). Later: ImagineArt sign-in")
    fal_base: bpy.props.StringProperty(name="Generation endpoint", default="",
                                       description="Empty = https://queue.fal.run (later the ImagineArt gateway)")
    show_gallery: bpy.props.BoolProperty(name="Generations button in the viewport", default=True,
                                         description="Show the Generations button and gallery in 3D viewports")

    def draw(self, context):
        col = self.layout.column()
        for k in ("agent_enabled", "exec_policy", "spend_policy", "approval_timeout", "auto_connect", "port",
                  "fal_key", "fal_base", "show_gallery"):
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
    tile_m: bpy.props.FloatProperty(name="Tile size", default=1.0, min=0.01, soft_max=20, unit='LENGTH',
                                    description="Real-world size one repeat of the texture covers")
    height_m: bpy.props.FloatProperty(name="Height", default=1.7, min=0.01, soft_max=50, unit='LENGTH',
                                      description="How tall the cutout card stands")
    distance_m: bpy.props.FloatProperty(name="Distance", default=40.0, min=0.1, soft_max=1000, unit='LENGTH',
                                        description="How far behind the camera's view the backdrop stands")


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
    bl_options = {'INTERNAL'}
    key: bpy.props.IntProperty(default=-1)

    def execute(self, context):
        if not safety.decide(True, self.key):
            self.report({'WARNING'}, "That request was already answered or has expired")
        return {'FINISHED'}


class IAB_OT_deny(bpy.types.Operator):
    bl_idname = "iab.deny"
    bl_label = "No"
    bl_options = {'INTERNAL'}
    key: bpy.props.IntProperty(default=-1)

    def execute(self, context):
        safety.decide(False, self.key)
        return {'FINISHED'}


class IAB_OT_request_full(bpy.types.Operator):
    """Open the agent's full request in your text viewer before you answer"""
    bl_idname = "iab.request_full"
    bl_label = "Read the full request"
    bl_options = {'INTERNAL'}
    key: bpy.props.IntProperty(default=-1)

    def execute(self, context):
        from . import platform_util
        path = safety.full_text_file(self.key)
        if path:
            platform_util.open_path(path)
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
            mode = f.get("import")
            place = ({"tile": s.tile_m} if mode == "material" else {"height": s.height_m} if mode == "cutout"
                     else {"distance": s.distance_m} if mode == "backdrop" else None)
            jid = jobs.start(s.feature, s.prompt.strip(), files, src, params, origin="user", place=place)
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


# ---------------- sidebar ----------------
class _Base:
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "ImagineArt"


_icons = {"coll": None}


def logo_icon():
    """The plugin logo for panel headers (icons/logo.png), or 0 when previews are unavailable."""
    c = _icons["coll"]
    return c["logo"].icon_id if c and "logo" in c else 0


class IAB_PT_main(_Base, bpy.types.Panel):
    bl_label = "ImagineArt"

    def draw_header(self, context):
        if logo_icon():
            self.layout.label(text="", icon_value=logo_icon())

    def draw(self, context):
        p = link.prefs()
        st = link.state
        col = self.layout.column()
        col.prop(p, "agent_enabled")
        if not p.agent_enabled:
            col.label(text="Turn this on, then ask your AI app to work in Blender", icon='INFO')
        else:
            linked = st["status"] == "connected"
            ag = st["agent"]
            if linked and ag["active"]:
                col.label(text=f"{ag['name'] or 'An agent'} is working in Blender", icon='LINKED')
            elif linked:
                col.label(text="Ready: waiting for an AI agent", icon='LINKED')
            else:
                col.label(text=f"Bridge: {st['status']}", icon='FILE_REFRESH' if st["status"] == "reconnecting" else 'UNLINKED')
                if st["error"]:
                    _wrap(col, st["error"], 38, 3)
            row = col.row()
            row.operator("iab.disconnect" if (st["sock"] or st["want"]) else "iab.connect")
        if not jobs.fal_settings()[0]:
            col.label(text="3D and panoramas (fal): add a fal key", icon='KEYINGSET')
        running = [j for j in jobs.jobs.values() if j["status"] not in ("done", "failed", "import failed", "cancelled")]
        if running:
            col.label(text=f"{len(running)} generation(s) running", icon='SORTTIME')
        n = len(jobs.gallery_items())
        col.operator("iab.gallery_toggle", text=("Close generations" if gallery.G["open"] else f"Generations ({n})"),
                     icon='IMAGE_BACKGROUND')


class IAB_OT_set_org(bpy.types.Operator):
    """Spend credits and save generations in this ImagineArt organization"""
    bl_idname = "iab.set_org"
    bl_label = "Use this organization"
    bl_options = {'INTERNAL'}
    org_id: bpy.props.StringProperty()
    org_name: bpy.props.StringProperty()

    def execute(self, context):
        if not account.request("set_org", self.org_id):
            self.report({'WARNING'}, "ImagineArt: connect first")
            return {'CANCELLED'}
        safety.log("organization", "spend", True, f"switched to {self.org_name}"[:120], "user")
        return {'FINISHED'}


class IAB_OT_account_refresh(bpy.types.Operator):
    """Reload your ImagineArt organizations and credit balance"""
    bl_idname = "iab.account_refresh"
    bl_label = "Refresh"
    bl_options = {'INTERNAL'}

    def execute(self, context):
        if not account.request("get"):
            self.report({'WARNING'}, "ImagineArt: connect first")
        return {'FINISHED'}


class IAB_MT_orgs(bpy.types.Menu):
    bl_idname = "IAB_MT_orgs"
    bl_label = "Organization"

    def draw(self, context):
        col = self.layout.column()
        for o in account.state["orgs"]:
            op = col.operator("iab.set_org", text=o["name"] + (f"  ({o['role']})" if o.get("role") else ""),
                              icon='CHECKBOX_HLT' if o.get("current") else 'CHECKBOX_DEHLT')
            op.org_id, op.org_name = o["id"], o["name"]


class IAB_PT_account(_Base, bpy.types.Panel):
    bl_label = "ImagineArt account"
    bl_parent_id = "IAB_PT_main"

    def draw(self, context):
        col = self.layout.column()
        a = account.state
        if link.state["status"] != "connected":
            col.label(text="Connect to see your account", icon='UNLINKED')
            return
        account.maybe_refresh()
        if a["signed_in"] is None:
            col.label(text="Loading..." if a["status"] == "loading" else "Not loaded", icon='SORTTIME')
            if a["status"] == "error":
                _wrap(col, a["error"], 38, 3)
            col.operator("iab.account_refresh", icon='FILE_REFRESH')
            return
        if not a["signed_in"]:
            col.label(text="Not signed in to ImagineArt", icon='USER')
            _wrap(col, "Ask your AI app to sign in to ImagineArt (imagineart_login); the sign-in opens in your browser.", 38, 4)
            col.operator("iab.account_refresh", icon='FILE_REFRESH')
            return
        cur = account.current()
        col.label(text="Organization (credits and generations):")
        row = col.row(align=True)
        row.menu("IAB_MT_orgs", text=(cur["name"] if cur else "Pick an organization"), icon='COMMUNITY')
        row.operator("iab.account_refresh", text="", icon='FILE_REFRESH')
        if a["status"] == "switching":
            col.label(text="Switching...", icon='SORTTIME')
        elif a["status"] == "error":
            _wrap(col, a["error"], 38, 3)
        bt = account.balance_text()
        if bt:
            col.label(text=bt)


MCP_CMD = ["npx", "-y", "imagineart-blender-mcp"]
SNIPPETS = {
    "setup": "npx imagineart-blender-mcp setup --yes",
    "json": json.dumps({"mcpServers": {"imagineart-blender": {"command": MCP_CMD[0], "args": MCP_CMD[1:]}}}, indent=2),
    "claude_code": "claude mcp add --scope user imagineart-blender -- " + " ".join(MCP_CMD),
    "codex": '[mcp_servers.imagineart-blender]\ncommand = "npx"\nargs = ["-y", "imagineart-blender-mcp"]\n',
}


class IAB_OT_copy_snippet(bpy.types.Operator):
    """Copy this to the clipboard"""
    bl_idname = "iab.copy_snippet"
    bl_label = "Copy"
    bl_options = {'INTERNAL'}
    kind: bpy.props.StringProperty()

    def execute(self, context):
        context.window_manager.clipboard = SNIPPETS[self.kind]
        self.report({'INFO'}, "Copied")
        return {'FINISHED'}


class IAB_PT_connect(_Base, bpy.types.Panel):
    bl_label = "Connect your AI app"
    bl_parent_id = "IAB_PT_main"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        col = self.layout.column()
        _wrap(col, "Claude, Cursor, Codex, Windsurf and other MCP apps drive Blender through the imagineart-blender "
                   "MCP server (needs Node.js).", 38, 4)
        box = col.box()
        box.label(text="Easiest: run once in a terminal", icon='CONSOLE')
        box.label(text=SNIPPETS["setup"])
        box.operator("iab.copy_snippet", text="Copy the command", icon='COPYDOWN').kind = "setup"
        col.label(text="Or add it by hand:")
        col.operator("iab.copy_snippet", text="Claude Desktop / Cursor / Windsurf (JSON)", icon='COPYDOWN').kind = "json"
        col.operator("iab.copy_snippet", text="Claude Code (command)", icon='COPYDOWN').kind = "claude_code"
        col.operator("iab.copy_snippet", text="Codex (config.toml)", icon='COPYDOWN').kind = "codex"
        _wrap(col, "ChatGPT and claude.ai (web): add https://mcp.imagine.art as a connector for ImagineArt "
                   "generation; driving Blender needs a desktop app.", 38, 4)


class IAB_PT_approvals(_Base, bpy.types.Panel):
    bl_label = "Waiting for you"
    bl_parent_id = "IAB_PT_main"

    @classmethod
    def poll(cls, context):
        return bool(safety.pending)

    def draw(self, context):
        k, p = safety.oldest()
        col = self.layout.column()
        who = link.state["agent"]["name"] or "The agent"
        n = len(safety.pending)
        col.label(text=f"{who} asks" + (f" (1 of {n})" if n > 1 else ""), icon='QUESTION')
        col.label(text=safety.ASK_TEXT[p["kind"]])
        box = col.box()
        lines = safety.wrapped(p["summary"], 38)
        for line in lines[:safety.SHOW_LINES]:
            box.label(text=line)
        if len(lines) > safety.SHOW_LINES:
            box.label(text=f"{len(lines) - safety.SHOW_LINES} more lines", icon='ERROR')
        col.operator("iab.request_full", text="Read the full request", icon='TEXT').key = k
        row = col.row()
        row.scale_y = 1.3
        row.operator("iab.approve", text="Yes", icon='CHECKMARK').key = k
        row.operator("iab.deny", text="No", icon='CANCEL').key = k


class IAB_PT_generate(_Base, bpy.types.Panel):
    bl_label = "Generate"
    bl_parent_id = "IAB_PT_main"

    def draw(self, context):
        s = context.scene.iab
        col = self.layout.column()
        col.prop(s, "group")
        col.prop(s, "feature")
        try:
            f = catalog.get(s.feature) if s.feature else None
        except KeyError:
            f = None
        if not f:
            return
        if f.get("premium"):
            col.label(text="Premium: needs a paid ImagineArt plan", icon='SOLO_ON')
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
        mode = f.get("import")
        if mode == "material":
            n = len([o for o in context.selected_objects if o.type == 'MESH'])
            col.label(text=f"Applies to the selected meshes ({n})", icon='MATERIAL' if n else 'ERROR')
            col.prop(s, "tile_m")
        elif mode == "cutout":
            col.label(text="Stands at the 3D cursor, facing the camera", icon='IMAGE_RGB_ALPHA')
            col.prop(s, "height_m")
        elif mode == "backdrop":
            col.label(text="Fills the scene camera's view", icon='OUTLINER_OB_CAMERA' if context.scene.camera else 'ERROR')
            col.prop(s, "distance_m")
        elif mode == "sound":
            col.label(text=f"Sequencer, at frame {context.scene.frame_current}", icon='SOUND')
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


CLASSES = (IAB_OT_request_full, IAB_OT_copy_snippet, IAB_Prefs, IAB_State, IAB_OT_connect, IAB_OT_disconnect, IAB_OT_approve, IAB_OT_deny, IAB_OT_generate,
           IAB_OT_cancel_job,
           IAB_OT_set_org, IAB_OT_account_refresh, IAB_MT_orgs,
           IAB_PT_main, IAB_PT_account, IAB_PT_connect, IAB_PT_approvals, IAB_PT_generate, IAB_PT_safety,
           IAB_PT_settings, IAB_PT_activity)


def _auto():
    try:
        p = link.prefs()
        if p.auto_connect and p.agent_enabled:
            connect()
    except Exception:
        pass
    return None


_last_active = [0.0]


@bpy.app.handlers.persistent
def _user_active(*_a):
    """The user is working in this Blender: tell the bridge (at most every 10 s) so agents default to it."""
    import time as _t
    if _t.time() - _last_active[0] > 10 and link.state.get("status") == "connected":
        _last_active[0] = _t.time()
        link.send({"type": "active"})


def register():
    try:
        _icons["coll"] = bpy.utils.previews.new()
        _icons["coll"].load("logo", os.path.join(os.path.dirname(__file__), "icons", "logo.png"), 'IMAGE')
    except Exception:
        _icons["coll"] = None  # no icon is fine (e.g. a background Blender)
    for c in CLASSES:
        bpy.utils.register_class(c)
    bpy.types.Scene.iab = bpy.props.PointerProperty(type=IAB_State)
    jobs.load_history()
    gallery.register()
    bpy.app.timers.register(lambda: (jobs.resume(), None)[1], first_interval=2.0)  # jobs still running at last close
    _start_pump()
    bpy.app.timers.register(_auto, first_interval=1.0)
    if _user_active not in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.append(_user_active)


def unregister():
    link.disconnect()
    for fn in (safety.pump, link._watch):
        if bpy.app.timers.is_registered(fn):
            bpy.app.timers.unregister(fn)
    if _user_active in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.remove(_user_active)
    gallery.unregister()
    del bpy.types.Scene.iab
    if _icons["coll"] is not None:
        bpy.utils.previews.remove(_icons["coll"])
        _icons["coll"] = None
    for c in reversed(CLASSES):
        bpy.utils.unregister_class(c)
