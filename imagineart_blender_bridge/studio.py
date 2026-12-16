# SPDX-License-Identifier: GPL-3.0-or-later
"""ImagineArt Studio: a live viewer that works next to the user, like a real-time renderer's viewer.

The stage follows the scene camera live (a free viewport capture, refreshed whenever the scene changes). Nothing
is generated on its own: the user writes a prompt and presses Render frame (an image from this camera) or Render
shot (the scene's animation as a playblast, sent as the motion reference to a video model that takes one). Results
go to the filmstrip; a shown result can be compared with the live camera by dragging across it, and carried on:
more like this, animate, use in the scene.

It opens as an Image Editor area split off the 3D view (toggle, like a render preview). Its header is the Studio's:
a prompt box, a settings popover and the Render buttons; the area shows the live camera or a render, with a strip of
renders at the bottom; a modal operator handles clicks and the compare drag.
"""
import glob
import os
import time

import bpy
import gpu

from . import account, catalog, commands, gallery, jobs, link
from .gallery import C_DIM, C_TEXT, C_TILE, _draw_image, _inside, _line, _rrect, _spinner, _text, _tw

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
    for flag in ("show_region_tool_header", "show_region_ui", "show_region_toolbar"):  # only the view and our header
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
    for r in a.regions:
        r.tag_redraw()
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


# ---------------- the view: the live camera or a render, and a strip of renders at the bottom ----------------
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


def _label(jid):
    j = jobs.jobs.get(jid) or {}
    return ("Shot " if j.get("feature") == "ia.shot" else "Render ") + str(S["renders"].index(jid) + 1)


def draw():
    area = bpy.context.area
    if area is None or area.as_pointer() != S["area"]:
        return
    region = bpy.context.region
    s = bpy.context.preferences.system.ui_scale
    W, H = region.width, region.height
    _rrect((0, 0, W, H), 0, C_BG)
    pad = 12 * s
    strip_h = 76 * s if S["renders"] else 0
    r = _fit_rect((pad, pad + strip_h, W - 2 * pad, H - 2 * pad - strip_h), _camera_aspect())
    S["stage"], S["hits"] = r, {}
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
        hint = "" if _is_video(f) else "  ·  drag to compare"
        _chip(r[0] + 10 * s, r[1] + r[3] - 32 * s, _label(j["id"]) + hint, None, s)
    if strip_h:
        _draw_strip((pad, pad, W - 2 * pad, strip_h - 10 * s), s)
    msg, t = S["flash"]
    if msg and time.time() - t < 3:
        mw = _tw(msg, 12 * s) + 24 * s
        _rrect(((W - mw) / 2, H - 46 * s, mw, 26 * s), 13 * s, (0.05, 0.05, 0.06, 0.92))
        _text((W - mw) / 2 + 12 * s, H - 37 * s, msg, 12 * s, C_TEXT)


def _draw_strip(box, s):
    x, y, w, h = box
    th, tw = h, h * _camera_aspect()
    cx = x
    items = [("live", None)] + [(jid, jid) for jid in S["renders"]]
    for key, jid in items:
        t = (cx, y, tw, th)
        if cx + tw > x + w:
            break
        on = (S["shown"] or "live") == key
        if jid is None:
            if S["live_file"]:
                _draw_file(S["live_file"], t, 5 * s, s)
            _chip(cx + 5 * s, y + 5 * s, "Live", C_LIVE, s)
        else:
            st, j = _state(jid)
            _rrect(t, 5 * s, C_TILE)
            if st == "done":
                _draw_file(j["files"][0], t, 5 * s, s)
                if _is_video(j["files"][0]):
                    _chip(cx + 5 * s, y + 5 * s, "Shot", None, s)
            elif st == "failed":
                _rrect(t, 5 * s, (0.85, 0.25, 0.25, 0.25), C_RED)
                _text(cx + 8 * s, y + th / 2 - 4 * s, "Failed: click", 11 * s, C_TEXT)
            elif st == "cancelled":
                _text(cx + 8 * s, y + th / 2 - 4 * s, "Cancelled", 11 * s, C_DIM)
            else:
                _spinner(cx + tw / 2, y + th / 2 + 6 * s, 8 * s, s)
                word = jobs.status_text(j.get("status"))
                _text(cx + (tw - _tw(word, 10 * s)) / 2, y + 6 * s, word, 10 * s, C_DIM)
        if on:
            _rrect(t, 5 * s, None, C_LIVE if key == "live" else C_TEXT, 2.0)
        S["hits"][key] = t
        cx += tw + 6 * s


def strip_click(key):
    if key == "live":
        S["shown"] = None
        return
    st, j = _state(key)
    if st == "done":
        S["shown"], S["split"] = key, 0.0
    elif st == "failed":
        new = jobs.retry(key)
        S["renders"][S["renders"].index(key)] = new
        jobs.jobs[new]["no_import"] = True
        _flash("Trying again")


class IAB_OT_studio_input(bpy.types.Operator):
    """Clicks in the Studio view: the strip picks what to show; drag across a render to compare with live"""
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
        inside = 0 <= px <= region.width and 0 <= py <= region.height
        if event.type == 'MOUSEMOVE' and S["drag"]:
            r = S["stage"]
            S["split"] = min(1.0, max(0.0, (px - r[0]) / r[2]))
            redraw()
            return {'RUNNING_MODAL'}
        if event.type == 'LEFTMOUSE' and event.value == 'RELEASE' and S["drag"]:
            S["drag"] = False
            return {'RUNNING_MODAL'}
        if event.type == 'LEFTMOUSE' and event.value == 'PRESS' and inside:
            for key, t in S.get("hits", {}).items():
                if _inside(t, px, py):
                    try:
                        strip_click(key)
                    except Exception as e:
                        _flash(f"{e}"[:90])
                    _redraw_header()
                    redraw()
                    return {'RUNNING_MODAL'}
            r = S["stage"]
            if r and shown_job() and _inside(r, px, py):
                S["drag"] = True
                S["split"] = min(1.0, max(0.0, (px - r[0]) / r[2]))
                redraw()
                return {'RUNNING_MODAL'}
        return {'PASS_THROUGH'}


def _redraw_header():
    w, a = find_area()
    if a is not None:
        for r in a.regions:
            r.tag_redraw()


# ---------------- operators ----------------
class IAB_OT_studio(bpy.types.Operator):
    """ImagineArt Studio"""
    bl_idname = "iab.studio"
    bl_label = "Studio"
    bl_options = {'INTERNAL'}
    do: bpy.props.StringProperty()

    @classmethod
    def description(cls, context, props):
        return {"render": "Render what the camera sees, with the prompt (uses credits)",
                "shot": "Send the scene's animation (the frame range, as a playblast) with the prompt to a video "
                        "model that takes a reference video (uses credits)",
                "more": "More images like this one (uses credits)",
                "animate": "Animate this image (uses credits)",
                "live": "Back to the live camera",
                "texture": "Use it as the selected object's texture",
                "backdrop": "Use it as the camera's backdrop",
                "add": "Add it to the scene as a plane"}.get(props.do, "ImagineArt Studio")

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
                _flash({"material": "Applied as a texture",
                        "backdrop": "Set as the camera backdrop"}.get(r.get("did"), "Added to the scene"))
        except Exception as e:
            self.report({'WARNING'}, f"ImagineArt: {e}")
            return {'CANCELLED'}
        _redraw_header()
        return {'FINISHED'}


class IAB_MT_studio_use(bpy.types.Menu):
    bl_label = "Next"

    def draw(self, context):
        f = (shown_job() or {"files": [""]})["files"][0]
        lay = self.layout
        if not _is_video(f):
            lay.operator("iab.studio", text="More Like This", icon='DUPLICATE').do = "more"
            lay.operator("iab.studio", text="Animate", icon='PLAY').do = "animate"
            lay.separator()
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
        _redraw_header()
        return {'FINISHED'}


class IAB_PT_studio_settings(bpy.types.Panel):
    """Studio settings (the gear in the Studio header)"""
    bl_space_type = 'IMAGE_EDITOR'
    bl_region_type = 'HEADER'
    bl_label = "Studio Settings"
    bl_ui_units_x = 14

    def draw(self, context):
        s = context.scene.iab
        col = self.layout.column()
        col.label(text="Render Frame")
        col.operator("iab.studio_pick_model", text=s.studio_model or "ImagineArt default", icon='IMAGE_DATA').kind = "image"
        col.prop(s, "studio_count", text="Images")
        col.separator()
        col.label(text="Render Shot")
        col.operator("iab.studio_pick_model", text=s.studio_shot_model or catalog.get("ia.shot")["defaults"]["model"],
                     icon='FILE_MOVIE').kind = "video_ref"
        sc = context.scene
        col.label(text=f"Frames {sc.frame_start}-{sc.frame_end}  ({_shot_seconds():.1f} s)")
        col.separator()
        col.label(text="Animate")
        col.prop(s, "studio_motion", text="", placeholder="slow push-in, natural motion")
        bt = account.balance_text().split(" · ")[0]
        if bt:
            col.separator()
            col.label(text=bt)


# ---------------- the header: the prompt box and the buttons ----------------
def draw_header(layout, context):
    """Live | the prompt box + settings | Render Frame, Render Shot | (with a render shown) a Next menu."""
    sc = context.scene
    s = sc.iab
    j = shown_job()
    row = layout.row(align=True)
    if j:
        row.operator("iab.studio", text="Live", icon='OUTLINER_OB_CAMERA').do = "live"
    else:
        row.label(text="Live", icon='REC' if sc.camera else 'ERROR')
    n = s.studio_count
    c1 = cost_text("ia.image", n, s.studio_model)
    c2 = cost_text("ia.shot", 1, s.studio_shot_model or catalog.get("ia.shot")["defaults"]["model"])
    t1 = "Render Frame" + (f" ×{n}" if n > 1 else "") + (f" ({c1})" if c1 else "")
    t2 = "Render Shot" + (f" ({c2})" if c2 else "")
    # the prompt box takes what is left of the header (units of 20 px)
    unit = 20 * context.preferences.system.ui_scale
    fixed = 4 + 2 + (len(t1) + len(t2)) * 0.45 + 7 + (6 if j else 0)
    box = layout.row(align=True)
    box.ui_units_x = max(8, min(36, context.region.width / unit - fixed))
    box.prop(s, "studio_prompt", text="", placeholder="Describe the look...")
    box.popover(panel="IAB_PT_studio_settings", text="", icon='PREFERENCES')
    row = layout.row(align=True)
    row.enabled = bool(s.studio_prompt.strip()) and sc.camera is not None
    row.operator("iab.studio", text=t1, icon='RENDER_STILL').do = "render"
    row.operator("iab.studio", text=t2, icon='RENDER_ANIMATION').do = "shot"
    if j:
        nx = layout.row()
        nx.ui_units_x = 4.5
        nx.menu("IAB_MT_studio_use", text="Next", icon='FORWARD')


_orig = {}


def _is_studio(context):
    return context.area is not None and context.area.as_pointer() == S["area"]


def _wrap_headers():
    """In the Studio area only, Blender's Image Editor header becomes the Studio header and its tool bar is empty."""
    H, T = bpy.types.IMAGE_HT_header, bpy.types.IMAGE_HT_tool_header
    if _orig:
        return
    _orig["h"], _orig["t"] = H.draw, T.draw

    def h(self, context):
        if _is_studio(context):
            draw_header(self.layout, context)
        else:
            _orig["h"](self, context)

    def t(self, context):
        if not _is_studio(context):
            _orig["t"](self, context)
    H.draw, T.draw = h, t


def _unwrap_headers():
    if _orig:
        bpy.types.IMAGE_HT_header.draw, bpy.types.IMAGE_HT_tool_header.draw = _orig["h"], _orig["t"]
        _orig.clear()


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
        for flag, on in (("show_region_header", True), ("show_region_toolbar", False),
                         ("show_region_tool_header", False), ("show_region_ui", False)):
            if hasattr(sp, flag):
                setattr(sp, flag, on)
        S["area"] = area.as_pointer()
        region = next(r for r in area.regions if r.type == 'WINDOW')
        with context.temp_override(window=win, area=area, region=region):
            bpy.ops.iab.studio_input('INVOKE_DEFAULT')
        S["dg"] += 1  # first live frame
        if link.state["status"] != "connected" and link.install_info():
            link.connect(for_user=True)
        if not bpy.app.timers.is_registered(_tick):
            bpy.app.timers.register(_tick, first_interval=0.2)
        return {'FINISHED'}


CLASSES = (IAB_OT_studio_input, IAB_OT_studio, IAB_MT_studio_use, IAB_OT_studio_pick_model, IAB_PT_studio_settings,
           IAB_OT_studio_open)
_handle = []


def register():
    for c in CLASSES:
        bpy.utils.register_class(c)
    _wrap_headers()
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
    _unwrap_headers()
    for c in reversed(CLASSES):
        bpy.utils.unregister_class(c)
    _tex.clear()
