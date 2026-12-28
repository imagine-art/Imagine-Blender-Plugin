# SPDX-License-Identifier: GPL-3.0-or-later
"""ImagineArt Studio: a live viewer that works next to the user, like a real-time renderer's viewer.

The stage follows the scene camera live: drawn straight from the GPU (an offscreen viewport draw at the stage's size)
on every redraw, and redrawn the moment the scene, the frame or the followed 3D view changes. No files on the way. Nothing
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
@bpy.app.handlers.persistent  # survive opening a file (B-41)
def _dg_update(scene, depsgraph):
    kinds = (bpy.types.Object, bpy.types.Mesh, bpy.types.Material, bpy.types.Camera, bpy.types.Light,
             bpy.types.World, bpy.types.Curve, bpy.types.NodeTree)
    if any(isinstance(u.id, kinds) for u in depsgraph.updates):
        S["dg"] += 1
        S["dg_at"] = time.time()
        redraw()  # real-time: the live view redraws now


@bpy.app.handlers.persistent
def _frame_change(scene, *a):
    S["dg"] += 1
    S["dg_at"] = time.time()
    redraw()


def capture_live():
    """The scene camera (or the 3D view, by the Source setting) to <state>/studio/live.png: an OpenGL render, free."""
    sc = bpy.context.scene
    view = "viewport" if sc.iab.studio_source == 'VIEW' else "camera"
    if (view == "camera" and not sc.camera) or not commands._view3d():
        return False
    d = os.path.join(link.state_dir(), "studio")
    os.makedirs(d, exist_ok=True)
    tmp = os.path.join(d, f"live_{time.time_ns()}.png")
    commands.screenshot({"file": tmp, "view": view, "percentage": 50})
    live = os.path.join(d, "live.png")
    os.replace(tmp, live)
    S["live_file"], S["live_at"] = live, time.time()
    return True


# ---------------- real-time live view (GPU offscreen, no files) ----------------
_off = {"buf": None, "size": None, "tex": None, "key": None, "ok": True, "err": ""}


def _live_view_args(w, h):
    """(space, region, view_matrix, projection_matrix) for the scene camera or the 3D view, aspect w:h."""
    sc = bpy.context.scene
    v = commands._view3d()
    if not v:
        return None
    win, area, region = v
    space = area.spaces.active
    if sc.iab.studio_source == 'VIEW':
        r3d = space.region_3d
        proj = r3d.window_matrix.copy()
        proj[0][0] *= (region.width / max(1, region.height)) / (w / max(1, h))  # same vertical view, stage's aspect
        return space, region, r3d.view_matrix.copy(), proj
    cam = sc.camera
    if cam is None:
        return None
    dg = bpy.context.evaluated_depsgraph_get()
    ce = cam.evaluated_get(dg)
    r = sc.render
    proj = ce.calc_matrix_camera(dg, x=w, y=h, scale_x=r.pixel_aspect_x, scale_y=r.pixel_aspect_y)
    return space, region, ce.matrix_world.inverted(), proj


def _live_tex(r):
    """The live camera drawn now into an offscreen buffer the size of rect r; None if it can't be drawn here."""
    if not _off["ok"]:
        return None
    w, h = max(16, min(2048, int(r[2]))), max(16, min(2048, int(r[3])))
    sc0 = bpy.context.scene
    v = commands._view3d()
    shading = v[1].spaces.active.shading.type if v else None
    key = (S["dg"], w, h, sc0.iab.studio_source, sc0.camera.name if sc0.camera else None, shading)
    if _off["tex"] is not None and _off["key"] == key:  # nothing changed since the last draw: reuse it
        return _off["tex"]
    try:
        args = _live_view_args(w, h)
        if args is None:
            return None
        if _off["size"] != (w, h):
            if _off["buf"] is not None:
                _off["buf"].free()
            _off["buf"], _off["size"] = gpu.types.GPUOffScreen(w, h), (w, h)
        space, region, vm, pm = args
        sc = bpy.context.scene
        ov = space.overlay  # a camera view, not the editor: no outlines, gizmos or grid (like the OpenGL render)
        had = ov.show_overlays
        if had:
            ov.show_overlays = False
        try:
            _off["buf"].draw_view3d(sc, bpy.context.view_layer, space, region, vm, pm, do_color_management=True)
        finally:
            if had:
                ov.show_overlays = True
        _off["tex"], _off["key"] = _off["buf"].texture_color, key
        S["live_at"] = time.time()
        S["live_draws"] = S.get("live_draws", 0) + 1
        return _off["tex"]
    except Exception as e:  # no offscreen drawing on this GPU / build: fall back to the captured file
        _off["ok"], _off["err"] = False, str(e)[:200]
        print("ImagineArt Studio: real-time view unavailable, using captures:", _off["err"])
        return None


def _free_offscreen():
    if _off["buf"] is not None:
        try:
            _off["buf"].free()
        except Exception:
            pass
    _off.update(buf=None, size=None, tex=None, key=None)


def _draw_live(r, radius, s):
    tex = _live_tex(r)
    if tex is not None:
        gallery._draw_image(tex, r, radius, 1.0, cover=True)
        return True
    if S["live_file"]:
        return _draw_file(S["live_file"], r, radius, s)
    return False


@bpy.app.handlers.persistent
def _view3d_drawn():
    """A 3D view redrew (navigation, edits): when Studio follows the 3D view, it redraws with it."""
    if S["area"] is not None and bpy.context.scene.iab.studio_source == 'VIEW':
        v = commands._view3d()
        if v and bpy.context.area is not None and bpy.context.area.as_pointer() == v[1].as_pointer():
            # only when the view moved: Studio's own draw toggles overlays, which redraws the 3D view (no loop)
            sig = tuple(round(x, 5) for row in v[1].spaces.active.region_3d.view_matrix for x in row)
            if sig != S.get("v3d_sig"):
                S["v3d_sig"] = sig
                S["dg"] += 1
                redraw()


def _tick():
    w, a = find_area()
    if a is None:
        return None
    sp = a.spaces[0]
    if getattr(sp, "show_region_tool_header", False):  # Blender's image tool bar has nothing for Studio
        sp.show_region_tool_header = False
    # N opens on the ImagineArt tab: picked once each time the sidebar opens (the user can still switch tabs).
    # The category only sticks after the sidebar has drawn (B-38), so retry until it reads back.
    ui = next((r for r in a.regions if r.type == 'UI'), None)
    if not sp.show_region_ui:
        S["ui_tab_set"] = False
    elif not S.get("ui_tab_set") and ui is not None and ui.width > 1:
        try:
            if ui.active_panel_category != "ImagineArt":
                ui.active_panel_category = "ImagineArt"
            S["ui_tab_set"] = ui.active_panel_category == "ImagineArt"
        except Exception:
            pass
    if bpy.context.scene.iab.studio_source == 'VIEW':  # following the 3D view: navigating it counts as a change
        v = commands._view3d()
        sig = tuple(round(x, 4) for row in v[2].data.view_matrix for x in row) if v and v[2].data else None
        if sig != S.get("view_sig"):
            S["view_sig"], S["dg"], S["dg_at"] = sig, S["dg"] + 1, time.time()
    if not _off["ok"] and S["live_dg"] != S["dg"] and time.time() - S["dg_at"] > 0.3:  # fallback: captures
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
    _start("ia.image", prompt, [jobs.capture("viewport" if sc.iab.studio_source == 'VIEW' else "camera")], params,
           sc.iab.studio_count)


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
    colour = (im.color_mode, im.color_depth)  # picking a video format changes these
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
        im.color_mode, im.color_depth = colour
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


# ---------------- the view: live camera or a render; a strip of renders; the prompt box at the bottom ----------------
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


def _button(name, r, label, s, primary=False, enabled=True):
    hov = S.get("hover") == name and enabled
    if primary:
        fill = (0.33, 0.47, 0.85, 1.0) if enabled else (0.33, 0.47, 0.85, 0.35)  # Blender's selection blue
        if hov:
            fill = (0.40, 0.54, 0.92, 1.0)
    else:
        fill = (1, 1, 1, 0.16) if hov else (1, 1, 1, 0.09)
    _rrect(r, 5 * s, fill)
    _text(r[0] + (r[2] - _tw(label, 12 * s)) / 2, r[1] + r[3] / 2 - 4.5 * s, label, 12 * s,
          C_TEXT if enabled else C_DIM)
    if enabled:
        S["hits"][name] = r


# the prompt box: wrapped lines that remember where each starts in the text (for the cursor)
def _wrap_idx(text, size, width):
    lines, start, i = [], 0, 0
    last_space = -1
    while i < len(text):
        if text[i] == " ":
            last_space = i
        if _tw(text[start:i + 1], size) > width and i > start:
            cut = last_space + 1 if last_space >= start else i
            lines.append((start, text[start:cut]))
            start, last_space = cut, -1
            i = cut
            continue
        i += 1
    lines.append((start, text[start:]))
    return lines


def _draw_prompt(box, s):
    x, y, w, h = box
    sc = bpy.context.scene
    text = sc.iab.studio_prompt
    editing = S.get("edit")
    _rrect(box, 8 * s, (0.09, 0.09, 0.095, 1.0), (0.33, 0.47, 0.85, 1.0) if editing else (1, 1, 1, 0.14),
           1.5 if editing else 1.0)
    S["hits"]["prompt"] = (x, y, w - 250 * s, h)
    bw = 236 * s
    tx, tw = x + 14 * s, w - bw - 34 * s
    size, lh = 13 * s, 19 * s
    if not text and not editing:
        _text(tx, y + h - 26 * s, "Describe the look, e.g. golden hour, wet cobblestones, 35 mm photo", size, C_DIM)
    else:
        lines = _wrap_idx(text, size, tw) if text else [(0, "")]
        if editing:  # typing: the three lines around the cursor
            cur0 = min(S.get("cursor", len(text)), len(text))
            k = next((n for n, (st, ln) in enumerate(lines) if st <= cur0 <= st + len(ln)), len(lines) - 1)
            lo = max(0, min(k - 2, len(lines) - 3))
            lines = lines[lo:lo + 3]
        elif len(lines) > 3:  # not typing: the start of the prompt, with a mark that more follows
            st, ln = lines[2]
            lines = lines[:2] + [(st, ln.rstrip()[:max(0, len(ln.rstrip()) - 1)] + "…")]
        ty = y + h - 26 * s
        cur = min(S.get("cursor", len(text)), len(text))
        for st, ln in lines:
            _text(tx, ty, ln, size, C_TEXT)
            if editing and st <= cur <= st + len(ln) and int(time.time() * 2) % 2 == 0:
                cx = tx + _tw(ln[:cur - st], size)
                _rrect((cx, ty - 3 * s, 1.5 * s, 16 * s), 0, C_TEXT)
            ty -= lh
    hint = "Enter: done   ·   Esc: cancel" if editing else ""
    if hint:
        _text(tx, y + 8 * s, hint, 10 * s, C_DIM)
    # the buttons inside the box
    ok = bool(text.strip()) and (sc.camera is not None or sc.iab.studio_source == 'VIEW')
    n = sc.iab.studio_count
    c1 = cost_text("ia.image", n, sc.iab.studio_model)
    c2 = cost_text("ia.shot", 1, sc.iab.studio_shot_model or catalog.get("ia.shot")["defaults"]["model"])
    bx = x + w - bw - 10 * s
    bh = 30 * s
    by = y + h - bh - 10 * s
    _button("render", (bx, by, bw, bh), "Render Frame" + (f" ×{n}" if n > 1 else "") + (f"  ·  {c1}" if c1 else ""),
            s, primary=True, enabled=ok)
    _button("shot", (bx, by - bh - 6 * s, bw - 36 * s, bh), "Render Shot" + (f"  ·  {c2}" if c2 else ""), s,
            enabled=ok and sc.camera is not None)
    _button("settings", (bx + bw - 30 * s, by - bh - 6 * s, 30 * s, bh), "...", s)


def draw():
    area = bpy.context.area
    if area is None or area.as_pointer() != S["area"]:
        return
    region = bpy.context.region
    s = bpy.context.preferences.system.ui_scale
    W, H = region.width, region.height
    ui = next((x for x in area.regions if x.type == 'UI'), None)
    side = ui.width if ui is not None and ui.width > 1 and bpy.context.preferences.system.use_region_overlap else 0
    W -= side
    _rrect((0, 0, region.width, H), 0, C_BG)
    S["hits"] = {}
    pad = 12 * s
    prompt_h = 96 * s
    strip_h = 64 * s if S["renders"] else 0
    _draw_prompt((pad, pad, W - 2 * pad, prompt_h), s)
    y0 = pad + prompt_h + 10 * s
    strip_box = (pad, y0, W - 2 * pad, strip_h)
    if strip_h:
        y0 += strip_h + 10 * s
    r = _fit_rect((pad, y0, W - 2 * pad, H - y0 - pad), _camera_aspect())
    S["stage"] = r
    if strip_h:
        _draw_strip(strip_box, s)
    live = _live_tex(r) is not None or S["live_file"]
    busy = not _off["ok"] and S["live_dg"] != S["dg"]
    j = shown_job()
    src = "3D View" if bpy.context.scene.iab.studio_source == 'VIEW' else "Camera"
    if j is None:
        if live:
            _draw_live(r, 6 * s, s)
        else:
            t = "Add a camera to the scene" if not bpy.context.scene.camera else "Starting the live view..."
            _text(r[0] + (r[2] - _tw(t, 12 * s)) / 2, r[1] + r[3] / 2, t, 12 * s, C_DIM)
        _chip(r[0] + 10 * s, r[1] + r[3] - 32 * s, f"Live  ·  {src}", C_BUSY if busy else C_LIVE, s)
    else:
        f = j["files"][0]
        _draw_file(f, r, 6 * s, s)
        if not _is_video(f) and live and S["split"] > 0.001:  # the live camera, revealed by dragging
            cut = r[0] + r[2] * S["split"]
            vx, vy = gpu.state.viewport_get()[:2]
            gpu.state.scissor_test_set(True)
            gpu.state.scissor_set(int(vx + r[0]), int(vy + r[1]), max(1, int(cut - r[0])), int(r[3]))
            _draw_live(r, 6 * s, s)
            gpu.state.scissor_test_set(False)
            _line([(cut, r[1]), (cut, r[1] + r[3])], C_TEXT, 1.5)
        hint = "" if _is_video(f) else "  ·  drag to compare"
        _chip(r[0] + 10 * s, r[1] + r[3] - 32 * s, _label(j["id"]) + hint, None, s)
    msg, t = S["flash"]
    if msg and time.time() - t < 3:
        mw = _tw(msg, 12 * s) + 24 * s
        _rrect(((W - mw) / 2, H - 46 * s, mw, 26 * s), 13 * s, (0.05, 0.05, 0.06, 0.92))
        _text((W - mw) / 2 + 12 * s, H - 37 * s, msg, 12 * s, C_TEXT)


def _draw_live_thumb(t, s):
    """The Live tile: the stage's live texture, scaled down (drawn once per redraw)."""
    tex = _live_tex(S["stage"])
    if tex is not None:
        gallery._draw_image(tex, t, 5 * s, 1.0, cover=True)
    elif S["live_file"]:
        _draw_file(S["live_file"], t, 5 * s, s)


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
            if S["stage"]:
                _draw_live_thumb(t, s)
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
        S["hits"]["strip:" + key] = t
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


def _toggle_sidebar():
    w, a = find_area()
    if a is not None:
        a.spaces[0].show_region_ui = not a.spaces[0].show_region_ui


def canvas_click(name):
    if name.startswith("strip:"):
        strip_click(name[6:])
    elif name == "prompt":
        S["edit"], S["cursor"] = True, len(bpy.context.scene.iab.studio_prompt)
    elif name == "render":
        render_frame()
    elif name == "shot":
        _flash("Recording the shot...")

        def go():
            try:
                render_shot()
            except Exception as e:
                _flash(f"{e}"[:90])
        bpy.app.timers.register(go, first_interval=0.15)
    elif name == "settings":
        _toggle_sidebar()


def _type(event):
    """Typing in the prompt box. Returns True when the key was used."""
    s = bpy.context.scene.iab
    t, cur = s.studio_prompt, min(S.get("cursor", 0), len(s.studio_prompt))
    mod = event.ctrl or event.oskey
    k = event.type
    if k in ('RET', 'NUMPAD_ENTER', 'ESC'):
        if k == 'ESC':
            s.studio_prompt = S.get("before", t)
        S["edit"] = False
        return True
    if mod and k == 'V':
        clip = bpy.context.window_manager.clipboard.replace("\n", " ")
        s.studio_prompt, S["cursor"] = t[:cur] + clip + t[cur:], cur + len(clip)
    elif mod and k == 'C':
        bpy.context.window_manager.clipboard = t
    elif mod and k in ('A', 'BACK_SPACE'):  # clear all
        s.studio_prompt, S["cursor"] = "", 0
    elif k == 'BACK_SPACE':
        if cur:
            s.studio_prompt, S["cursor"] = t[:cur - 1] + t[cur:], cur - 1
    elif k == 'DEL':
        s.studio_prompt = t[:cur] + t[cur + 1:]
    elif k == 'LEFT_ARROW':
        S["cursor"] = max(0, cur - 1)
    elif k == 'RIGHT_ARROW':
        S["cursor"] = min(len(t), cur + 1)
    elif k in ('HOME', 'UP_ARROW'):
        S["cursor"] = 0
    elif k in ('END', 'DOWN_ARROW'):
        S["cursor"] = len(t)
    elif event.unicode and not mod and event.unicode.isprintable():
        s.studio_prompt, S["cursor"] = t[:cur] + event.unicode + t[cur:], cur + len(event.unicode)
    else:
        return False
    return True


class IAB_OT_studio_input(bpy.types.Operator):
    """Mouse and typing in the Studio view: the prompt box, its buttons, the strip, the compare drag"""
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
        hits = S.get("hits", {})
        if S.get("edit") and event.value == 'PRESS' and event.type not in ('LEFTMOUSE', 'MOUSEMOVE', 'INBETWEEN_MOUSEMOVE'):
            if _type(event):
                redraw()
                return {'RUNNING_MODAL'}  # typing never reaches Blender's shortcuts
        if event.type == 'MOUSEMOVE':
            if S["drag"]:
                r = S["stage"]
                S["split"] = min(1.0, max(0.0, (px - r[0]) / r[2]))
                redraw()
                return {'RUNNING_MODAL'}
            name = next((n for n, t in hits.items() if inside and _inside(t, px, py)), None)
            if name != S.get("hover"):
                S["hover"] = name
                redraw()
            return {'PASS_THROUGH'}
        if event.type == 'LEFTMOUSE' and event.value == 'RELEASE' and S["drag"]:
            S["drag"] = False
            return {'RUNNING_MODAL'}
        if event.type == 'LEFTMOUSE' and event.value == 'PRESS' and inside:
            name = next((n for n, t in hits.items() if n != "prompt" and _inside(t, px, py)), None) or \
                ("prompt" if "prompt" in hits and _inside(hits["prompt"], px, py) else None)
            if name != "prompt":
                S["edit"] = False
            if name:
                if name == "prompt" and not S.get("edit"):
                    S["before"] = context.scene.iab.studio_prompt
                try:
                    canvas_click(name)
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
    """Studio settings, in the Studio view's sidebar (N)"""
    bl_space_type = 'IMAGE_EDITOR'
    bl_region_type = 'UI'
    bl_category = "ImagineArt"
    bl_label = "Studio Settings"

    @classmethod
    def poll(cls, context):
        return context.area is not None and context.area.as_pointer() == S["area"]

    def draw(self, context):
        s = context.scene.iab
        sc = context.scene
        lay = self.layout
        lay.use_property_split = True
        lay.use_property_decorate = False
        lay.prop(s, "studio_source", text="Live From")
        col = lay.column(heading="Render Frame")
        row = col.split(factor=0.4, align=True)  # Blender's property-split column: label right-aligned
        lab = row.row()
        lab.alignment = 'RIGHT'
        lab.label(text="Frame model")
        row.operator("iab.studio_pick_model", text=s.studio_model or "ImagineArt default", icon='IMAGE_DATA').kind = "image"
        col.prop(s, "studio_count", text="Images")
        col = lay.column(heading="Render Shot")
        row = col.split(factor=0.4, align=True)  # Blender's property-split column: label right-aligned
        lab = row.row()
        lab.alignment = 'RIGHT'
        lab.label(text="Shot model")
        row.operator("iab.studio_pick_model", text=s.studio_shot_model or catalog.get("ia.shot")["defaults"]["model"],
                     icon='FILE_MOVIE').kind = "video_ref"
        col.label(text=f"Frames {sc.frame_start}-{sc.frame_end}  ({_shot_seconds():.1f} s)")
        lay.prop(s, "studio_motion", text="Animate", placeholder="slow push-in, natural motion")
        bt = account.balance_text().split(" · ")[0]
        if bt:
            lay.label(text=bt)


# ---------------- the header ----------------
def draw_header(layout, context):
    """Live | (a render shown) Next menu | the sidebar toggle."""
    j = shown_job()
    row = layout.row(align=True)
    if j:
        row.operator("iab.studio", text="Back to Live", icon='OUTLINER_OB_CAMERA').do = "live"
    else:
        src = "3D View" if context.scene.iab.studio_source == 'VIEW' else "Camera"
        row.label(text=f"ImagineArt Studio  ·  Live from {src}", icon='REC')
    if j:
        nx = layout.row()
        nx.ui_units_x = 4.5
        nx.menu("IAB_MT_studio_use", text="Next", icon='FORWARD')
    layout.separator_spacer()
    layout.prop(context.space_data, "show_region_ui", text="", icon='PREFERENCES')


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
                         ("show_region_tool_header", False), ("show_region_ui", False)):  # N opens the settings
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
            bpy.app.timers.register(_tick, first_interval=0.2, persistent=True)
        return {'FINISHED'}


CLASSES = (IAB_OT_studio_input, IAB_OT_studio, IAB_MT_studio_use, IAB_OT_studio_pick_model, IAB_PT_studio_settings,
           IAB_OT_studio_open)
_handle = []
_v3d_handle = []


def register():
    for c in CLASSES:
        bpy.utils.register_class(c)
    _wrap_headers()
    _handle.append(bpy.types.SpaceImageEditor.draw_handler_add(draw, (), 'WINDOW', 'POST_PIXEL'))
    _v3d_handle.append(bpy.types.SpaceView3D.draw_handler_add(_view3d_drawn, (), 'WINDOW', 'POST_PIXEL'))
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
    while _v3d_handle:
        bpy.types.SpaceView3D.draw_handler_remove(_v3d_handle.pop(), 'WINDOW')
    _free_offscreen()
    _unwrap_headers()
    for c in reversed(CLASSES):
        bpy.utils.unregister_class(c)
    _tex.clear()
