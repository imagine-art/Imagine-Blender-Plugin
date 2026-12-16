# SPDX-License-Identifier: GPL-3.0-or-later
"""ImagineArt Studio: a live viewer that works next to the user, like a real-time renderer's viewer.

The stage follows the scene camera live (a free viewport capture, refreshed whenever the scene changes). Nothing
is generated on its own: the user writes a prompt and presses Render frame (an image from this camera) or Render
shot (the scene's animation as a playblast, sent as the motion reference to a video model that takes one). Results
go to the filmstrip; a shown result can be compared with the live camera by dragging across it, and carried on:
more like this, animate, use in the scene.

It opens as an Image Editor area split off the 3D view (toggle, like a render preview). The area draws the live camera
or a render; the controls are native panels in its sidebar (tab "ImagineArt"); a modal operator handles the drag.
"""
import glob
import os
import time

import bpy
import bpy.utils.previews  # module level: a function-local import breaks unregister (B-31)
import gpu

from . import account, catalog, commands, gallery, jobs, link
from .gallery import C_DIM, C_TEXT, _draw_image, _inside, _line, _rrect, _spinner, _text, _tw

C_BG = (0.11, 0.11, 0.115, 1.0)
C_RED = (0.85, 0.28, 0.28, 1.0)
C_LIVE = (0.35, 0.85, 0.45, 1.0)
C_BUSY = (1.0, 0.72, 0.25, 1.0)

S = {"area": None, "renders": [], "shown": None, "split": 0.0, "hover": None, "rects": {}, "flash": ("", 0.0),
     "drag": False, "moved": False, "menu": False, "dg": 0, "dg_at": 0.0, "live_dg": -1, "live_file": None,
     "live_at": 0.0, "auto_show": None, "stage": None}
_tex = {}  # path -> (mtime, GPUTexture)


# ---------------- state ----------------
def _flash(msg):
    S["flash"] = (msg, time.time())
    redraw()


def find_area():
    wm = bpy.context.window_manager
    for w in (wm.windows if wm else []):
        for a in w.screen.areas:
            if a.as_pointer() == S["area"]:
                return w, a
    return None, None


def redraw():
    w, a = find_area()
    if a is not None:
        a.tag_redraw()


def _camera_aspect():
    r = bpy.context.scene.render
    return (r.resolution_x * r.pixel_aspect_x) / max(1, r.resolution_y * r.pixel_aspect_y)


def _aspect_value(feature):
    a, best = _camera_aspect(), None
    for v in feature.get("aspect_values") or []:
        x, y = (float(t) for t in v.split(":"))
        if best is None or abs(x / y - a) < abs(best[0] - a):
            best = (x / y, v)
    return best[1] if best else None


def _state(jid):
    j = jobs.jobs.get(jid) or {}
    st = j.get("status", "")
    if st == "done":
        return "done", j
    if st in ("failed", "import failed"):
        return "failed", j
    if st == "cancelled":
        return "cancelled", j
    return "running", j


def shown_job():
    j = jobs.jobs.get(S["shown"] or "")
    return j if j and j.get("status") == "done" and j.get("files") else None


def _is_video(f):
    return f.lower().endswith((".mp4", ".mov", ".webm"))


def _shot_seconds():
    sc = bpy.context.scene
    fps = sc.render.fps / max(sc.render.fps_base, 1e-6)
    return (sc.frame_end - sc.frame_start + 1) / fps


def cost_text(feature_id, n=1, model=""):
    c = account.cost_of(catalog.get(feature_id), model)
    return f"~{c * n:g} cr" if c else ""


# ---------------- textures (loaded straight from the file: fast, no preview worker) ----------------
def _texture_of(path):
    try:
        mt = os.path.getmtime(path)
    except OSError:
        return None
    hit = _tex.get(path)
    if hit and hit[0] == mt:
        return hit[1]
    try:
        img = bpy.data.images.load(path, check_existing=True)
        if hit:
            img.reload()
        tex = gpu.texture.from_image(img)
    except Exception:
        return None
    _tex[path] = (mt, tex)
    return tex


def _draw_file(path, r, radius, s, cover=True):
    tex = _texture_of(path) if path else None
    if tex is None:
        _spinner(r[0] + r[2] / 2, r[1] + r[3] / 2, 9 * s, s)
        return False
    _draw_image(tex, r, radius, 1.0, cover=cover)
    return True


# ---------------- live camera ----------------
def _dg_update(scene, depsgraph):
    kinds = (bpy.types.Object, bpy.types.Mesh, bpy.types.Material, bpy.types.Camera, bpy.types.Light,
             bpy.types.World, bpy.types.Curve, bpy.types.NodeTree)
    if any(isinstance(u.id, kinds) for u in depsgraph.updates):
        S["dg"] += 1
        S["dg_at"] = time.time()


def _frame_change(scene, *a):
    S["dg"] += 1
    S["dg_at"] = time.time()


def capture_live():
    """The scene camera to <state>/studio/live.png (an OpenGL render through the camera: free and quick)."""
    sc = bpy.context.scene
    if not sc.camera or not commands._view3d():
        return False
    d = os.path.join(link.state_dir(), "studio")
    os.makedirs(d, exist_ok=True)
    tmp = os.path.join(d, f"live_{time.time_ns()}.png")
    commands.screenshot({"file": tmp, "view": "camera", "percentage": 50})
    live = os.path.join(d, "live.png")
    os.replace(tmp, live)
    S["live_file"], S["live_at"] = live, time.time()
    return True


def _tick():
    w, a = find_area()
    if a is None:
        return None
    sp = a.spaces[0]
    if not S.get("tab_set"):  # open the sidebar on our tab (only works once the sidebar has been drawn)
        ui = next((r for r in a.regions if r.type == 'UI'), None)
        if ui is not None and ui.width > 1 and hasattr(ui, "active_panel_category"):
            try:
                ui.active_panel_category = "ImagineArt"
                S["tab_set"] = ui.active_panel_category == "ImagineArt"
            except Exception:
                S["tab_set"] = True
    for flag in ("show_region_tool_header", "show_region_header"):  # Blender can bring these back after opening
        if getattr(sp, flag, False):
            setattr(sp, flag, False)
    if S["live_dg"] != S["dg"] and time.time() - S["dg_at"] > 0.3:
        try:
            capture_live()
        except Exception:
            pass
        S["live_dg"] = S["dg"]  # what the capture itself changed doesn't count
    aj = S.get("auto_show")  # a finished render shows itself while the user is on the live view
    if aj and S["shown"] is None and _state(aj)[0] == "done":
        S["shown"], S["auto_show"], S["split"] = aj, None, 0.0
    _sync_shown()
    a.tag_redraw()
    return 0.25


# ---------------- actions ----------------
def _launch(fn):
    if link.state["status"] != "connected":
        link.connect_then(lambda err=None: _flash(f"ImagineArt: {err}"[:90]) if err else fn())
    else:
        fn()


def _start(feature_id, prompt, inputs, params, n=1):
    def go():
        try:
            for _ in range(n):
                jid = jobs.start(feature_id, prompt, inputs, None, dict(params), origin="user",
                                 extra={"no_import": True, "studio": True})
                S["renders"].append(jid)
                S["auto_show"] = jid
        except Exception as e:
            _flash(f"{e}"[:90])
        redraw()
    _launch(go)


def render_frame():
    sc = bpy.context.scene
    prompt = sc.iab.studio_prompt.strip()
    if not prompt:
        raise ValueError("write a prompt first")
    f = catalog.get("ia.image")
    params = {"model": sc.iab.studio_model} if sc.iab.studio_model else {}
    av = _aspect_value(f)
    if av:
        params[f["knobs"]["aspect"]] = av
    S["shown"] = None
    _start("ia.image", prompt, [jobs.capture("camera")], params, sc.iab.studio_count)


def playblast():
    """The scene's frame range through the camera as a small MP4 (OpenGL, half size)."""
    sc = bpy.context.scene
    v = commands._view3d()
    if not sc.camera or not v:
        raise RuntimeError("needs a scene camera and a 3D view")
    d = os.path.join(link.state_dir(), "captures")
    os.makedirs(d, exist_ok=True)
    stem = os.path.join(d, f"shot_{time.strftime('%Y%m%d_%H%M%S')}_")
    r = sc.render
    im = r.image_settings
    media = getattr(im, "media_type", None)  # Blender 5: pick VIDEO before FFMPEG is offered
    keep = (r.filepath, im.file_format, r.resolution_percentage, r.use_file_extension)
    frame = sc.frame_current
    ff = r.ffmpeg
    keep_ff = (ff.format, ff.codec, ff.constant_rate_factor, ff.audio_codec)
    try:
        r.filepath, r.resolution_percentage, r.use_file_extension = stem, 50, True
        if media is not None:
            im.media_type = 'VIDEO'
        im.file_format = 'FFMPEG'
        ff.format, ff.codec, ff.constant_rate_factor, ff.audio_codec = 'MPEG4', 'H264', 'MEDIUM', 'NONE'
        win, area, region = v
        with bpy.context.temp_override(window=win, area=area, region=region):
            bpy.ops.render.opengl(animation=True, view_context=False)
    finally:
        if media is not None:
            im.media_type = media
        r.filepath, im.file_format, r.resolution_percentage, r.use_file_extension = keep
        sc.frame_set(frame)
        ff.format, ff.codec, ff.constant_rate_factor, ff.audio_codec = keep_ff
    got = sorted(glob.glob(stem + "*.mp4"), key=os.path.getmtime)
    if not got:
        raise RuntimeError("the playblast wrote no video")
    return got[-1]


def render_shot():
    sc = bpy.context.scene
    prompt = sc.iab.studio_prompt.strip()
    if not prompt:
        raise ValueError("write a prompt first")
    f = catalog.get("ia.shot")
    params = {"model": sc.iab.studio_shot_model or f["defaults"]["model"],
              "duration": str(max(4, min(12, round(_shot_seconds())))), "_video_files": [playblast()]}
    av = _aspect_value(f)
    if av:
        params["aspect_ratio"] = av
    j = shown_job()
    looks = [j["files"][0]] if j and not _is_video(j["files"][0]) else []  # the shown frame sets the look
    S["shown"] = None
    _start("ia.shot", prompt, looks, params)


def more_like_this():
    j = shown_job()
    sc = bpy.context.scene
    params = {"model": sc.iab.studio_model} if sc.iab.studio_model else {}
    _start("ia.image", sc.iab.studio_prompt.strip() or j.get("prompt", ""), [j["files"][0]], params,
           max(2, sc.iab.studio_count))


def animate():
    j = shown_job()
    prompt = bpy.context.scene.iab.studio_motion.strip() or "slow cinematic push-in, natural motion"
    _start("ia.video", prompt, [j["files"][0]], {})


def use_shown(how):
    j = shown_job()
    if j is None:
        raise ValueError("show a render first")
    f = j["files"][0]
    mode = {"texture": "material", "backdrop": "backdrop", "add": "video_plane" if _is_video(f) else "image_plane"}[how]
    item = {"id": j["id"], "kind": "video" if _is_video(f) else "image", "mode": mode, "file": f,
            "label": j.get("label", "Studio")}
    ob = bpy.context.view_layer.objects.active if how == "texture" else None
    return gallery.place(item, ob.name if ob is not None and ob.type == 'MESH' else None)


# ---------------- the view (an Image Editor area beside the 3D view) ----------------
def _fit_rect(r, aspect):
    x, y, w, h = r
    if w / max(h, 1) > aspect:
        nw = h * aspect
        return (x + (w - nw) / 2, y, nw, h)
    nh = w / aspect
    return (x, y + (h - nh) / 2, w, nh)


def _chip(x, y, label, dot, s):
    w = _tw(label, 11 * s) + (30 if dot else 18) * s
    _rrect((x, y, w, 22 * s), 11 * s, (0, 0, 0, 0.6))
    tx = x + 9 * s
    if dot:
        _rrect((tx, y + 7 * s, 8 * s, 8 * s), 4 * s, dot)
        tx += 13 * s
    _text(tx, y + 7 * s, label, 11 * s, C_TEXT)


def draw():
    area = bpy.context.area
    if area is None or area.as_pointer() != S["area"]:
        return
    region = bpy.context.region
    s = bpy.context.preferences.system.ui_scale
    W, H = region.width, region.height
    _rrect((0, 0, W, H), 0, C_BG)
    pad = 12 * s
    ui = next((x for x in area.regions if x.type == 'UI'), None)
    side = ui.width if ui is not None and ui.width > 1 and bpy.context.preferences.system.use_region_overlap else 0
    r = _fit_rect((pad, pad, W - side - 2 * pad, H - 2 * pad), _camera_aspect())  # clear of the sidebar
    S["stage"] = r
    live, busy = S["live_file"], S["live_dg"] != S["dg"]
    j = shown_job()
    if j is None:
        if live:
            _draw_file(live, r, 6 * s, s)
        else:
            t = "Add a camera to the scene" if not bpy.context.scene.camera else "Starting the live view..."
            _text(r[0] + (r[2] - _tw(t, 12 * s)) / 2, r[1] + r[3] / 2, t, 12 * s, C_DIM)
        _chip(r[0] + 10 * s, r[1] + r[3] - 32 * s, "Live", C_BUSY if busy else C_LIVE, s)
    else:
        f = j["files"][0]
        _draw_file(f, r, 6 * s, s)
        if not _is_video(f) and live and S["split"] > 0.001:  # the live camera, revealed by dragging
            cut = r[0] + r[2] * S["split"]
            vx, vy = gpu.state.viewport_get()[:2]
            gpu.state.scissor_test_set(True)
            gpu.state.scissor_set(int(vx + r[0]), int(vy + r[1]), max(1, int(cut - r[0])), int(r[3]))
            _draw_file(live, r, 6 * s, s)
            gpu.state.scissor_test_set(False)
            _line([(cut, r[1]), (cut, r[1] + r[3])], C_TEXT, 1.5)
        k = S["renders"].index(j["id"]) + 1 if j["id"] in S["renders"] else 0
        _chip(r[0] + 10 * s, r[1] + r[3] - 32 * s, ("Shot " if _is_video(f) else "Render ") + str(k), None, s)
    msg, t = S["flash"]
    if msg and time.time() - t < 3:
        mw = _tw(msg, 12 * s) + 24 * s
        _rrect(((W - mw) / 2, pad + 10 * s, mw, 26 * s), 13 * s, (0.05, 0.05, 0.06, 0.92))
        _text((W - mw) / 2 + 12 * s, pad + 19 * s, msg, 12 * s, C_TEXT)


class IAB_OT_studio_input(bpy.types.Operator):
    """Drag across a render in the Studio view to compare it with the live camera"""
    bl_idname = "iab.studio_input"
    bl_label = "Studio input"
    bl_options = {'INTERNAL'}

    def invoke(self, context, event):
        context.window_manager.modal_handler_add(self)
        return {'RUNNING_MODAL'}

    def modal(self, context, event):
        win, area = find_area()
        if area is None:
            return {'FINISHED'}
        if context.window != win:
            return {'PASS_THROUGH'}
        region = next(r for r in area.regions if r.type == 'WINDOW')
        px, py = event.mouse_x - region.x, event.mouse_y - region.y
        r = S.get("stage")
        on_stage = r is not None and shown_job() is not None and _inside(r, px, py) and \
            0 <= px <= region.width and 0 <= py <= region.height
        if event.type == 'LEFTMOUSE' and event.value == 'PRESS' and on_stage:
            S["drag"] = True
            S["split"] = min(1.0, max(0.0, (px - r[0]) / r[2]))
            redraw()
            return {'RUNNING_MODAL'}
        if event.type == 'MOUSEMOVE' and S["drag"]:
            S["split"] = min(1.0, max(0.0, (px - r[0]) / r[2]))
            redraw()
            return {'RUNNING_MODAL'}
        if event.type == 'LEFTMOUSE' and event.value == 'RELEASE' and S["drag"]:
            S["drag"] = False
            return {'RUNNING_MODAL'}
        return {'PASS_THROUGH'}


# ---------------- the results list (native thumbnails) ----------------
_pcoll = [None]
_LIVE_ICON = [0]


def _previews():
    if _pcoll[0] is None:
        _pcoll[0] = bpy.utils.previews.new()
    return _pcoll[0]


def _shown_items(self, context):
    pc = _previews()
    items = [("live", "Live camera", "The scene camera, live", 'OUTLINER_OB_CAMERA', 0)]
    k = 1
    for jid in S["renders"]:
        st, j = _state(jid)
        if st != "done":
            continue
        f = j["files"][0]
        if jid not in pc:
            try:
                pc.load(jid, f, 'MOVIE' if _is_video(f) else 'IMAGE')
            except Exception:
                continue
        label = ("Shot " if _is_video(f) else "Render ") + str(S["renders"].index(jid) + 1)
        items.append((jid, label, j.get("prompt", "")[:120], pc[jid].icon_id, k))
        k += 1
    _shown_items.keep = items
    return items


def _shown_changed(self, context):
    v = context.window_manager.iab_studio_shown
    S["shown"] = None if v in ("live", "") else v
    S["split"] = 0.0
    redraw()


def _sync_shown():
    """Keep the thumbnail picker on what the view shows (after auto-show or Back to live)."""
    wm = bpy.context.window_manager
    want = S["shown"] or "live"
    try:
        if wm.iab_studio_shown != want:
            wm.iab_studio_shown = want
    except Exception:
        pass


# ---------------- operators ----------------
class IAB_OT_studio(bpy.types.Operator):
    """ImagineArt Studio"""
    bl_idname = "iab.studio"
    bl_label = "Studio"
    bl_options = {'INTERNAL'}
    do: bpy.props.StringProperty()

    @classmethod
    def description(cls, context, props):
        return {"render": "Render this camera view with the prompt (uses credits)",
                "shot": "Send the scene's animation (frame range, as a playblast) with the prompt to a video model "
                        "that takes a reference video (uses credits)",
                "more": "More images like the shown one (uses credits)",
                "animate": "Animate the shown image (uses credits)",
                "live": "Back to the live camera",
                "texture": "Use the shown render as the selected object's texture",
                "backdrop": "Use the shown render as the camera's backdrop",
                "add": "Add the shown render to the scene as a plane"}.get(props.do.split(":")[0], "ImagineArt Studio")

    def execute(self, context):
        d = self.do
        try:
            if d == "render":
                render_frame()
            elif d == "shot":
                _flash("Recording the shot...")

                def go():
                    try:
                        render_shot()
                    except Exception as e:
                        _flash(f"{e}"[:90])
                bpy.app.timers.register(go, first_interval=0.15)
            elif d == "more":
                more_like_this()
            elif d == "animate":
                animate()
            elif d == "live":
                S["shown"] = None
            elif d in ("texture", "backdrop", "add"):
                r = use_shown(d)
                self.report({'INFO'}, {"material": "Applied as a texture",
                                       "backdrop": "Set as the camera backdrop"}.get(r.get("did"), "Added to the scene"))
            elif d.startswith("retry:"):
                jid = d[6:]
                new = jobs.retry(jid)
                S["renders"][S["renders"].index(jid)] = new
                jobs.jobs[new]["no_import"] = True
            elif d.startswith("cancel:"):
                jobs.cancel(d[7:])
            elif d.startswith("dismiss:"):
                S["renders"].remove(d[8:])
        except Exception as e:
            self.report({'WARNING'}, f"ImagineArt: {e}")
            return {'CANCELLED'}
        _sync_shown()
        redraw()
        return {'FINISHED'}


class IAB_MT_studio_use(bpy.types.Menu):
    bl_label = "Use in Scene"

    def draw(self, context):
        f = (shown_job() or {"files": [""]})["files"][0]
        lay = self.layout
        if not _is_video(f):
            lay.operator("iab.studio", text="As Texture on Selected Object", icon='MATERIAL').do = "texture"
            lay.operator("iab.studio", text="As Camera Backdrop", icon='IMAGE_BACKGROUND').do = "backdrop"
        lay.operator("iab.studio", text="As Plane", icon='MESH_PLANE').do = "add"


class IAB_OT_studio_pick_model(bpy.types.Operator):
    """Pick an ImagineArt model (type to search)"""
    bl_idname = "iab.studio_pick_model"
    bl_label = "Model"
    bl_options = {'INTERNAL'}
    bl_property = "model"
    kind: bpy.props.StringProperty(default="image")

    def _items(self, context):
        IAB_OT_studio_pick_model._keep = [("_", "ImagineArt default", "")] + [
            (m["id"], m["id"] + ("  (default)" if m.get("default") else ""), "") for m in account.models(self.kind)]
        return IAB_OT_studio_pick_model._keep

    model: bpy.props.EnumProperty(items=_items)

    def invoke(self, context, event):
        context.window_manager.invoke_search_popup(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        v = "" if self.model == "_" else self.model
        if self.kind == "video_ref":
            context.scene.iab.studio_shot_model = v
        else:
            context.scene.iab.studio_model = v
        return {'FINISHED'}


# ---------------- sidebar panels (tab "ImagineArt" in the Studio view) ----------------
class _Panel:
    bl_space_type = 'IMAGE_EDITOR'
    bl_region_type = 'UI'
    bl_category = "ImagineArt"

    @classmethod
    def poll(cls, context):
        return context.area is not None and context.area.as_pointer() == S["area"]


class IAB_PT_studio(_Panel, bpy.types.Panel):
    bl_label = "Studio"

    def draw(self, context):
        sc = context.scene
        s = sc.iab
        col = self.layout.column()
        if shown_job():
            col.operator("iab.studio", text="Back to Live", icon='OUTLINER_OB_CAMERA').do = "live"
        else:
            busy = S["live_dg"] != S["dg"]
            col.label(text=f"Live: {sc.camera.name}" if sc.camera else "No scene camera",
                      icon='REC' if sc.camera and not busy else 'TIME' if sc.camera else 'ERROR')
        col.separator()
        col.label(text="Prompt")
        col.prop(s, "studio_prompt", text="")
        ok = bool(s.studio_prompt.strip()) and sc.camera is not None
        col.separator()
        row = col.row()
        row.scale_y = 1.5
        row.enabled = ok
        n = s.studio_count
        c = cost_text("ia.image", n, s.studio_model)
        row.operator("iab.studio", text="Render Frame" + (f" ×{n}" if n > 1 else "") + (f"  ({c})" if c else ""),
                     icon='RENDER_STILL').do = "render"
        row = col.row()
        row.enabled = ok
        c = cost_text("ia.shot", 1, s.studio_shot_model or catalog.get("ia.shot")["defaults"]["model"])
        row.operator("iab.studio", text=f"Render Shot  {_shot_seconds():.1f} s" + (f"  ({c})" if c else ""),
                     icon='RENDER_ANIMATION').do = "shot"
        bt = account.balance_text().split(" · ")[0]
        if bt:
            col.label(text=bt)


class IAB_PT_studio_settings(_Panel, bpy.types.Panel):
    bl_label = "Settings"
    bl_parent_id = "IAB_PT_studio"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        s = context.scene.iab
        col = self.layout.column()
        col.use_property_split = True
        col.use_property_decorate = False
        row = col.row(align=True)
        row.label(text="Frame Model")
        row.operator("iab.studio_pick_model", text=s.studio_model or "Default", icon='IMAGE_DATA').kind = "image"
        row = col.row(align=True)
        row.label(text="Shot Model")
        row.operator("iab.studio_pick_model", text=s.studio_shot_model or catalog.get("ia.shot")["defaults"]["model"],
                     icon='FILE_MOVIE').kind = "video_ref"
        col.prop(s, "studio_count", text="Images")
        col.prop(s, "studio_motion", text="Animate")


class IAB_PT_studio_renders(_Panel, bpy.types.Panel):
    bl_label = "Renders"

    def draw(self, context):
        lay = self.layout
        lay.template_icon_view(context.window_manager, "iab_studio_shown", show_labels=True, scale=7.0, scale_popup=6.0)
        for jid in reversed(S["renders"]):
            st, j = _state(jid)
            if st == "done":
                continue
            row = lay.row(align=True)
            k = S["renders"].index(jid) + 1
            kind = "Shot" if j.get("feature") == "ia.shot" else "Render"
            if st == "running":
                row.label(text=f"{kind} {k}: {jobs.status_text(j.get('status'))}", icon='SORTTIME')
                row.operator("iab.studio", text="", icon='X').do = "cancel:" + jid
            else:
                row.alert = st == "failed"
                row.label(text=f"{kind} {k}: {'failed' if st == 'failed' else 'cancelled'}", icon='ERROR')
                if st == "failed":
                    row.operator("iab.studio", text="", icon='FILE_REFRESH').do = "retry:" + jid
                row.operator("iab.studio", text="", icon='X').do = "dismiss:" + jid
        j = shown_job()
        if j:
            col = lay.column(align=True)
            if not _is_video(j["files"][0]):
                row = col.row(align=True)
                row.operator("iab.studio", text="More Like This", icon='DUPLICATE').do = "more"
                row.operator("iab.studio", text="Animate", icon='PLAY').do = "animate"
            col.menu("IAB_MT_studio_use", icon='EXPORT')
            if not _is_video(j["files"][0]):
                lay.label(text="Drag across the view to compare", icon='INFO')


# ---------------- open / close ----------------
class IAB_OT_studio_open(bpy.types.Operator):
    """ImagineArt Studio: a live view of the scene camera beside the 3D view; render a frame or the whole shot with a prompt"""
    bl_idname = "iab.studio_open"
    bl_label = "ImagineArt Studio"

    def execute(self, context):
        w0, a0 = find_area()
        if a0 is not None:  # open: close it (a toggle, like a render preview)
            with context.temp_override(window=w0, area=a0):
                bpy.ops.screen.area_close()
            S["area"] = None
            return {'FINISHED'}
        win = context.window
        views = [a for a in win.screen.areas if a.type == 'VIEW_3D']
        if not views:
            self.report({'WARNING'}, "Open a 3D view first")
            return {'CANCELLED'}
        v = max(views, key=lambda a: a.width * a.height)
        before = set(a.as_pointer() for a in win.screen.areas)
        with context.temp_override(window=win, area=v, region=next(r for r in v.regions if r.type == 'WINDOW')):
            bpy.ops.screen.area_split(direction='VERTICAL', factor=0.5)
        new = [a for a in win.screen.areas if a.as_pointer() not in before]
        area = new[0] if new else v
        if area.x < v.x:  # keep Studio on the right
            area = v
        area.type = 'IMAGE_EDITOR'
        sp = area.spaces[0]
        sp.image = None
        if hasattr(sp, "ui_mode"):
            sp.ui_mode = 'VIEW'
        for flag, on in (("show_region_header", False), ("show_region_toolbar", False),
                         ("show_region_tool_header", False), ("show_region_ui", True)):
            if hasattr(sp, flag):
                setattr(sp, flag, on)
        S["area"], S["tab_set"] = area.as_pointer(), False
        ui = next((r for r in area.regions if r.type == 'UI'), None)
        if ui is not None and hasattr(ui, "active_panel_category"):
            try:
                ui.active_panel_category = "ImagineArt"
            except Exception:
                pass
        region = next(r for r in area.regions if r.type == 'WINDOW')
        with context.temp_override(window=win, area=area, region=region):
            bpy.ops.iab.studio_input('INVOKE_DEFAULT')
        S["dg"] += 1  # first live frame
        if link.state["status"] != "connected" and link.install_info():
            link.connect(for_user=True)
        if not bpy.app.timers.is_registered(_tick):
            bpy.app.timers.register(_tick, first_interval=0.2)
        return {'FINISHED'}


CLASSES = (IAB_OT_studio_input, IAB_OT_studio, IAB_MT_studio_use, IAB_OT_studio_pick_model, IAB_PT_studio,
           IAB_PT_studio_settings, IAB_PT_studio_renders, IAB_OT_studio_open)
_handle = []


def register():
    for c in CLASSES:
        bpy.utils.register_class(c)
    bpy.types.WindowManager.iab_studio_shown = bpy.props.EnumProperty(
        name="Show", description="What the Studio view shows: the live camera or a render", items=_shown_items,
        update=_shown_changed)
    _handle.append(bpy.types.SpaceImageEditor.draw_handler_add(draw, (), 'WINDOW', 'POST_PIXEL'))
    bpy.app.handlers.depsgraph_update_post.append(_dg_update)
    bpy.app.handlers.frame_change_post.append(_frame_change)


def unregister():
    for hl, fn in ((bpy.app.handlers.depsgraph_update_post, _dg_update), (bpy.app.handlers.frame_change_post, _frame_change)):
        if fn in hl:
            hl.remove(fn)
    if bpy.app.timers.is_registered(_tick):
        bpy.app.timers.unregister(_tick)
    while _handle:
        bpy.types.SpaceImageEditor.draw_handler_remove(_handle.pop(), 'WINDOW')
    del bpy.types.WindowManager.iab_studio_shown
    for c in reversed(CLASSES):
        bpy.utils.unregister_class(c)
    if _pcoll[0] is not None:
        bpy.utils.previews.remove(_pcoll[0])
        _pcoll[0] = None
    _tex.clear()
