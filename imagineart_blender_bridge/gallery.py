# SPDX-License-Identifier: GPL-3.0-or-later
"""Generations gallery in the 3D viewport.

A "Generations" button sits at the bottom right of every 3D viewport. It opens a landscape strip along the
bottom of the viewport (scroll sideways with the wheel, a trackpad swipe or by dragging its background) with everything generated
(by the user or an agent, on ImagineArt): thumbnails in a grid, newest first, running jobs on top, filter
chips (All, Images, Video, 3D, Worlds).

Drag a tile out of the drawer and drop it:
- on an object: an image or video becomes that object's texture (the material slot under the cursor); a model is
  placed standing on the surface where you dropped it;
- on empty space: it is placed on the floor there (images and videos as planes);
- an environment sets the world wherever you drop it.
Double-click a tile to add it beside the scene. Every drop is one undo step.

Mechanics: gpu + blf in a POST_PIXEL handler; an invisible gizmo takes hover, clicks and drags with its own
invoke/modal/exit (B-14, B-19); placing runs from a timer right after the release.
"""
import math
import os
import time

import blf
import bpy
import gpu
from bpy_extras import view3d_utils
from gpu_extras.batch import batch_for_shader
from mathutils import Matrix, Vector

from . import jobs, link, paths, thumbs

FILTERS = [("all", "All"), ("image", "Images"), ("video", "Video"), ("model", "3D"), ("environment", "Worlds"),
           ("audio", "Sound")]
KIND_LABEL = {"image": "Image", "video": "Video", "model": "3D", "environment": "World", "audio": "Sound", "file": "File"}
G = {"open": False, "filter": "all", "scroll": 0.0, "rects": {}, "hover": None, "drag": None, "last_click": (None, 0.0),
     "flash": ("", 0.0), "tiles": {}, "tilex": {}}
_tex = {}  # raw preview path -> (mtime, GPUTexture)
_budget = [4]
_handles = []
_other = []  # (space type, handle) for the drag ghost in other editors

C_CARD = (0.075, 0.075, 0.078, 0.96)
C_TILE = (0.13, 0.13, 0.14, 1.0)
C_EDGE = (1, 1, 1, 0.08)
C_EDGE_HI = (1, 1, 1, 0.22)
C_TEXT = (0.96, 0.96, 0.96, 1.0)
C_DIM = (0.58, 0.58, 0.60, 1.0)
C_FAINT = (0.40, 0.40, 0.42, 1.0)
C_ACCENT = (0.62, 0.42, 1.0, 1.0)  # ImagineArt violet
C_ACCENT_BG = (0.62, 0.42, 1.0, 0.20)
C_CHIP_ON = (1, 1, 1, 0.12)
C_BTN = (1, 1, 1, 0.07)


def _enabled():
    return bool(getattr(link.prefs(), "show_gallery", True))


def _scale():
    return bpy.context.preferences.system.ui_scale


# ---------------- drawing primitives ----------------
_sh = {}


def _shader(name):
    if name not in _sh:
        _sh[name] = gpu.shader.from_builtin(name)
    return _sh[name]


def _rr_points(x, y, w, h, r, seg=8):
    r = max(0.0, min(r, w / 2, h / 2))
    pts = []
    for cx, cy, a0 in ((x + w - r, y + h - r, 0), (x + r, y + h - r, 90), (x + r, y + r, 180), (x + w - r, y + r, 270)):
        for i in range(seg + 1):
            a = math.radians(a0 + 90 * i / seg)
            pts.append((cx + r * math.cos(a), cy + r * math.sin(a)))
    return pts


def _fill(pts, color):
    cx = sum(p[0] for p in pts) / len(pts)
    cy = sum(p[1] for p in pts) / len(pts)
    tris = []
    for i in range(len(pts)):
        tris += [(cx, cy), pts[i], pts[(i + 1) % len(pts)]]
    gpu.state.blend_set('ALPHA')  # blf.draw turns blending off (B-15)
    sh = _shader('UNIFORM_COLOR')
    sh.uniform_float("color", color)
    batch_for_shader(sh, 'TRIS', {"pos": tris}).draw(sh)


def _line(pts, color, width=1.0, closed=False):
    gpu.state.blend_set('ALPHA')
    sh = _shader('POLYLINE_UNIFORM_COLOR')
    pts = list(pts) + ([pts[0]] if closed else [])
    sh.uniform_float("viewportSize", gpu.state.viewport_get()[2:])
    sh.uniform_float("lineWidth", width)
    sh.uniform_float("color", color)
    batch_for_shader(sh, 'LINE_STRIP', {"pos": pts}).draw(sh)


def _rrect(r, radius, fill=None, edge=None, width=1.0):
    pts = _rr_points(*r, radius)
    if fill:
        _fill(pts, fill)
    if edge:
        _line(pts, edge, width, closed=True)


def _text(x, y, s, size, color):
    blf.size(0, size)
    blf.color(0, *color)
    blf.position(0, x, y, 0)
    blf.draw(0, s)


def _tw(s, size):
    blf.size(0, size)
    return blf.dimensions(0, s)[0]


def _fit(s, size, width):
    if _tw(s, size) <= width:
        return s
    while s and _tw(s + "...", size) > width:
        s = s[:-1]
    return s + "..."


def _inside(r, px, py):
    x, y, w, h = r
    return x <= px <= x + w and y <= py <= y + h


_img_sh = [None]


def _image_shader():
    """Textured quad clipped to a rounded rectangle (falls back to the plain built-in image shader)."""
    if _img_sh[0] is None:
        try:
            info = gpu.types.GPUShaderCreateInfo()
            info.vertex_in(0, 'VEC2', "pos")
            info.vertex_in(1, 'VEC2', "uv")
            iface = gpu.types.GPUStageInterfaceInfo("iab_gallery_iface")
            iface.smooth('VEC2', "uvI")
            iface.smooth('VEC2', "pI")
            info.vertex_out(iface)
            info.push_constant('MAT4', "ModelViewProjectionMatrix")
            info.push_constant('VEC4', "rect")
            info.push_constant('FLOAT', "radius")
            info.push_constant('FLOAT', "alpha")
            info.sampler(0, 'FLOAT_2D', "image")
            info.fragment_out(0, 'VEC4', "FragColor")
            info.vertex_source("void main(){ uvI = uv; pI = pos; "
                               "gl_Position = ModelViewProjectionMatrix * vec4(pos, 0.0, 1.0); }")
            info.fragment_source(
                "void main(){ vec2 c = rect.xy + rect.zw * 0.5; vec2 q = abs(pI - c) - (rect.zw * 0.5 - vec2(radius));"
                " float d = length(max(q, 0.0)) + min(max(q.x, q.y), 0.0) - radius;"
                " float m = clamp(0.5 - d, 0.0, 1.0); vec4 col = texture(image, uvI);"
                " FragColor = vec4(col.rgb, col.a * m * alpha); }")
            _img_sh[0] = ("custom", gpu.shader.create_from_info(info))
        except Exception:
            _img_sh[0] = ("builtin", _shader('IMAGE'))
    return _img_sh[0]


def _texture(raw):
    try:
        mt = os.path.getmtime(raw)
    except OSError:
        return None
    hit = _tex.get(raw)
    if hit and hit[0] == mt:
        return hit[1]
    if _budget[0] <= 0:
        return None  # a few new previews per redraw, so opening the gallery never stalls
    _budget[0] -= 1
    try:
        w, h, data = thumbs.read_raw(raw)
        try:
            import numpy as np
            vals = (np.frombuffer(data, dtype=np.uint8).astype(np.float32) / 255.0).tolist()
        except ImportError:
            vals = [b / 255.0 for b in data]
        buf = gpu.types.Buffer('FLOAT', w * h * 4, vals)
        tex = gpu.types.GPUTexture((w, h), format='RGBA16F', data=buf)
    except Exception:
        return None
    _tex[raw] = (mt, tex)
    return tex


def _draw_image(tex, r, radius, alpha=1.0, cover=True):
    """Draw tex into rect r (x, y, w, h), cropped to fill it (cover) or fitted inside it."""
    x, y, w, h = r
    tw, th = tex.width, tex.height
    u0, v0, u1, v1 = 0.0, 0.0, 1.0, 1.0
    if cover:
        ta, ra = tw / th, w / h
        if ta > ra:
            k = ra / ta
            u0, u1 = 0.5 - k / 2, 0.5 + k / 2
        else:
            k = ta / ra
            v0, v1 = 0.5 - k / 2, 0.5 + k / 2
    else:
        ta, ra = tw / th, w / h
        if ta > ra:
            nh = w / ta
            y, h = y + (h - nh) / 2, nh
        else:
            nw = h * ta
            x, w = x + (w - nw) / 2, nw
    pos = [(x, y), (x + w, y), (x + w, y + h), (x, y), (x + w, y + h), (x, y + h)]
    uv = [(u0, v0), (u1, v0), (u1, v1), (u0, v0), (u1, v1), (u0, v1)]
    kind, sh = _image_shader()
    gpu.state.blend_set('ALPHA')
    batch = batch_for_shader(sh, 'TRIS', {"pos": pos, "uv" if kind == "custom" else "texCoord": uv})
    sh.bind()
    if kind == "custom":
        sh.uniform_float("ModelViewProjectionMatrix", gpu.matrix.get_projection_matrix() @ gpu.matrix.get_model_view_matrix())
        sh.uniform_float("rect", (x, y, w, h))
        sh.uniform_float("radius", radius)
        sh.uniform_float("alpha", alpha)
    sh.uniform_sampler("image", tex)
    batch.draw(sh)


# ---------------- icons for tiles without a preview ----------------
def _icon(kind, cx, cy, k, col):
    if kind == "model":
        a = [(cx, cy + k), (cx + k * 0.87, cy + k * 0.5), (cx + k * 0.87, cy - k * 0.5), (cx, cy - k),
             (cx - k * 0.87, cy - k * 0.5), (cx - k * 0.87, cy + k * 0.5)]
        _line(a, col, 1.5, closed=True)
        _line([(cx - k * 0.87, cy + k * 0.5), (cx, cy), (cx + k * 0.87, cy + k * 0.5)], col, 1.5)
        _line([(cx, cy), (cx, cy - k)], col, 1.5)
    elif kind == "video":
        _fill([(cx - k * 0.45, cy - k * 0.6), (cx + k * 0.65, cy), (cx - k * 0.45, cy + k * 0.6)], col)
    elif kind == "audio":  # a few waveform bars
        for i, hh in enumerate((0.35, 0.7, 1.0, 0.55, 0.85, 0.4, 0.6)):
            x = cx + (i - 3) * k * 0.28
            _line([(x, cy - k * hh * 0.8), (x, cy + k * hh * 0.8)], col, 2.0)
    elif kind == "environment":
        pts = [(cx + k * math.cos(2 * math.pi * i / 36), cy + k * math.sin(2 * math.pi * i / 36)) for i in range(36)]
        _line(pts, col, 1.5, closed=True)
        _line([(cx - k, cy), (cx + k, cy)], col, 1.2)
        _line([(cx + k * 0.45 * math.cos(math.pi * i / 18 - math.pi / 2), cy + k * math.sin(math.pi * i / 18 - math.pi / 2))
               for i in range(19)], col, 1.2)
    else:
        _rrect((cx - k * 0.8, cy - k * 0.6, k * 1.6, k * 1.2), 3, None, col, 1.5)
        _fill([(cx - k * 0.6, cy - k * 0.4), (cx - k * 0.1, cy + k * 0.2), (cx + k * 0.2, cy - k * 0.1),
               (cx + k * 0.6, cy - k * 0.4)], col)


def _spinner(cx, cy, r, s):
    t = time.time() * 4
    for i in range(10):
        a = t - i * 0.35
        al = 1.0 - i / 10
        _fill([(cx + r * math.cos(a) + 1.6 * s * math.cos(j * math.pi / 4), cy + r * math.sin(a) + 1.6 * s * math.sin(j * math.pi / 4))
               for j in range(8)], (C_ACCENT[0], C_ACCENT[1], C_ACCENT[2], al))


# ---------------- data ----------------
def items():
    """Running jobs first, then finished results newest first, filtered."""
    out = []
    for j in reversed(list(jobs.jobs.values())):
        if j.get("status") in ("done", "failed", "import failed", "cancelled"):
            continue
        out.append({"id": j["id"], "label": j.get("label", ""), "kind": "running", "status": j.get("status", ""),
                    "created": j.get("created", time.time()), "group": j.get("group", "")})
    for j in reversed(list(jobs.jobs.values())):  # failed ones stay until retried or removed
        if j.get("status") in ("failed", "import failed") and not j.get("hidden") and not j.get("dismissed"):
            out.append({"id": j["id"], "label": j.get("label", ""), "kind": "failed", "error": j.get("error") or "",
                        "created": j.get("created", time.time()), "group": j.get("group", "")})
    for it in jobs.gallery_items():
        out.append(it)
    f = G["filter"]
    if f != "all":
        grp = {"image": "image", "video": "video", "model": "model3d", "environment": "environment", "audio": "audio"}[f]
        out = [i for i in out if i["kind"] == f or (i["kind"] in ("running", "failed") and i.get("group") == grp)]
    return out


def flash(msg):
    G["flash"] = (msg, time.time())


# ---------------- layout + draw ----------------
def _visible_span(area, region):
    x0, x1 = 0, region.width
    for r in area.regions:
        if r.type == 'UI' and r.width > 1 and r.x > region.x:
            x1 = min(x1, r.x - region.x)
        if r.type == 'TOOLS' and r.width > 1:
            x0 = max(x0, r.x + r.width - region.x)
    return x0, x1


TILE = 118  # preview size in px at UI scale 1 (smaller in short viewports)


def _tile(region, s):
    return max(56.0, min(TILE, (region.height / s - 120) * 0.42))


def layout(area, region):
    s = _scale()
    x0, x1 = _visible_span(area, region)
    m = 12 * s
    pill_h = 34 * s
    n_done = len(jobs.gallery_items())
    label = f"Generations  {n_done}" if n_done else "Generations"
    pill_w = _tw(label, 13 * s) + 54 * s
    L = {"s": s, "pill": (x1 - m - pill_w, m, pill_w, pill_h), "pill_label": label}
    if G["open"]:
        # a landscape strip tied to the bottom of the viewport, as wide as the visible view
        L["tile"] = _tile(region, s)
        h = 46 * s + L["tile"] * s + 34 * s + 18 * s
        L["drawer"] = (x0 + m, m, max(240 * s, (x1 - x0) - 2 * m), h)
    return L


def draw():
    ctx = bpy.context
    area, region = ctx.area, ctx.region
    if not _enabled() or area is None or region is None or region.type != 'WINDOW':
        return
    L = layout(area, region)
    s = L["s"]
    _budget[0] = 4
    R = {}
    gpu.state.blend_set('ALPHA')
    if G["open"]:
        _draw_drawer(L, R, area)
    else:
        _draw_pill(L, R)
    d = G["drag"]
    if d and d.get("moving") and d.get("over", area.as_pointer()) == area.as_pointer() and d.get("win"):
        _draw_ghost({**d, "mouse": (d["win"][0] - region.x, d["win"][1] - region.y)}, region, s)
    msg, t = G["flash"]
    if msg and time.time() - t < 3:
        px, py, pw, ph = L["pill"]
        tw = _tw(msg, 12 * s) + 28 * s
        if G["open"]:
            dx, dy, dw, dh = L["drawer"]
            fr = (dx + dw - tw, dy + dh + 8 * s, tw, 28 * s)
        else:
            fr = (px - tw - 8 * s, py + (ph - 28 * s) / 2, tw, 28 * s)
        _rrect(fr, 14 * s, C_CARD, C_EDGE)
        _text(fr[0] + 14 * s, fr[1] + 9 * s, msg, 12 * s, C_TEXT)
    gpu.state.blend_set('NONE')
    G["rects"][area.as_pointer()] = R


def _draw_pill(L, R):
    s = L["s"]
    r = L["pill"]
    hov = G["hover"] == "pill"
    _rrect(r, r[3] / 2, C_CARD, C_EDGE_HI if (hov or G["open"]) else C_EDGE)
    x, y, w, h = r
    # 2x2 grid icon
    gx, gy, k = x + 16 * s, y + h / 2 - 6 * s, 5 * s
    for i in range(2):
        for j in range(2):
            _rrect((gx + i * (k + 2 * s), gy + j * (k + 2 * s), k, k), 1.5 * s, C_ACCENT if G["open"] else C_TEXT)
    _text(x + 38 * s, y + h / 2 - 5 * s, L["pill_label"], 13 * s, C_TEXT)
    if any(j.get("status") not in ("done", "failed", "import failed", "cancelled") for j in jobs.jobs.values()):
        _spinner(x + w - 12 * s, y + h - 8 * s, 3 * s, s * 0.6)
    R["pill"] = r


def _draw_drawer(L, R, area):
    s = L["s"]
    x, y, w, h = L["drawer"]
    R["drawer"] = L["drawer"]
    _rrect(L["drawer"], 16 * s, C_CARD, C_EDGE)
    pad = 14 * s
    # header row: title, filter chips, hint, close
    hy = y + h - 36 * s
    gx, gy, k = x + pad, hy + 7 * s, 5 * s
    for i in range(2):
        for j in range(2):
            _rrect((gx + i * (k + 2 * s), gy + j * (k + 2 * s), k, k), 1.5 * s, C_ACCENT)
    _text(x + pad + 20 * s, hy + 8 * s, "Generations", 15 * s, C_TEXT)
    its = items()
    n = len([i for i in its if i["kind"] != "running"])
    cx0 = x + pad + 20 * s + _tw("Generations", 15 * s) + 8 * s
    _text(cx0, hy + 8 * s, str(n), 13 * s, C_FAINT)
    cx0 += _tw(str(n), 13 * s) + 18 * s
    for key, label in FILTERS:
        cw = _tw(label, 12 * s) + 20 * s
        r = (cx0, hy + 1 * s, cw, 26 * s)
        on = G["filter"] == key
        _rrect(r, 13 * s, C_CHIP_ON if on else (C_BTN if G["hover"] == f"filter:{key}" else None),
               None if on else C_EDGE)
        _text(cx0 + 10 * s, hy + 9 * s, label, 12 * s, C_TEXT if on else C_DIM)
        R[f"filter:{key}"] = r
        cx0 += cw + 6 * s
    close = (x + w - pad - 24 * s, hy + 2 * s, 24 * s, 24 * s)
    _rrect(close, 12 * s, C_BTN if G["hover"] == "close" else None)
    k = 5 * s
    ccx, ccy = close[0] + close[2] / 2, close[1] + close[3] / 2
    _line([(ccx - k, ccy - k), (ccx + k, ccy + k)], C_DIM, 1.5)
    _line([(ccx - k, ccy + k), (ccx + k, ccy - k)], C_DIM, 1.5)
    R["close"] = close
    hv = G["hover"]
    foot = "Drag onto the scene, an object or another editor. Double-click adds it. Right-click for more."
    if hv and hv.startswith("tile:"):
        hit_ = G["tiles"].get(area.as_pointer(), {}).get(hv[5:])
        if hit_ and hit_[1]["kind"] == "failed":
            foot = f"Failed: {hit_[1].get('error') or 'no reason given'}"
        elif hit_ and hit_[1]["kind"] == "running":
            foot = f"{_short(hit_[1]['label'])}: {jobs.status_text(hit_[1]['status'])}. The X cancels it."
        elif hit_:
            foot = f"{KIND_LABEL.get(hit_[1]['kind'], 'File')}: {hit_[1]['label']}"
    room = close[0] - 16 * s - (cx0 + 10 * s)
    if room > 80 * s:
        ft = _fit(foot, 11.5 * s, room)
        _text(close[0] - 16 * s - _tw(ft, 11.5 * s), hy + 9 * s, ft, 11.5 * s, C_FAINT)
    # the row of tiles, scrolling sideways
    gx0, gx1 = x + pad, x + w - pad
    g_bot, g_top = y + 14 * s, hy - 6 * s
    R["grid"] = (gx0, g_bot, gx1 - gx0, g_top - g_bot)
    tw_ = L["tile"] * s
    gap = 10 * s
    content = len(its) * (tw_ + gap) - gap
    view = gx1 - gx0
    G["scroll"] = max(0.0, min(G["scroll"], max(0.0, content - view)))
    tiles, need = {}, []
    vx, vy = gpu.state.viewport_get()[:2]  # scissor is in window pixels
    gpu.state.scissor_test_set(True)
    gpu.state.scissor_set(int(vx + gx0), int(vy + g_bot - 4 * s), int(view), int(g_top - g_bot + 8 * s))
    for i, it in enumerate(its):
        tx = gx0 + i * (tw_ + gap) - G["scroll"]
        if tx + tw_ < gx0 or tx > gx1:
            continue
        r = (tx, g_bot, tw_, tw_ + 34 * s)
        tiles[it["id"]] = (r, it)
        _draw_tile(it, r, s, need)
    gpu.state.scissor_test_set(False)
    # soft fades at the edges when there is more to scroll to
    for side, more in (("l", G["scroll"] > 1), ("r", G["scroll"] < content - view - 1)):
        if more:
            for k2 in range(10):
                a_ = 0.09 * (1 - k2 / 10)
                xx = gx0 + k2 * 2 * s if side == "l" else gx1 - (k2 + 1) * 2 * s
                _fill([(xx, g_bot), (xx + 2 * s, g_bot), (xx + 2 * s, g_top), (xx, g_top)], (0.075, 0.075, 0.078, a_ * 8))
    if need:
        thumbs.request(need)
    G["tiles"][area.as_pointer()] = tiles
    if not its:
        msg = "Nothing here yet." if G["filter"] == "all" else "Nothing in this filter yet."
        _text(gx0 + 4 * s, g_bot + tw_ / 2 + 10 * s, msg, 13 * s, C_DIM)
        _text(gx0 + 4 * s, g_bot + tw_ / 2 - 10 * s, "Ask your AI app to generate something, or use Generate in the ImagineArt sidebar.",
              12 * s, C_FAINT)
    if content > view:  # horizontal scrollbar
        bw = max(30 * s, view * view / content)
        pos = G["scroll"] / max(1.0, content - view)
        _rrect((gx0 + (view - bw) * pos, y + 5 * s, bw, 3 * s), 1.5 * s, (1, 1, 1, 0.18))


def _short(label):
    import re
    return re.sub(r"\s*\(ImagineArt[^)]*\)", "", label or "")


def _draw_tile(it, r, s, need):
    x, y, w, h = r
    img_r = (x, y + 34 * s, w, w)
    hov = G["hover"] == f"tile:{it['id']}"
    dragging = G["drag"] and G["drag"].get("item", {}).get("id") == it["id"] and G["drag"].get("moving")
    _rrect(img_r, 12 * s, C_TILE)
    if it["kind"] in ("running", "failed"):
        label = _short(it["label"])
        if it["kind"] == "running":
            pulse = 0.5 + 0.5 * math.sin(time.time() * 3)
            _rrect(img_r, 12 * s, (C_ACCENT[0], C_ACCENT[1], C_ACCENT[2], 0.06 + 0.06 * pulse))
            _spinner(x + w / 2, y + 34 * s + w / 2, 10 * s, s)
            secs = int(time.time() - it.get("created", time.time()))
            _text(x + 2 * s, y + 18 * s, _fit(label, 12 * s, w - 4 * s), 12 * s, C_TEXT)
            _text(x + 2 * s, y + 3 * s, _fit(f"{jobs.status_text(it['status'])}  {secs} s", 11 * s, w - 4 * s), 11 * s, C_ACCENT)
        else:
            _rrect(img_r, 12 * s, (0.85, 0.25, 0.25, 0.10), (0.85, 0.3, 0.3, 0.7) if hov else None, 2.0)
            _text(x + 10 * s, y + 34 * s + w - 24 * s, "Failed", 12 * s, (1.0, 0.45, 0.45, 1.0))
            words, line, yy = (it.get("error") or "").split(), "", y + 34 * s + w - 44 * s
            for wd in words:  # the reason, wrapped into the tile (4 lines)
                if _tw(line + " " + wd, 10.5 * s) > w - 20 * s and line:
                    _text(x + 10 * s, yy, line, 10.5 * s, C_DIM); yy -= 15 * s; line = wd
                    if yy < y + 34 * s + 30 * s:
                        line = ""; break
                else:
                    line = (line + " " + wd).strip()
            if line:
                _text(x + 10 * s, yy, _fit(line, 10.5 * s, w - 20 * s), 10.5 * s, C_DIM)
            _text(x + 10 * s, y + 34 * s + 9 * s, "Right-click: Retry", 10.5 * s, C_ACCENT)
            _text(x + 2 * s, y + 18 * s, _fit(label, 12 * s, w - 4 * s), 12 * s, C_TEXT)
            _text(x + 2 * s, y + 3 * s, "failed", 11 * s, C_FAINT)
        xr = (x + w - 24 * s, y + 34 * s + w - 24 * s, 18 * s, 18 * s)  # cancel / remove
        _rrect(xr, 9 * s, (0, 0, 0, 0.55) if G["hover"] != f"tilex:{it['id']}" else C_BTN)
        k = 4 * s
        cx, cy = xr[0] + xr[2] / 2, xr[1] + xr[3] / 2
        _line([(cx - k, cy - k), (cx + k, cy + k)], C_TEXT, 1.5)
        _line([(cx - k, cy + k), (cx + k, cy - k)], C_TEXT, 1.5)
        G["tilex"][it["id"]] = xr
        return
    png, raw = thumbs.paths(it)
    tex = _texture(raw) if os.path.isfile(raw) else None
    if tex is None:
        need.append(it)
        _icon(it["kind"], x + w / 2, y + 34 * s + w / 2, 16 * s, C_FAINT)
    else:
        _draw_image(tex, img_r, 12 * s, 0.35 if dragging else 1.0, cover=it["kind"] != "model")
    if hov:
        _rrect(img_r, 12 * s, None, C_ACCENT, 2.0)
    # kind badge
    lab = KIND_LABEL.get(it["kind"], "File")
    bw = _tw(lab, 10 * s) + 12 * s
    _rrect((x + 7 * s, y + 34 * s + w - 7 * s - 18 * s, bw, 18 * s), 9 * s, (0, 0, 0, 0.55))
    _text(x + 13 * s, y + 34 * s + w - 7 * s - 13 * s, lab, 10 * s, C_TEXT)
    _text(x + 2 * s, y + 18 * s, _fit(_short(it["label"]), 12 * s, w - 4 * s), 12 * s, C_TEXT)
    sub = "by agent" if it.get("origin") == "agent" else "by you"
    _text(x + 2 * s, y + 3 * s, sub, 11 * s, C_FAINT)


def _draw_ghost(d, region, s):
    mx, my = d["mouse"]
    it = d["item"]
    size = 76 * s
    r = (mx + 10 * s, my - size - 10 * s, size, size)
    _rrect(r, 12 * s, C_CARD, C_ACCENT, 2.0)
    png, raw = thumbs.paths(it)
    tex = _texture(raw) if os.path.isfile(raw) else None
    if tex:
        _draw_image(tex, (r[0] + 3 * s, r[1] + 3 * s, size - 6 * s, size - 6 * s), 10 * s, 0.92, cover=it["kind"] != "model")
    else:
        _icon(it["kind"], r[0] + size / 2, r[1] + size / 2, 16 * s, C_DIM)
    msg = d.get("target_text") or ""
    if msg:
        tw = _tw(msg, 12 * s) + 24 * s
        pr = (mx + 10 * s, my - size - 42 * s, tw, 26 * s)
        _rrect(pr, 13 * s, C_ACCENT if d.get("target_ok", True) else C_CARD, None)
        _text(pr[0] + 12 * s, pr[1] + 8 * s, msg, 12 * s, C_TEXT)


def draw_view():
    """POST_VIEW: outline the object a tile would land on."""
    d = G["drag"]
    ctx = bpy.context
    if not d or not d.get("moving") or not ctx.area or d.get("over") != ctx.area.as_pointer():
        return
    name = d.get("target_obj")
    ob = bpy.data.objects.get(name) if name else None
    if ob is None:
        return
    bb = [ob.matrix_world @ Vector(c) for c in ob.bound_box]
    edges = [(0, 1), (1, 2), (2, 3), (3, 0), (4, 5), (5, 6), (6, 7), (7, 4), (0, 4), (1, 5), (2, 6), (3, 7)]
    pts = []
    for a, b in edges:
        pts += [bb[a][:], bb[b][:]]
    gpu.state.blend_set('ALPHA')
    gpu.state.depth_test_set('NONE')
    sh = _shader('POLYLINE_UNIFORM_COLOR')
    sh.uniform_float("viewportSize", gpu.state.viewport_get()[2:])
    sh.uniform_float("lineWidth", 2.0)
    sh.uniform_float("color", C_ACCENT)
    batch_for_shader(sh, 'LINES', {"pos": pts}).draw(sh)
    gpu.state.blend_set('NONE')


# ---------------- hit testing ----------------
def hit(area, px, py):
    rects = G["rects"].get(area.as_pointer(), {})
    for name in ("pill", "close") + tuple(f"filter:{k}" for k, _ in FILTERS):
        if name in rects and _inside(rects[name], px, py):
            return name
    if "grid" in rects and _inside(rects["grid"], px, py):
        tiles = G["tiles"].get(area.as_pointer(), {})
        for jid, xr in list(G["tilex"].items()):
            if jid in tiles and _inside(xr, px, py):
                return f"tilex:{jid}"
        for jid, (r, it) in tiles.items():
            if _inside(r, px, py):
                return f"tile:{jid}"
        return "grid"
    if "drawer" in rects and _inside(rects["drawer"], px, py):
        return "drawer"
    return None


def tile_item(area, name):
    if not name or not name.startswith("tile:"):
        return None
    hit_ = G["tiles"].get(area.as_pointer(), {}).get(name[5:])
    return hit_[1] if hit_ and hit_[1]["kind"] not in ("running", "failed") else None


def any_tile(area, name):
    """The tile under the cursor, running and failed ones included (for the right-click menu)."""
    if not name or not name.startswith("tile"):
        return None
    hit_ = G["tiles"].get(area.as_pointer(), {}).get(name.split(":", 1)[1])
    return hit_[1] if hit_ else None


def redraw_all():
    wm = bpy.context.window_manager
    if not wm:
        return
    for win in wm.windows:
        for a in win.screen.areas:
            if a.type == 'VIEW_3D':
                a.tag_redraw()


# ---------------- placing (shared with the agent command) ----------------
def _camera_near(context, region, rv3d, mx, my, radius_px=36):
    """A camera drawn under the cursor (cameras have no surface for a ray to hit)."""
    best, bd = None, radius_px * _scale()
    for o in context.scene.objects:
        if o.type != 'CAMERA' or not o.visible_get():
            continue
        p = view3d_utils.location_3d_to_region_2d(region, rv3d, o.matrix_world.translation)
        if p is not None:
            dist = math.hypot(p.x - mx, p.y - my)
            if dist < bd:
                best, bd = o, dist
    return best


def _ray(context, region, rv3d, mx, my, cameras=False):
    cam = _camera_near(context, region, rv3d, mx, my) if cameras else None
    if cam is not None:
        return cam, cam.matrix_world.translation.copy(), Vector((0, 0, 1)), -1
    origin = view3d_utils.region_2d_to_origin_3d(region, rv3d, (mx, my))
    d = view3d_utils.region_2d_to_vector_3d(region, rv3d, (mx, my))
    dg = context.evaluated_depsgraph_get()
    ok, loc, nor, idx, ob, _m = context.scene.ray_cast(dg, origin, d)
    if ok:
        return ob, loc, nor, idx
    if abs(d.z) > 1e-6:
        t = -origin.z / d.z
        if t > 0:
            return None, origin + d * t, Vector((0, 0, 1)), -1
    return None, origin + d * 10.0, Vector((0, 0, 1)), -1


def describe(item, ob):
    k = item["kind"]
    if k == "audio":
        return f"Add to the timeline at frame {bpy.context.scene.frame_current}", True
    if k == "environment":
        return "Set as world", True
    if k in ("image", "video") and ob is not None and ob.type == 'MESH':
        return f"Texture {ob.name}", True
    if k in ("image", "video") and ob is not None and ob.type == 'CAMERA':
        return f"Reference on camera {ob.name}", True
    if ob is not None:
        return f"Place on {ob.name}", True
    return "Place on the floor", True


def _apply_texture(ob, path, movie, slot_index=None, label=""):
    img = paths.load_image(path)
    mat = bpy.data.materials.new(f"ImagineArt {label or os.path.basename(path)}"[:63])
    mat.use_nodes = True
    nt = mat.node_tree
    bsdf = next((n for n in nt.nodes if n.type == 'BSDF_PRINCIPLED'), None)
    tex = nt.nodes.new("ShaderNodeTexImage")
    tex.image = img
    tex.location = (-420, 260)
    if movie:
        img.source = 'MOVIE'
        tex.image_user.frame_duration = max(1, img.frame_duration)
        tex.image_user.use_auto_refresh = True
        tex.image_user.use_cyclic = True
    if not ob.data.uv_layers:
        coord = nt.nodes.new("ShaderNodeTexCoord")
        coord.location = (-640, 260)
        tex.projection = 'BOX'
        tex.projection_blend = 0.2
        nt.links.new(coord.outputs["Generated"], tex.inputs["Vector"])
    if bsdf:
        nt.links.new(tex.outputs["Color"], bsdf.inputs["Base Color"])
    slots = ob.material_slots
    if not slots:
        ob.data.materials.append(mat)
    else:
        i = slot_index if slot_index is not None and 0 <= slot_index < len(slots) else 0
        slots[i].material = mat
    return mat.name


def _move_to(names, loc):
    objs = [bpy.data.objects[n] for n in names if n in bpy.data.objects]
    if not objs:
        return
    bpy.context.view_layer.update()
    b = jobs._world_bounds(objs)
    if b is None:
        return
    lo, hi = b
    shift = Vector(((loc.x - (lo.x + hi.x) / 2), (loc.y - (lo.y + hi.y) / 2), loc.z - lo.z))
    for o in objs:
        if o.parent not in objs:
            o.location += shift


def _camera_reference(cam, path, movie):
    """An image or video as the camera's background reference (seen through that camera)."""
    d = cam.data
    d.show_background_images = True
    bg = d.background_images.new()
    if movie:
        clip = paths.load_clip(path)
        bg.source, bg.clip = 'MOVIE_CLIP', clip
    else:
        bg.image = paths.load_image(path)
    bg.alpha = 0.5
    return len(d.background_images) - 1


def _face(objs, toward):
    """Stand planes upright, turned toward a point (the camera or the viewer)."""
    for n in objs:
        o = bpy.data.objects.get(n)
        if o is None or o.parent is not None:
            continue
        d = Vector(toward) - o.matrix_world.translation
        o.rotation_euler = (math.pi / 2, 0.0, math.atan2(d.x, -d.y))


def _yaw(objs, deg):
    import math
    for n in objs:
        o = bpy.data.objects.get(n)
        if o is not None and (o.parent is None or o.parent.name not in objs):
            if o.rotation_mode in {'QUATERNION', 'AXIS_ANGLE'}:  # glTF imports use quaternions
                o.rotation_mode = 'XYZ'
            o.rotation_euler.z += math.radians(deg)
            o.location = Matrix.Rotation(math.radians(deg), 4, 'Z') @ o.location


def _set_size(objs, size):
    """Scale uniformly so the longest side is `size` metres (a 4.7 m car, a 12 m tree)."""
    roots = [bpy.data.objects[n] for n in objs if n in bpy.data.objects and bpy.data.objects[n].parent is None]
    bpy.context.view_layer.update()
    b = jobs._world_bounds([bpy.data.objects[n] for n in objs if n in bpy.data.objects])
    if not b:
        return None
    longest = max(b[1].x - b[0].x, b[1].y - b[0].y, b[1].z - b[0].z)
    if longest < 1e-6:
        return None
    k = float(size) / longest
    for o in roots:
        o.scale *= k
        o.location *= k
    return round(k, 4)


def _ground_point(loc, objs):
    """The surface under `loc` (ignoring the new objects): where a model should stand."""
    sc = bpy.context.scene
    dg = bpy.context.evaluated_depsgraph_get()
    skip = set(objs)
    origin = Vector((loc.x, loc.y, loc.z + 50.0))
    for _ in range(8):
        hit, p, _n, _i, ob, _m = sc.ray_cast(dg, origin, Vector((0, 0, -1)), distance=500.0)
        if not hit:
            return loc
        if ob.name not in skip and not ob.name.startswith("ImagineArt cutout"):
            return Vector((loc.x, loc.y, p.z))
        origin = p + Vector((0, 0, -0.001))
    return loc


def _set_height(objs, height):
    """Scale the new objects uniformly so they stand `height` metres tall (generated models arrive about 1 m)."""
    roots = [bpy.data.objects[n] for n in objs if n in bpy.data.objects and bpy.data.objects[n].parent is None]
    bpy.context.view_layer.update()
    b = jobs._world_bounds([bpy.data.objects[n] for n in objs if n in bpy.data.objects])
    if not b or b[1].z - b[0].z < 1e-6:
        return None
    k = float(height) / (b[1].z - b[0].z)
    for o in roots:
        o.scale *= k
        o.location *= k  # scale about the origin; _move_to puts it back on its spot
    return round(k, 4)


def place(item, target=None, location=None, face_index=-1, height=None, toward=None, size=None, yaw_deg=None,
          name=None, ground=True):
    """Bring a gallery item into the scene. target: object name or None; location: world point or None (beside the
    scene); height: metres tall for models and planes; toward: point planes turn to face (default: the scene camera).
    Models also take size (metres along their longest side), yaw_deg (turn about Z), name, and ground (stand on the
    surface below the location, default true).
    Returns a short result dict. One undo step."""
    k, mode, f = item["kind"], item["mode"], item["file"]
    ob = bpy.data.objects.get(target) if target else None
    if target and ob is None:
        raise KeyError(f"no object named {target!r}")
    from . import safety
    safety.checkpoint(f"Before ImagineArt place {item['label']}")
    if k == "audio":
        from . import scene_kit
        return scene_kit.add_sound(f, None, item["label"])
    if k == "environment":
        return {"did": "world", "made": jobs._set_world_hdri(f)}
    if mode in ("material", "backdrop", "cutout"):
        return _place_piece(item, ob, location, height)
    if k in ("image", "video") and ob is not None and ob.type == 'CAMERA':
        return {"did": "camera_reference", "camera": ob.name, "slot": _camera_reference(ob, f, k == "video")}
    if k in ("image", "video") and ob is not None and ob.type == 'MESH':
        slot = None
        if face_index >= 0 and face_index < len(ob.data.polygons):
            slot = ob.data.polygons[face_index].material_index
        return {"did": "texture", "object": ob.name, "material": _apply_texture(ob, f, k == "video", slot, item["label"])}
    names = jobs.import_media([f], mode, item["label"], item["id"][-6:], place=location is None and ob is None)
    objs = [n for n in names if ":" not in n]
    if location is None and ob is not None:
        bpy.context.view_layer.update()
        b = jobs._world_bounds([ob])
        location = Vector((((b[0].x + b[1].x) / 2), (b[0].y + b[1].y) / 2, b[1].z)) if b else ob.location
    if k in ("image", "video") and location is not None:
        cam = bpy.context.scene.camera
        _face(objs, toward if toward is not None else (cam.matrix_world.translation if cam else Vector((0, -10, 1.6))))
    if yaw_deg and k == "model":
        _yaw(objs, float(yaw_deg))
    scaled = _set_size(objs, size) if size and k == "model" else (_set_height(objs, height) if height else None)
    if location is not None:
        loc = Vector(location)
        if ground and k == "model":
            loc = _ground_point(loc, objs)
        _move_to(objs, loc)
    if name and k == "model" and objs:
        roots = [n for n in objs if bpy.data.objects[n].parent is None or bpy.data.objects[n].parent.name not in objs]
        if len(roots) == 1:
            bpy.data.objects[roots[0]].name = name
            objs = [bpy.data.objects[name].name if n == roots[0] else n for n in objs]
    elif scaled:
        jobs.place_beside_scene(objs)
    for o in bpy.context.selected_objects:
        o.select_set(False)
    for n in objs:
        bpy.data.objects[n].select_set(True)
    if objs:
        bpy.context.view_layer.objects.active = bpy.data.objects[objs[0]]
    return {"did": "placed", "objects": objs, **({"scale": scaled} if scaled else {})}


def _place_piece(item, ob, location, height):
    """Material, backdrop and cutout results do the same thing from the gallery as when they were made:
    a tiling material on the mesh, a plate filling the camera view, a card standing up and facing the camera."""
    from . import scene_kit
    mode, f, label = item["mode"], item["file"], item["label"]
    made = dict((jobs.jobs.get(item["id"]) or {}).get("place") or {})
    if mode == "material":
        if ob is not None and ob.type == 'MESH':
            targets = [ob.name]
        else:
            targets = [o.name for o in bpy.context.selected_objects if o.type == 'MESH']
        if not targets:
            raise ValueError("drop it on a mesh, or select meshes and choose Add to the scene")
        return scene_kit.build("material", f, {"targets": targets, "tile": made.get("tile") or 1.0}, label)
    if mode == "backdrop":
        cam = ob if ob is not None and ob.type == 'CAMERA' else bpy.context.scene.camera
        if cam is None:
            raise ValueError("a backdrop needs a scene camera")
        return scene_kit.build("backdrop", f, {"camera": cam.name, "distance": made.get("distance")}, label)
    if location is None and ob is not None:  # cutout dropped on an object: stand on top of it
        bpy.context.view_layer.update()
        b = jobs._world_bounds([ob])
        location = [(b[0].x + b[1].x) / 2, (b[0].y + b[1].y) / 2, b[1].z] if b else list(ob.location)
    if location is None:
        location = list(bpy.context.scene.cursor.location)
    return scene_kit.build("cutout", f, {"location": list(location), "height": height or made.get("height") or 1.7}, label)


def find_item(item_id):
    return next((i for i in jobs.gallery_items() if i["id"] == item_id), None)


# ---------------- interaction ----------------
def _region(area):
    return next(r for r in area.regions if r.type == 'WINDOW')


def area_at(window, x, y):
    for a in window.screen.areas:
        if a.x <= x < a.x + a.width and a.y <= y < a.y + a.height:
            return a
    return None


def _find_area(ptr):
    for w in bpy.context.window_manager.windows:
        for a in w.screen.areas:
            if a.as_pointer() == ptr:
                return w, a
    return None, None


def describe_area(item, area):
    """What a drop on another editor would do (and whether it can)."""
    k, t = item["kind"], area.type
    if t == 'NODE_EDITOR':
        tree = area.spaces[0].edit_tree
        if tree is None:
            return "Open a node tree first", False
        if k in ("image", "video", "environment"):
            kind = {"ShaderNodeTree": "Image Texture node", "CompositorNodeTree": "Image node",
                    "GeometryNodeTree": "Image input node"}.get(tree.bl_idname)
            if tree.bl_idname == "ShaderNodeTree" and (k == "environment" or getattr(area.spaces[0], "shader_type", "") == 'WORLD'):
                kind = "Environment Texture node"
            return (f"Add {kind}", True) if kind else ("This node editor takes no images", False)
        return "Models go in the 3D view", False
    if t == 'IMAGE_EDITOR':
        return ("Show in the Image Editor", True) if k in ("image", "video", "environment") else ("Not an image", False)
    if t == 'SEQUENCE_EDITOR':
        return ("Add as a strip here", True) if k in ("image", "video", "audio") else ("Only images, videos and sound", False)
    if t == 'OUTLINER':
        return "Add to the scene", True
    return "Drop it on the 3D view or an editor", False


def _node_drop(area, region, item, wx, wy):
    sp = area.spaces[0]
    tree = sp.edit_tree
    k, f = item["kind"], item["file"]
    vx, vy = region.view2d.region_to_view(wx - region.x, wy - region.y)
    ui = bpy.context.preferences.system.ui_scale
    img = paths.load_image(f)
    if k == "video":
        img.source = 'MOVIE'
    if tree.bl_idname == "ShaderNodeTree":
        env = k == "environment" or getattr(sp, "shader_type", "") == 'WORLD'
        node = tree.nodes.new("ShaderNodeTexEnvironment" if env else "ShaderNodeTexImage")
        node.image = img
        if k == "video":
            node.image_user.frame_duration = max(1, img.frame_duration)
            node.image_user.use_auto_refresh = True
    elif tree.bl_idname == "CompositorNodeTree":
        node = tree.nodes.new("CompositorNodeImage")
        node.image = img
    elif tree.bl_idname == "GeometryNodeTree":
        node = tree.nodes.new("GeometryNodeInputImage")
        node.image = img
    else:
        raise TypeError("this node editor takes no images")
    node.location = (vx / ui, vy / ui)
    for n in tree.nodes:
        n.select = False
    node.select = True
    tree.nodes.active = node
    return {"did": "node", "tree": tree.name, "node": node.name, "image": img.name}


def _sequencer_drop(area, region, item, wx, wy):
    sc = bpy.context.scene
    frame, channel = region.view2d.region_to_view(wx - region.x, wy - region.y)
    ed = sc.sequence_editor_create()
    strips = ed.strips if hasattr(ed, "strips") else ed.sequences  # B-21
    ch, fr = max(1, int(channel)), int(round(frame))
    if item["kind"] == "video":
        st = strips.new_movie(item["label"][:60], item["file"], ch, fr)
    elif item["kind"] == "audio":
        st = strips.new_sound(item["label"][:60], item["file"], ch, fr)
    else:
        st = strips.new_image(item["label"][:60], item["file"], ch, fr)
    paths.relink_strip(st)
    return {"did": "strip", "strip": st.name, "channel": st.channel, "frame": st.frame_start}


def _finish_in(area_ptr, item, wx, wy):
    """Drop on whatever editor is under the cursor (runs from a timer after the release)."""
    win, area = _find_area(area_ptr)
    if area is None:
        return None
    if area.type == 'VIEW_3D':
        reg = _region(area)
        return _finish(area_ptr, item, "drop", wx - reg.x, wy - reg.y)
    region = _region(area)
    try:
        from . import safety
        with bpy.context.temp_override(window=win, area=area, region=region):
            safety.checkpoint(f"Before ImagineArt {item['label']}")
            if area.type == 'NODE_EDITOR':
                r = _node_drop(area, region, item, wx, wy)
            elif area.type == 'IMAGE_EDITOR':
                img = paths.load_image(item["file"])
                if item["kind"] == "video":
                    img.source = 'MOVIE'
                area.spaces[0].image = img
                r = {"did": "image_editor", "image": img.name}
            elif area.type == 'SEQUENCE_EDITOR':
                r = _sequencer_drop(area, region, item, wx, wy)
            elif area.type == 'OUTLINER':
                r = place(item)
            else:
                return None
            safety.checkpoint(f"ImagineArt: {item['label']}")
        safety.log("gallery", "edit", True, f"{item['label']}: {r['did']}", "user")
        link.event("placed", item=item["id"], label=item["label"], by="user", **r)
        flash({"node": "Node added", "image_editor": "Shown in the Image Editor", "strip": "Strip added"}.get(r["did"], "Added to the scene"))
    except Exception as e:
        flash(f"Could not drop it there: {e}"[:90])
    redraw_any()
    return None


def redraw_any():
    wm = bpy.context.window_manager
    if not wm:
        return
    for win in wm.windows:
        for a in win.screen.areas:
            a.tag_redraw()


def draw_other():
    """POST_PIXEL in non-3D editors: the dragged tile follows the cursor there too."""
    d = G["drag"]
    ctx = bpy.context
    if not d or not d.get("moving") or ctx.area is None or d.get("over") != ctx.area.as_pointer() or ctx.region is None:
        return
    wx, wy = d["win"]
    gpu.state.blend_set('ALPHA')
    _draw_ghost({**d, "mouse": (wx - ctx.region.x, wy - ctx.region.y)}, ctx.region, _scale())
    gpu.state.blend_set('NONE')


def _finish(area_ptr, item, mode, mx, my):
    """Runs from a timer after the press ends (scene changes are safe there)."""
    area = next((a for w in bpy.context.window_manager.windows for a in w.screen.areas if a.as_pointer() == area_ptr), None)
    if area is None:
        return None
    region = _region(area)
    win = next(w for w in bpy.context.window_manager.windows if area in w.screen.areas[:])
    try:
        with bpy.context.temp_override(window=win, area=area, region=region):
            if mode == "drop":
                rv3d = area.spaces[0].region_3d
                ob, loc, nor, idx = _ray(bpy.context, region, rv3d, mx, my, cameras=item["kind"] in ("image", "video"))
                eye = rv3d.view_matrix.inverted().translation
                r = place(item, ob.name if ob else None, loc, idx, toward=eye)
            else:
                r = place(item, None, None, -1)
            from . import safety
            safety.checkpoint(f"ImagineArt: {item['label']}")
        from . import safety
        safety.log("gallery", "edit", True, f"{item['label']}: {r['did']}", "user")
        link.event("placed", item=item["id"], label=item["label"], by="user", **r)
        flash({"world": "World set", "texture": f"Textured {r.get('object', '')}",
               "material": f"Material on {', '.join(r.get('objects', []))[:40]}", "backdrop": "Backdrop behind the camera view",
               "cutout": "Cutout card added"}.get(r["did"], "Added to the scene"))
    except Exception as e:
        flash(f"Could not place it: {e}"[:90])
    redraw_all()
    return None


class IAB_OT_gallery_scroll(bpy.types.Operator):
    bl_idname = "iab.gallery_scroll"
    bl_label = "Scroll generations"
    bl_options = {'INTERNAL'}
    delta: bpy.props.FloatProperty(default=0.0)

    def invoke(self, context, event):
        if event.type == 'TRACKPADPAN':  # sideways or up/down swipes both move the strip
            dx, dy = event.mouse_x - event.mouse_prev_x, event.mouse_y - event.mouse_prev_y
            G["scroll"] = max(0.0, G["scroll"] - (dx if abs(dx) >= abs(dy) else -dy) * 1.5)
        else:
            G["scroll"] = max(0.0, G["scroll"] + self.delta * (TILE + 10) * _scale())
        redraw_all()
        return {'FINISHED'}


USE_AS_INPUT = {  # what an image result can feed (user-started, so no approval prompt; the click is the approval)
    "image": ["ia.model3d", "ia.video", "ia.image", "ia.cutout_image", "ia.texture",
              "ia.enhance", "ia.remove_bg"],
}


def _job(item_id):
    return jobs.jobs.get(item_id) or {}


class IAB_OT_gallery_action(bpy.types.Operator):
    """Add this generation to the scene, use it as the input of a new one, or manage it"""
    bl_idname = "iab.gallery_action"
    bl_label = "Generation action"
    bl_options = {'REGISTER', 'UNDO', 'INTERNAL'}
    action: bpy.props.StringProperty()
    item: bpy.props.StringProperty()
    feature: bpy.props.StringProperty(default="")

    def execute(self, context):
        from . import catalog, platform_util, safety
        j = _job(self.item)
        if self.action in ("retry", "cancel", "copy_error", "dismiss"):  # running / failed tiles
            try:
                if self.action == "retry":
                    jobs.retry(self.item)
                    safety.log("generate", "spend", True, f"retry {j.get('label', '')}"[:120], "user")
                    flash(f"{_short(j.get('label', 'Generation'))} started again")
                elif self.action == "cancel":
                    flash("Cancelling..." if jobs.cancel(self.item) else "Too late to cancel: it is downloading")
                elif self.action == "copy_error":
                    context.window_manager.clipboard = j.get("error") or ""
                    flash("Error copied")
                else:
                    j["dismissed"] = True
                    jobs._save_history()
            except Exception as e:
                self.report({'WARNING'}, f"ImagineArt: {e}")
                return {'CANCELLED'}
            redraw_all()
            return {'FINISHED'}
        it = find_item(self.item)
        if it is None:
            self.report({'WARNING'}, "That result is gone")
            return {'CANCELLED'}
        try:
            if self.action == "add":
                r = place(it)
                flash("Added to the scene")
            elif self.action == "input":
                f = catalog.get(self.feature)
                prompt = j.get("prompt", "") if f["inputs"].get("prompt_required") or f["inputs"].get("prompt") else ""
                if f["inputs"].get("prompt_required") and not prompt:
                    raise ValueError(f"{f['label']} needs a prompt; this result has none")
                jobs.start(self.feature, prompt, [it["file"]], None, None, origin="user")
                safety.log("generate", "spend", True, f"{f['label']} from {it['label']}", "user")
                flash(f"{f['label']} started")
            elif self.action == "again":
                sizes = {k: v for k, v in (j.get("place") or {}).items() if k in ("tile", "height", "distance")}
                jobs.start(j["feature"], j.get("prompt", ""), [], None, j.get("params") or None, origin="user",
                           place=sizes or None)
                flash(f"{j.get('label', 'Generation')} started again")
            elif self.action == "copy_prompt":
                context.window_manager.clipboard = j.get("prompt", "")
                flash("Prompt copied")
            elif self.action == "reveal":
                platform_util.reveal(it["file"])
            elif self.action == "hide":
                j["hidden"] = True
                jobs._save_history()
                flash("Removed from the gallery (the file is kept)")
        except Exception as e:
            self.report({'WARNING'}, f"ImagineArt: {e}")
            return {'CANCELLED'}
        redraw_all()
        return {'FINISHED'}


class IAB_OT_gallery_menu(bpy.types.Operator):
    """Right-click a generation for more"""
    bl_idname = "iab.gallery_menu"
    bl_label = "Generation"
    bl_options = {'INTERNAL'}

    def invoke(self, context, event):
        it = any_tile(context.area, G["hover"]) if context.area else None
        if it is None:
            return {'PASS_THROUGH'}
        j = _job(it["id"])
        from . import catalog
        if it["kind"] in ("running", "failed"):
            def draw_job(menu, ctx):
                lay = menu.layout
                if it["kind"] == "running":
                    o = lay.operator("iab.gallery_action", text="Cancel", icon='X')
                    o.action, o.item = "cancel", it["id"]
                    return
                o = lay.operator("iab.gallery_action", text="Retry (paid)", icon='FILE_REFRESH')
                o.action, o.item = "retry", it["id"]
                o = lay.operator("iab.gallery_action", text="Copy the error", icon='COPYDOWN')
                o.action, o.item = "copy_error", it["id"]
                o = lay.operator("iab.gallery_action", text="Remove", icon='X')
                o.action, o.item = "dismiss", it["id"]
            title = f"Failed: {_short(it['label'])}" if it["kind"] == "failed" else _short(it["label"])
            context.window_manager.popup_menu(draw_job, title=title[:48], icon='ERROR' if it["kind"] == "failed" else 'SORTTIME')
            return {'FINISHED'}

        def draw(menu, ctx):
            lay = menu.layout
            op = lay.operator("iab.gallery_action", text="Add to the scene", icon='ADD')
            op.action, op.item = "add", it["id"]
            feats = [f for f in USE_AS_INPUT.get(it["kind"], []) if f in {x["id"] for x in catalog.features()}]
            if feats:
                lay.separator()
                lay.label(text="Use as input (paid)")
                for fid in feats:
                    f = catalog.get(fid)
                    o = lay.operator("iab.gallery_action", text=f["label"], icon='SHADERFX')
                    o.action, o.item, o.feature = "input", it["id"], fid
            if j.get("feature") and not j.get("inputs"):
                o = lay.operator("iab.gallery_action", text="Generate again (paid)", icon='FILE_REFRESH')
                o.action, o.item = "again", it["id"]
            lay.separator()
            if j.get("prompt"):
                o = lay.operator("iab.gallery_action", text="Copy prompt", icon='COPYDOWN')
                o.action, o.item = "copy_prompt", it["id"]
            o = lay.operator("iab.gallery_action", text="Show the file", icon='FILEBROWSER')
            o.action, o.item = "reveal", it["id"]
            o = lay.operator("iab.gallery_action", text="Remove from the gallery", icon='X')
            o.action, o.item = "hide", it["id"]
        context.window_manager.popup_menu(draw, title=it["label"][:48], icon='IMAGE_DATA')
        return {'FINISHED'}


class IAB_OT_gallery_toggle(bpy.types.Operator):
    """Open or close the generations gallery in the 3D viewport"""
    bl_idname = "iab.gallery_toggle"
    bl_label = "Generations gallery"

    def execute(self, context):
        G["open"] = not G["open"]
        if G["open"]:
            thumbs.request(jobs.gallery_items())
        redraw_all()
        return {'FINISHED'}


class IAB_GT_gallery_hit(bpy.types.Gizmo):
    """Invisible gizmo over the drawn gallery: hover, clicks and drags (the gizmo's own modal, B-19)."""
    bl_idname = "IAB_GT_gallery_hit"

    def draw(self, context):
        pass

    def test_select(self, context, location):
        if not _enabled() or context.area is None:
            return -1
        name = hit(context.area, location[0], location[1])
        if name != G["hover"]:
            G["hover"] = name
            context.area.tag_redraw()
        return 0 if name else -1

    def invoke(self, context, event):
        area = context.area
        region = _region(area)
        px, py = event.mouse_x - region.x, event.mouse_y - region.y
        name = hit(area, px, py)
        self.area, self.region, self.rv3d = area, region, area.spaces[0].region_3d
        self.start, self.scroll0 = (px, py), G["scroll"]
        self.item, self.action = tile_item(area, name), None
        if name == "pill":
            self.action = "toggle"
        elif name == "close":
            self.action = "close"
        elif name and name.startswith("filter:"):
            self.action = name
        elif name and name.startswith("tilex:"):
            self.action = name
        G["drag"] = {"item": self.item or {}, "moving": False, "mouse": (px, py), "area": area.as_pointer()}
        return {'RUNNING_MODAL'}

    def modal(self, context, event, tweak):
        d = G["drag"]
        if d is None:
            return {'CANCELLED'}
        if event.type == 'ESC':
            return {'CANCELLED'}
        px, py = event.mouse_x - self.region.x, event.mouse_y - self.region.y
        d["mouse"] = (px, py)
        moved = math.hypot(px - self.start[0], py - self.start[1]) > 6 * _scale()
        if self.item is None:
            if moved and self.action is None:  # dragging the strip background scrolls it sideways
                G["scroll"] = max(0.0, self.scroll0 - (px - self.start[0]))
        else:
            d["moving"] = d["moving"] or moved
            if d["moving"]:
                d["win"] = (event.mouse_x, event.mouse_y)
                over = area_at(context.window, event.mouse_x, event.mouse_y)
                d["over"] = over.as_pointer() if over else None
                d["target_obj"] = None
                if over is None:
                    d["target_text"], d["target_ok"] = "Release over an editor", False
                elif over.type == 'VIEW_3D':
                    reg = _region(over)
                    rx, ry = event.mouse_x - reg.x, event.mouse_y - reg.y
                    if over == self.area and hit(self.area, rx, ry) is not None:
                        d["target_text"], d["target_ok"] = "Release outside the gallery", False
                    else:
                        ob, loc, nor, idx = _ray(context, reg, over.spaces[0].region_3d, rx, ry,
                                                 cameras=self.item["kind"] in ("image", "video"))
                        d["target_obj"] = ob.name if ob else None
                        d["target_text"], d["target_ok"] = describe(self.item, ob)
                else:
                    d["target_text"], d["target_ok"] = describe_area(self.item, over)
        redraw_any()
        return {'RUNNING_MODAL'}

    def exit(self, context, cancel):
        d, G["drag"] = G["drag"], None
        redraw_all()
        if cancel or d is None:
            return
        px, py = d["mouse"]
        if self.action == "toggle":
            G["open"] = not G["open"]
            if G["open"]:
                thumbs.request(jobs.gallery_items())
        elif self.action == "close":
            G["open"] = False
        elif self.action and self.action.startswith("filter:"):
            G["filter"], G["scroll"] = self.action[7:], 0.0
        elif self.action and self.action.startswith("tilex:"):
            jid = self.action[6:]
            j = jobs.jobs.get(jid) or {}
            if j.get("status") in ("failed", "import failed"):
                j["dismissed"] = True
                jobs._save_history()
                flash("Removed")
            elif jobs.cancel(jid):
                flash("Cancelling...")
            else:
                flash("Too late to cancel: it is downloading")
        elif self.item is not None:
            ap, item = self.area.as_pointer(), self.item
            if d["moving"] and d.get("target_ok") and d.get("over"):
                over, (wx, wy) = d["over"], d["win"]
                bpy.app.timers.register(lambda: _finish_in(over, item, wx, wy), first_interval=0.01)
            else:
                last, t = G["last_click"]
                G["last_click"] = (item["id"], time.time())
                if last == item["id"] and time.time() - t < 0.45:
                    G["last_click"] = (None, 0.0)
                    bpy.app.timers.register(lambda: _finish(ap, item, "add", 0, 0), first_interval=0.01)
                else:
                    flash("Drag it into the scene, or double-click to add it")


class IAB_GGT_gallery(bpy.types.GizmoGroup):
    bl_idname = "IAB_GGT_gallery"
    bl_label = "ImagineArt generations"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'WINDOW'
    bl_options = {'PERSISTENT', 'SHOW_MODAL_ALL'}

    @classmethod
    def poll(cls, context):
        return _enabled()

    @classmethod
    def setup_keymap(cls, keyconfig):
        # Add-on gizmos fall back to an empty keymap (B-14): wire the press and the wheel ourselves.
        km = keyconfig.keymaps.new(name="ImagineArt Generations", space_type='EMPTY', region_type='WINDOW')
        km.keymap_items.new("gizmogroup.gizmo_tweak", 'LEFTMOUSE', 'PRESS', any=True)
        km.keymap_items.new("iab.gallery_scroll", 'WHEELUPMOUSE', 'PRESS').properties.delta = -1.0
        km.keymap_items.new("iab.gallery_scroll", 'WHEELDOWNMOUSE', 'PRESS').properties.delta = 1.0
        km.keymap_items.new("iab.gallery_scroll", 'TRACKPADPAN', 'ANY')
        km.keymap_items.new("iab.gallery_menu", 'RIGHTMOUSE', 'PRESS')
        return km

    def setup(self, context):
        self.gizmos.new(IAB_GT_gallery_hit.bl_idname)


def _tick():
    """Keep spinners moving and pick up new previews while the gallery is visible."""
    if G["open"] or any(j.get("status") not in ("done", "failed", "import failed", "cancelled") for j in jobs.jobs.values()):
        redraw_all()
    return 0.25


def _menu(self, context):
    self.layout.operator("iab.gallery_toggle", text="ImagineArt Generations")


CLASSES = (IAB_OT_gallery_action, IAB_OT_gallery_menu, IAB_OT_gallery_scroll, IAB_OT_gallery_toggle, IAB_GT_gallery_hit, IAB_GGT_gallery)


def register():
    for c in CLASSES:
        bpy.utils.register_class(c)
    _handles.append((bpy.types.SpaceView3D.draw_handler_add(draw, (), 'WINDOW', 'POST_PIXEL'), 'WINDOW'))
    _handles.append((bpy.types.SpaceView3D.draw_handler_add(draw_view, (), 'WINDOW', 'POST_VIEW'), 'WINDOW'))
    for sp in (bpy.types.SpaceNodeEditor, bpy.types.SpaceImageEditor, bpy.types.SpaceSequenceEditor, bpy.types.SpaceOutliner):
        _other.append((sp, sp.draw_handler_add(draw_other, (), 'WINDOW', 'POST_PIXEL')))
    bpy.types.VIEW3D_MT_view.append(_menu)
    if not bpy.app.background:
        bpy.app.timers.register(_tick, first_interval=0.5, persistent=True)


def unregister():
    if bpy.app.timers.is_registered(_tick):
        bpy.app.timers.unregister(_tick)
    bpy.types.VIEW3D_MT_view.remove(_menu)
    while _handles:
        h, rt = _handles.pop()
        bpy.types.SpaceView3D.draw_handler_remove(h, rt)
    while _other:
        sp, h = _other.pop()
        sp.draw_handler_remove(h, 'WINDOW')
    for c in reversed(CLASSES):
        bpy.utils.unregister_class(c)
    _tex.clear()
