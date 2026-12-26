# SPDX-License-Identifier: GPL-3.0-or-later
"""ImagineArt for Blender: let any AI agent (Claude, ChatGPT or any MCP client) drive Blender and generate images,
video, 3D and environments, with the user in control.

The model lives in the user's own AI app; it directs the work through MCP tool calls. Blender answers each call and
pushes events back (jobs finished, approvals answered) through the local bridge.

Modules: link.py (outbound connection to the local MCP bridge), commands.py (what an agent can do), safety.py
(approvals, undo checkpoints, activity), jobs.py + catalog.py + providers/ (generation on ImagineArt), this file
(preferences, sidebar, operators).
"""
import json
import os
import textwrap

import bpy
import bpy.utils.previews

from . import account, catalog, commands, gallery, jobs, link, safety, studio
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
    if self.agent_enabled:
        connect()
    elif not link.state["for_user"]:
        link.disconnect()
    # else: stay connected for the panel (account, generating); AI-app commands are refused (safety.handle)


# Numbers keep saved settings meaningful: 0 was "Ask me each time" (removed 2026-12-16; reads as "" = Allow).
POLICY_ITEMS = [("allow", "Allow", "AI apps can do this without asking", 'CHECKMARK', 1),
                ("deny", "Never", "Refuse it", 'CANCEL', 2)]


# ---------------- preferences ----------------
class IAB_Prefs(bpy.types.AddonPreferences):
    bl_idname = __package__
    agent_enabled: bpy.props.BoolProperty(
        name="Let AI apps use Blender", default=False, update=_agent_toggled,
        description="Turn this on, then ask your AI app (Claude, Cursor, Codex...) to work in Blender. "
                    "It also connects this Blender to your ImagineArt account")
    exec_policy: bpy.props.EnumProperty(name="Run Python", default="allow", items=POLICY_ITEMS,
                                        description="Whether AI apps may run Python in this Blender. "
                                                    "Its edits are undoable (Ctrl+Z)")
    exec_mode: bpy.props.EnumProperty(name="Python safety", default="guarded",
                                      items=(("guarded", "Guarded", "Scene code runs; no system commands, network, add-on "
                                              "installs, preference writes or files outside the project"),
                                             ("full", "Full", "Any Python (only for trusted agents)"),
                                             ("off", "Off", "No Python; typed commands still work")),
                                      description="How much an AI app's Python may do")
    spend_policy: bpy.props.EnumProperty(name="Paid generations", default="allow", items=POLICY_ITEMS,
                                         description="Whether AI apps may start generations that use credits")
    port: bpy.props.IntProperty(name="Bridge port", default=9346, min=1024, max=65535)
    auto_connect: bpy.props.BoolProperty(name="Connect when Blender starts", default=False)
    show_gallery: bpy.props.BoolProperty(name="Generations button in the viewport", default=True,
                                         description="Show the Generations button and gallery in 3D viewports")

    def draw(self, context):
        lay = self.layout
        for title, icon, keys in (("Connection", 'LINKED', ("agent_enabled", "auto_connect", "port")),
                                  ("Permissions", 'LOCKED', ("exec_policy", "exec_mode", "spend_policy")),
                                  ("Viewport", 'IMAGE_BACKGROUND', ("show_gallery",))):
            box = lay.box()
            box.label(text=title, icon=icon)
            for k in keys:
                box.prop(self, k)
        box = lay.box()
        box.label(text="Generation: ImagineArt (your account)", icon='CHECKMARK')
        box.label(text="Results go to <blend folder>/imagineart/")
        box = lay.box()
        box.label(text="Set up an AI app", icon='CONSOLE')
        _draw_setup(box)


# ---------------- per-scene UI state ----------------
_feature_items = []  # Blender needs these kept alive for dynamic enums
GROUP_ICONS = {"image": 'IMAGE_DATA', "video": 'FILE_MOVIE', "material": 'MATERIAL', "environment": 'WORLD',
               "cutout": 'IMAGE_RGB_ALPHA', "audio": 'SOUND', "model3d": 'MESH_MONKEY'}


def _features_cb(self, context):
    _feature_items.clear()
    try:
        for i, f in enumerate(catalog.in_group(self.group)):
            tip = f.get("description", "") + (f"\nLicence: {f['license']}" if f.get("license") else "")
            label = _short_label(f["label"]) + (" (beta)" if f.get("beta") else "")
            _feature_items.append((f["id"], label, tip, 'SOLO_ON' if f.get("premium") else 'NONE', i))
    except Exception as e:
        _feature_items.append(("", f"catalog error: {e}", ""))
    return _feature_items or [("", "(none yet)", "")]


# ---------------- 3D model settings (catalog settings_schema) ----------------
M3D_PRESETS = [("draft", "Draft", "Fast and light: 2k texture, no PBR, about 20,000 faces"),
               ("standard", "Standard", "The everyday default: about 50,000 faces"),
               ("hero", "Hero", "Close-up quality: PBR, 4k textures, high-detail geometry, about 150,000 faces "
                                "(may cost more credits)"),
               ("game", "Game", "Game-ready: PBR, quad topology, about 30,000 faces, 2k textures"),
               ("print", "Print", "3D printing: high detail, about 200,000 faces, untextured where the model allows")]


def _m3d_specs():
    """Every 3D setting across the catalog's models, by name: (merged spec, {model: spec})."""
    out = {}
    try:
        feats = catalog.features()
    except Exception:
        feats = []
    for f in feats:
        for model, lst in (f.get("settings_schema") or {}).items():
            for sp in lst:
                merged, per = out.setdefault(sp["name"], (dict(sp), {}))
                per[model] = sp
                if sp["type"] == "enum":
                    merged["choices"] = list(dict.fromkeys(merged["choices"] + sp["choices"]))
    return out


def _m3d_annotations():
    """One property per known setting (the value) plus use_<name> (True once the user sets it: only those are sent)."""
    ann = {}
    for name, (sp, _per) in _m3d_specs().items():
        nice = name.replace("_", " ").capitalize()
        t, h = sp["type"], sp.get("help", "")
        if t == "bool":
            ann[name] = bpy.props.BoolProperty(name=nice, default=bool(sp.get("default")), description=h)
        elif t == "enum":
            ann[name] = bpy.props.EnumProperty(name=nice, description=h, default=sp.get("default") or sp["choices"][0],
                                               items=[(c, c, "") for c in sp["choices"]])
        elif t == "int":
            kw = {k: sp[k] for k in ("min", "max") if sp.get(k) is not None}
            ann[name] = bpy.props.IntProperty(name=nice, description=h, default=int(sp.get("default") or kw.get("min", 0)), **kw)
        else:
            kw = {k: sp[k] for k in ("min", "max") if sp.get(k) is not None}
            ann[name] = bpy.props.FloatProperty(name=nice, description=h, default=float(sp.get("default") or 0.0), **kw)
        ann["use_" + name] = bpy.props.BoolProperty(name="Set " + nice, default=False,
                                                    description="Send this setting (off: the preset or the server default)")
    return ann


IAB_M3DSettings = type("IAB_M3DSettings", (bpy.types.PropertyGroup,), {"__annotations__": _m3d_annotations()})


def _m3d_model(s, f):
    return _model_for(f, s.ia_model) or (f.get("defaults") or {}).get("model") or ""


def _m3d_schema(f, model):
    return (f.get("settings_schema") or {}).get(model) or []


def _m3d_user_settings(s, f):
    """The settings the user set in Advanced, for the chosen model only."""
    out = {}
    for sp in _m3d_schema(f, _m3d_model(s, f)):
        n = sp["name"]
        if getattr(s.m3d, "use_" + n, False):
            out[n] = getattr(s.m3d, n)
    return out


class IAB_OT_m3d_setting(bpy.types.Operator):
    """Set this model setting yourself (starts at the preset's value or the server default), or go back to it"""
    bl_idname = "iab.m3d_setting"
    bl_label = "Model setting"
    bl_options = {'INTERNAL'}
    name: bpy.props.StringProperty()
    action: bpy.props.EnumProperty(items=[("edit", "Edit", ""), ("reset", "Reset", ""), ("reset_all", "Reset all", "")])

    def execute(self, context):
        s = context.scene.iab
        m = s.m3d
        if self.action == "reset_all":
            for n in _m3d_specs():
                setattr(m, "use_" + n, False)
            return {'FINISHED'}
        if self.action == "reset":
            setattr(m, "use_" + self.name, False)
            return {'FINISHED'}
        f = _current_feature(s) or {}
        model = _m3d_model(s, f)
        start = _m3d_preset_value(f, s.m3d_preset, model, self.name)
        if start is None:
            start = next((sp.get("default") for sp in _m3d_schema(f, model) if sp["name"] == self.name), None)
        if start is not None:
            try:
                setattr(m, self.name, start)
            except (TypeError, ValueError):
                pass
        setattr(m, "use_" + self.name, True)
        return {'FINISHED'}


def _m3d_preset_value(f, preset, model, name):
    return (((f.get("presets") or {}).get(preset) or {}).get("settings") or {}).get(model, {}).get(name)


def _draw_m3d_preset(col, s, f):
    """3D: the quality preset, with the cost note when the choice may cost more."""
    col.prop(s, "m3d_preset", text="Quality")
    pre = (f.get("presets") or {}).get(s.m3d_preset) or {}
    used = _m3d_user_settings(s, f)
    if pre.get("cost_note") or any(str(v) in ("4k", "8k", "2048master") for v in used.values()) or \
            used.get("enable_pbr") or (used.get("target_polycount") or 0) > 100000:
        col.label(text="Hero, 4k/8k and PBR may cost more credits", icon='INFO')


def _draw_m3d_settings(body, s, f):
    """3D, in Advanced: the chosen model's own settings (only the ones set here are sent)."""
    model = _m3d_model(s, f)
    used = _m3d_user_settings(s, f)
    schema = _m3d_schema(f, model)
    if not schema:
        body.label(text=f"{model or 'This model'}: settings pass through as Extra JSON", icon='INFO')
        return
    body.label(text=f"{model} settings (unset: preset, else server default)")
    for sp in schema:
        n = sp["name"]
        row = body.row(align=True)
        if getattr(s.m3d, "use_" + n):
            sub = row.row(align=True)
            sub.alert = sp["type"] == "enum" and getattr(s.m3d, n) not in sp["choices"]  # a choice another model has
            sub.prop(s.m3d, n)
            op = row.operator("iab.m3d_setting", text="", icon='X')
            op.name, op.action = n, "reset"
        else:
            pv = _m3d_preset_value(f, s.m3d_preset, model, n)
            dv = sp.get("default")
            shown = (f"{pv} (preset)" if pv is not None else
                     f"{'auto' if dv is None else dv} (server default)")
            op = row.operator("iab.m3d_setting", text=f"{n.replace('_', ' ').capitalize()}: {shown}", emboss=True)
            op.name, op.action = n, "edit"
    if used:
        op = body.operator("iab.m3d_setting", text="Reset all to the preset", icon='LOOP_BACK')
        op.name, op.action = "", "reset_all"


class IAB_State(bpy.types.PropertyGroup):
    group: bpy.props.EnumProperty(name="Group", items=[(g, n, n, GROUP_ICONS.get(g, 'NONE'), i)
                                                       for i, (g, n) in enumerate(catalog.GROUPS)],
                                  update=lambda self, ctx: _group_changed(self))
    feature: bpy.props.EnumProperty(name="Feature", items=_features_cb, description="What to make")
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
    ia_model: bpy.props.StringProperty(name="Model", default="",
                                       description="Which ImagineArt model makes it (empty: ImagineArt's default)")
    aspect_e: bpy.props.EnumProperty(name="Aspect", items=lambda self, ctx: _values_items(self, "aspect_values"))
    duration_e: bpy.props.EnumProperty(name="Duration", items=lambda self, ctx: _values_items(self, "duration_values"))
    studio_prompt: bpy.props.StringProperty(name="Look", default="",
                                            description="What the camera view should become, e.g. a photoreal street at dusk")
    studio_count: bpy.props.IntProperty(name="Results", default=1, min=1, max=4,
                                        description="Images per Render frame")
    studio_shot_model: bpy.props.StringProperty(name="Shot model", default="")
    studio_source: bpy.props.EnumProperty(
        name="Source", default='CAMERA',
        items=[('CAMERA', "Scene Camera", "Studio shows and renders what the scene camera sees"),
               ('VIEW', "3D View", "Studio follows the 3D view as you navigate it")])
    studio_model: bpy.props.StringProperty(name="Model", default="")
    studio_motion: bpy.props.StringProperty(name="Motion", default="", description="How the picked image should move")
    distance_m: bpy.props.FloatProperty(name="Distance", default=40.0, min=0.1, soft_max=1000, unit='LENGTH',
                                        description="How far behind the camera's view the backdrop stands")
    m3d_preset: bpy.props.EnumProperty(name="Quality", items=M3D_PRESETS, default="standard",
                                       description="3D quality preset (Advanced settings you set win over it)")
    m3d: bpy.props.PointerProperty(type=IAB_M3DSettings)


def _group_changed(s):
    """A new group starts at its first feature (the enum keeps the old index otherwise)."""
    items = _features_cb(s, None)
    if items and items[0][0]:
        s.feature = items[0][0]


_values_cache = {}


def _values_items(self, field):
    """Aspect / duration dropdown: the feature's allowed values, first item = the model's default."""
    try:
        vals = [str(v) for v in catalog.get(self.feature).get(field) or []]
    except (KeyError, TypeError):
        vals = []
    key = (field, tuple(vals))
    if key not in _values_cache:
        unit = "s" if field == "duration_values" else ""
        _values_cache[key] = [("_", "Default", "The model's default")] + [
            (v, v + (unit if v.isdigit() else ""), "") for v in vals]
    return _values_cache[key]


def _current_feature(s):
    try:
        return catalog.get(s.feature) if s.feature else None
    except KeyError:
        return None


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


class IAB_OT_generate(bpy.types.Operator):
    bl_idname = "iab.generate"
    bl_label = "Generate"
    bl_description = "Start this generation (it runs in the background; the result lands in the scene)"

    def execute(self, context):
        s = context.scene.iab
        try:
            f = catalog.get(s.feature)
        except KeyError as e:
            self.report({'ERROR'}, f"ImagineArt: {e}")
            return {'CANCELLED'}
        if f.get("provider") == "imagineart" and link.state["status"] != "connected":
            def go(err):  # connected (or not) a moment later: start it then
                if err:
                    gallery.flash(f"ImagineArt: {err}"[:90])
                    return
                try:
                    _launch(bpy.context.scene.iab, f)
                except (ProviderError, ValueError, KeyError, OSError, RuntimeError) as e:
                    gallery.flash(f"ImagineArt: {e}"[:90])
            link.connect_then(go)
            self.report({'INFO'}, "ImagineArt: connecting, the generation starts in a moment")
            return {'FINISHED'}
        try:
            jid = _launch(s, f)
            self.report({'INFO'}, f"ImagineArt: {f['label']} started ({jid})")
        except (ProviderError, ValueError, KeyError, OSError, RuntimeError) as e:
            self.report({'ERROR'}, f"ImagineArt: {e}")
            return {'CANCELLED'}
        return {'FINISHED'}


def _launch(s, f):
    """Start the sidebar's generation from the scene's settings. Returns the job id."""
    knobs = f.get("knobs", {})
    inp = f.get("inputs", {})
    takes_image = bool(inp.get("image") or inp.get("images"))  # the panel hides the fields a feature doesn't take
    params = {}
    for k, prop in (("aspect", "aspect"), ("duration", "duration"), ("negative", "negative")):
        v = getattr(s, prop).strip()
        if k in ("aspect", "duration") and f.get(k + "_values"):
            v = getattr(s, k + "_e")
            v = "" if v == "_" else v
        if k in knobs and v:
            params[knobs[k]] = int(v) if v.isdigit() and k == "duration" else v
    if "seed" in knobs and s.seed >= 0:
        params[knobs["seed"]] = s.seed
    if s.extra.strip():
        params.update(json.loads(s.extra))
    if _model_for(f, s.ia_model):
        params["model"] = s.ia_model
    if f.get("presets"):  # 3D: the quality preset, then the Advanced settings the user set (they win)
        if s.m3d_preset in f["presets"]:
            params["preset"] = s.m3d_preset
        mine = _m3d_user_settings(s, f)
        if mine:
            params["settings"] = {**(params.get("settings") or {}), **mine}
    files = [bpy.path.abspath(s.image_file)] if takes_image and s.source == "file" and s.image_file else []
    src = s.source if takes_image and s.source in ("viewport", "camera") else None
    mode = f.get("import")
    place = ({"tile": s.tile_m} if mode == "material" else {"height": s.height_m} if mode == "cutout"
             else {"distance": s.distance_m} if mode == "backdrop" else None)
    prompt = s.prompt.strip() if inp.get("prompt") else ""
    jid = jobs.start(s.feature, prompt, files, src, params, origin="user", place=place)
    safety.log("generate", "spend", True, f"{f['label']} started", "user")
    return jid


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


def _short_label(label):
    import re
    return re.sub(r"\s*\(ImagineArt[^)]*\)", "", label)


def _draw_jobs(layout):
    """Running jobs, and failed ones until dismissed; finished work is in the gallery."""
    show = [j for j in jobs.jobs.values() if not j.get("dismissed") and j["status"] not in ("done", "cancelled")]
    if not show:
        return
    box = layout.box()
    for j in show[-5:]:
        bad = j["status"] in ("failed", "import failed")
        r = box.row()
        r.label(text=f"{_short_label(j['label'])[:22]}  {jobs.status_text(j['status'])}",
                icon='ERROR' if bad else 'SORTTIME')
        if bad:
            r.operator("iab.dismiss_job", text="", icon='X', emboss=False).job = j["id"]
            if j.get("error"):
                _wrap(box, j["error"], 36, 2)
        else:
            r.operator("iab.cancel_job", text="", icon='X', emboss=False).job = j["id"]


class IAB_PT_main(_Base, bpy.types.Panel):
    bl_label = "ImagineArt"

    def draw_header(self, context):
        if logo_icon():
            self.layout.label(text="", icon_value=logo_icon())

    def draw_header_preset(self, context):
        st, p = link.state, link.prefs()
        icon = ('LINKED' if st["status"] == "connected"
                else 'UNLINKED' if p.agent_enabled else 'NONE')
        if icon != 'NONE':
            self.layout.label(text="", icon=icon)
        self.layout.operator("iab.open_prefs", text="", icon='PREFERENCES', emboss=False)

    def draw(self, context):
        p = link.prefs()
        st = link.state
        col = self.layout.column()
        row = col.row()
        row.scale_y = 1.3
        if isinstance(p, bpy.types.AddonPreferences):
            row.prop(p, "agent_enabled", toggle=True, icon='LINKED' if p.agent_enabled else 'UNLINKED')
        else:  # loaded without its preferences (a script import, not an installed extension)
            row.label(text="Install the extension to connect", icon='ERROR')
        if p.agent_enabled:
            ag = st["agent"]
            if st["status"] == "connected":
                col.label(text=f"{ag['name'] or 'Your AI app'} is working" if ag["active"] else "Ready for your AI app",
                          icon='CHECKMARK')
            else:
                r = col.row()
                r.label(text="Reconnecting..." if st["status"] == "reconnecting" else "Not connected",
                        icon='FILE_REFRESH' if st["status"] == "reconnecting" else 'UNLINKED')
                r.operator("iab.connect", text="Retry")
                if st["error"]:
                    _wrap(col, st["error"], 36, 2)
        if not st["agent"]["name"]:
            col.popover("IAB_PT_setup_pop", text="Set up an AI app", icon='HELP')
        _draw_jobs(col)
        n = len(jobs.gallery_items())
        row = col.row(align=True)
        row.operator("iab.gallery_toggle", text=("Close generations" if gallery.G["open"] else f"Generations ({n})"),
                     icon='IMAGE_BACKGROUND')
        row.operator("iab.studio_open", text="Studio", icon='WINDOW')


class IAB_OT_open_prefs(bpy.types.Operator):
    """ImagineArt preferences: connection, permissions"""
    bl_idname = "iab.open_prefs"
    bl_label = "ImagineArt preferences"
    bl_options = {'INTERNAL'}

    def execute(self, context):
        bpy.ops.preferences.addon_show(module=__package__)
        return {'FINISHED'}


class IAB_OT_dismiss_job(bpy.types.Operator):
    """Hide this failed job (it stays in the activity log)"""
    bl_idname = "iab.dismiss_job"
    bl_label = "Dismiss"
    bl_options = {'INTERNAL'}
    job: bpy.props.StringProperty()

    def execute(self, context):
        if self.job in jobs.jobs:
            jobs.jobs[self.job]["dismissed"] = True
        return {'FINISHED'}


_model_items_keep = []


def _model_for(f, model):
    """The picked model only where it belongs: a feature with its own list (3D) takes only those, an image or video
    feature never takes a 3D one (the pick is shared across features)."""
    if not model:
        return ""
    if f.get("models"):
        return model if model in f["models"] else ""
    if f.get("model_kind"):
        return "" if any(model in (g.get("models") or []) for g in catalog.features()) else model
    return ""


def _pick_model_items(self, context):
    try:
        kind = _current_feature(context.scene.iab).get("model_kind")
    except AttributeError:
        kind = None
    _model_items_keep.clear()
    _model_items_keep.append(("_", "ImagineArt default", "Let ImagineArt pick"))
    try:
        own = _current_feature(context.scene.iab).get("models") or []
    except AttributeError:
        own = []
    for i, m in enumerate(own):  # a fixed list (3D: list_options has no 3D catalog)
        _model_items_keep.append((m, m + ("  (default)" if i == 0 else ""), ""))
    for m in account.models(kind) if kind and not own else []:
        _model_items_keep.append((m["id"], m["id"] + ("  (default)" if m.get("default") else ""), ""))
    return _model_items_keep


class IAB_OT_pick_model(bpy.types.Operator):
    """Pick the ImagineArt model (type to search)"""
    bl_idname = "iab.pick_model"
    bl_label = "Model"
    bl_options = {'INTERNAL'}
    bl_property = "model"
    model: bpy.props.EnumProperty(items=_pick_model_items)

    def invoke(self, context, event):
        context.window_manager.invoke_search_popup(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        context.scene.iab.ia_model = "" if self.model == "_" else self.model
        return {'FINISHED'}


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


class IAB_OT_sign_in(bpy.types.Operator):
    """Sign in with your ImagineArt account in the browser (the sign-in stays on this computer, never in Blender)"""
    bl_idname = "iab.sign_in"
    bl_label = "Sign in to ImagineArt"
    bl_options = {'INTERNAL'}
    connect_only: bpy.props.BoolProperty(default=False, options={'SKIP_SAVE'})

    def execute(self, context):
        if self.connect_only:  # signed in before: just connect and load the account
            link.connect(for_user=True)
            return {'FINISHED'}
        if link.state["status"] == "connected":
            account.request("login")
        else:
            account.state.update(status="signing_in", at=__import__("time").time(), dirty=True)
            link.connect_then(lambda err: account.request("login") if not err else
                              account.state.update(status="error", error=err, dirty=True))
        self.report({'INFO'}, "ImagineArt: finish signing in in your browser")
        return {'FINISHED'}


class IAB_OT_account_refresh(bpy.types.Operator):
    """Reload your ImagineArt organizations and credit balance"""
    bl_idname = "iab.account_refresh"
    bl_label = "Refresh"
    bl_options = {'INTERNAL'}

    def execute(self, context):
        account.state["models"].clear()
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
    bl_label = "Account"
    bl_parent_id = "IAB_PT_main"

    def draw_header_preset(self, context):
        b = account.state["balance"]
        if b and account.state["signed_in"]:
            self.layout.label(text=str(b.get("display") or b.get("credits")))

    def draw(self, context):
        col = self.layout.column()
        a = account.state
        if link.state["status"] != "connected" and a["status"] != "signing_in":
            if link.install_info() is None:
                col.label(text="Set up the ImagineArt connection", icon='INFO')
                col.popover("IAB_PT_setup_pop", text="How to set it up", icon='HELP')
                return
            if link.state["want"]:
                col.label(text="Connecting...", icon='SORTTIME')
                return
            r = col.row()
            r.scale_y = 1.3
            r.operator("iab.sign_in", text="Sign in to ImagineArt" if not _was_signed_in() else "Show my account",
                       icon='USER').connect_only = _was_signed_in()
            return
        account.maybe_refresh()
        if a["status"] == "signing_in":
            r = col.row()
            r.enabled = False
            r.scale_y = 1.3
            r.operator("iab.sign_in", text="Finish signing in in your browser", icon='SORTTIME')
            return
        if a["signed_in"] is None:
            col.label(text="Loading..." if a["status"] == "loading" else "Could not load your account",
                      icon='SORTTIME' if a["status"] == "loading" else 'ERROR')
            if a["status"] == "error":
                _wrap(col, a["error"], 36, 2)
                col.operator("iab.account_refresh", text="Retry", icon='FILE_REFRESH')
            return
        if not a["signed_in"]:
            if a.get("expired"):
                col.label(text="Your sign-in expired", icon='ERROR')
            r = col.row()
            r.scale_y = 1.3
            r.operator("iab.sign_in", text="Sign in again" if a.get("expired") else "Sign in to ImagineArt", icon='USER')
            if a["status"] == "error":
                _wrap(col, a["error"], 36, 2)
            return
        cur = account.current()
        row = col.row(align=True)
        row.menu("IAB_MT_orgs", text=(cur["name"] if cur else "Pick an organization"), icon='COMMUNITY')
        row.operator("iab.account_refresh", text="", icon='FILE_REFRESH')
        if a["status"] == "switching":
            col.label(text="Switching...", icon='SORTTIME')
        elif a["status"] == "error":
            _wrap(col, a["error"], 36, 2)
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


_setup = {"proc": None, "status": "", "log": ""}
SETUP_PACKAGE = "imagineart-blender-mcp"


def _setup_poll():
    p = _setup["proc"]
    if p is None:
        return None
    if p.poll() is None:
        return 0.5
    _setup["proc"] = None
    _setup["status"] = "done" if p.returncode == 0 else "failed"
    if p.returncode == 0:
        connect_soon = link.install_info()
        if connect_soon:
            link.connect(for_user=True)
            _start_pump()
    for w in bpy.context.window_manager.windows:
        for a in w.screen.areas:
            a.tag_redraw()
    return None


class IAB_OT_run_setup(bpy.types.Operator):
    """Install the ImagineArt connection and add it to the AI apps on this computer (Claude, Cursor, Codex...).
    Runs the same setup command as a terminal would; needs Node.js"""
    bl_idname = "iab.run_setup"
    bl_label = "Set it up for me"
    bl_options = {'INTERNAL'}

    def execute(self, context):
        import subprocess
        from . import platform_util
        if _setup["proc"] is not None:
            return {'CANCELLED'}
        cmd = os.environ.get("IAB_SETUP_CMD")  # tests: a stand-in command
        if cmd:
            import shlex
            argv = shlex.split(cmd, posix=os.name != "nt")
            argv = [a[1:-1] if len(a) > 1 and a[0] == a[-1] == '"' else a for a in argv]  # Windows split keeps the quotes
        else:
            npx = platform_util.find_tool("npx")
            if not npx:
                self.report({'WARNING'}, "ImagineArt: Node.js is needed first (free): nodejs.org")
                return {'CANCELLED'}
            argv = [npx, "-y", SETUP_PACKAGE + "@latest", "setup", "--yes"]
        os.makedirs(link.state_dir(), exist_ok=True)
        _setup["log"] = os.path.join(link.state_dir(), "setup.log")
        env = dict(os.environ)
        env["PATH"] = os.pathsep.join([os.path.dirname(argv[0]), env.get("PATH", "")])
        try:
            with open(_setup["log"], "w", encoding="utf-8") as log:
                _setup["proc"] = subprocess.Popen(argv, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=env)
        except OSError as e:
            self.report({'ERROR'}, f"ImagineArt: could not run the setup: {e}")
            return {'CANCELLED'}
        _setup["status"] = "running"
        bpy.app.timers.register(_setup_poll, first_interval=0.5)
        return {'FINISHED'}


def _draw_setup(col):
    from . import platform_util
    st = _setup["status"]
    if st == "running":
        col.label(text="Setting up...", icon='SORTTIME')
    elif st == "done":
        col.label(text="Done: restart your AI app", icon='CHECKMARK')
    elif st == "failed":
        col.label(text="Setup failed", icon='ERROR')
        col.operator("iab.open_setup_log", text="Show what happened", icon='TEXT')
    if st != "running":
        if platform_util.find_tool("node") or os.environ.get("IAB_SETUP_CMD"):
            r = col.row()
            r.scale_y = 1.3
            r.operator("iab.run_setup", icon='IMPORT')
        else:
            col.label(text="Needs Node.js (free)", icon='INFO')
            col.operator("wm.url_open", text="Get Node.js", icon='URL').url = "https://nodejs.org/en/download"
    col.separator()
    col.label(text="Or run once in a terminal:", icon='CONSOLE')
    box = col.box()
    box.label(text=SNIPPETS["setup"])
    col.operator("iab.copy_snippet", text="Copy command", icon='COPYDOWN').kind = "setup"
    col.menu("IAB_MT_setup_more", text="Other apps", icon='DOWNARROW_HLT')


class IAB_OT_open_setup_log(bpy.types.Operator):
    """Open the setup's output"""
    bl_idname = "iab.open_setup_log"
    bl_label = "Setup log"
    bl_options = {'INTERNAL'}

    def execute(self, context):
        from . import platform_util
        if _setup["log"] and os.path.exists(_setup["log"]):
            platform_util.open_path(_setup["log"])
        return {'FINISHED'}


class IAB_MT_setup_more(bpy.types.Menu):
    bl_idname = "IAB_MT_setup_more"
    bl_label = "Add it by hand"

    def draw(self, context):
        col = self.layout.column()
        col.operator("iab.copy_snippet", text="Claude Desktop / Cursor / Windsurf", icon='COPYDOWN').kind = "json"
        col.operator("iab.copy_snippet", text="Claude Code", icon='COPYDOWN').kind = "claude_code"
        col.operator("iab.copy_snippet", text="Codex", icon='COPYDOWN').kind = "codex"


class IAB_PT_setup_pop(bpy.types.Panel):
    """Connect Claude, Cursor, Codex and other AI apps (needs Node.js). ChatGPT and claude.ai on the web can't
    drive Blender; they can add https://mcp.imagine.art as a connector for generation."""
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'HEADER'
    bl_label = "Set up an AI app"
    bl_ui_units_x = 14

    def draw(self, context):
        col = self.layout.column()
        col.label(text="Set up an AI app")
        _draw_setup(col)


def _price_short(f):
    import re
    m = re.search(r"\$\d+(?:\.\d+)?", f.get("price") or "")
    return f"~{m.group(0)}" if m else ""


def _blocker(context, f):
    """The one reason Generate can't run now, or ''."""
    s = context.scene.iab
    inp = f.get("inputs", {})
    if f.get("provider") == "imagineart":
        if link.state["status"] != "connected":
            if link.install_info() is None:
                return "Set up the ImagineArt connection"
        if account.state["signed_in"] is False:
            return "Sign-in expired: Sign in again above" if account.state.get("expired") else "Sign in to generate"
        b = account.state["balance"] or {}
        if f.get("premium") and "free" in str(b.get("plan") or "").lower():
            return "Needs a paid ImagineArt plan"
    source = s.source if inp.get("image") or inp.get("images") else "none"
    if inp.get("prompt") and not inp.get("image_required") and not s.prompt.strip() and source == "none":
        return "Write a prompt"
    if inp.get("image_required") and s.source == "none":
        return "Needs an input image"
    meshes = [o for o in context.selected_objects if o.type == 'MESH']
    if (inp.get("mesh") or f.get("import") == "material") and not meshes:
        return "Select a mesh"
    if f.get("import") == "backdrop" and not context.scene.camera:
        return "Needs a scene camera"
    return ""


class IAB_PT_generate(_Base, bpy.types.Panel):
    bl_label = "Generate"
    bl_parent_id = "IAB_PT_main"

    def draw(self, context):
        s = context.scene.iab
        col = self.layout.column()
        grid = col.grid_flow(row_major=True, columns=2, even_columns=True, align=True)
        grid.prop(s, "group", expand=True)
        col.separator()
        col.prop(s, "feature", text="")
        f = _current_feature(s)
        if not f:
            return
        inp, knobs = f.get("inputs", {}), f.get("knobs", {})
        if f.get("model_kind") or f.get("models"):
            col.operator("iab.pick_model", text=f"Model: {_model_for(f, s.ia_model) or 'ImagineArt default'}", icon='SHADERFX')
        if inp.get("prompt"):
            col.label(text="Text" if f.get("prompt_field") == "text" else "Prompt")
            col.prop(s, "prompt", text="")
        if inp.get("image") or inp.get("images"):
            col.prop(s, "source")
            if s.source == "file":
                col.prop(s, "image_file", text="")
        mode = f.get("import")
        if inp.get("mesh"):
            col.label(text="Uses the selected mesh", icon='MESH_DATA')
        elif mode == "material":
            col.label(text="Applies to the selected meshes", icon='MATERIAL')
            col.prop(s, "tile_m")
        elif mode == "cutout":
            col.label(text="At the 3D cursor, facing camera", icon='IMAGE_RGB_ALPHA')
            col.prop(s, "height_m")
        elif mode == "backdrop":
            col.label(text="Fills the camera view", icon='OUTLINER_OB_CAMERA')
            col.prop(s, "distance_m")
        elif mode == "sound":
            col.label(text=f"Sequencer, frame {context.scene.frame_current}", icon='SOUND')
        elif mode == "hdri":
            col.label(text="Becomes the world", icon='WORLD')
        for k in ("aspect", "duration"):
            if k in knobs:
                col.prop(s, k + "_e" if f.get(k + "_values") else k)
        if f.get("presets"):
            _draw_m3d_preset(col, s, f)
        adv = [k for k in ("negative", "seed") if k in knobs]
        if hasattr(col, "panel"):
            head, body = col.panel("iab_advanced", default_closed=True)
            head.label(text="Advanced")
        else:
            body = col
        if body:
            if f.get("presets"):
                _draw_m3d_settings(body, s, f)
            for k in adv:
                body.prop(s, k)
            body.prop(s, "extra")
        why = _blocker(context, f)
        if why and why != "Write a prompt":  # an empty prompt only greys the button
            col.label(text=why, icon='ERROR')
        row = col.row()
        row.scale_y = 1.5
        row.enabled = not why
        if f.get("provider") == "imagineart":
            c = account.cost_of(f, _model_for(f, s.ia_model))
            price = (f"~{c:g} credits" if c else "") if c is not None else ""
        else:
            price = _price_short(f)
        row.operator("iab.generate", text="Generate" + (f" · {price}" if price else ""), icon='PLAY')
        if f.get("provider") == "imagineart" and account.state.get("signed_in"):
            c = account.cost_of(f, _model_for(f, s.ia_model))
            bt = account.balance_text().split(" · ")[0]
            hint = ("Cost: from its last run" if c else "Cost: shown after its first run")
            col.label(text=f"{hint} · {bt}" if bt else hint, icon='INFO')


class IAB_PT_safety(_Base, bpy.types.Panel):
    bl_label = "Permissions"
    bl_parent_id = "IAB_PT_main"

    def draw(self, context):
        p = link.prefs()
        col = self.layout.column()
        col.prop(p, "exec_policy")
        col.prop(p, "exec_mode")
        col.prop(p, "spend_policy")


class IAB_PT_settings(_Base, bpy.types.Panel):
    bl_label = "Settings"
    bl_parent_id = "IAB_PT_main"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        p = link.prefs()
        col = self.layout.column()
        if not isinstance(p, bpy.types.AddonPreferences):
            col.label(text="Install the extension to change settings")
            return
        col.prop(p, "auto_connect")
        col.prop(p, "show_gallery")
        col.operator("iab.open_prefs", text="All preferences", icon='PREFERENCES')


class IAB_PT_activity(_Base, bpy.types.Panel):
    bl_label = "Activity"
    bl_parent_id = "IAB_PT_main"
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        return bool(safety.activity)

    def draw(self, context):
        col = self.layout.column()
        for a in list(safety.activity)[-8:][::-1]:
            col.label(text=f"{a['t']}  {a['cmd']}  {a['note']}"[:40], icon='CHECKMARK' if a["ok"] else 'ERROR')


CLASSES = (IAB_OT_copy_snippet, IAB_Prefs, IAB_M3DSettings, IAB_State, IAB_OT_m3d_setting, IAB_OT_connect, IAB_OT_disconnect,
           IAB_OT_generate, IAB_OT_cancel_job, IAB_OT_dismiss_job, IAB_OT_open_prefs,
           IAB_OT_pick_model, IAB_OT_set_org, IAB_OT_sign_in, IAB_OT_account_refresh, IAB_MT_orgs, IAB_MT_setup_more, IAB_OT_run_setup, IAB_OT_open_setup_log,
           IAB_PT_setup_pop, IAB_PT_main, IAB_PT_account, IAB_PT_generate, IAB_PT_safety, IAB_PT_settings, IAB_PT_activity)


def _was_signed_in():
    return os.path.exists(os.path.join(link.state_dir(), "imagineart_auth.json"))


def _auto():
    try:
        p = link.prefs()
        if p.auto_connect and p.agent_enabled:
            connect()
        elif _was_signed_in() and link.install_info() and getattr(bpy.app, "online_access", True):
            link.connect(for_user=True)  # show the account and credits without an AI app
            _start_pump()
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
    studio.register()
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
    studio.unregister()
    gallery.unregister()
    del bpy.types.Scene.iab
    if _icons["coll"] is not None:
        bpy.utils.previews.remove(_icons["coll"])
        _icons["coll"] = None
    for c in reversed(CLASSES):
        bpy.utils.unregister_class(c)
