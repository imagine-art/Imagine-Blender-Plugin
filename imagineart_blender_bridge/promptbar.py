# SPDX-License-Identifier: GPL-3.0-or-later
"""The ImagineArt prompt box in the 3D viewport.

Shapes (styled after ImagineArt's web prompt box: dark pill, + on the left, mic and send on the right):
- collapsed: the pill with "Describe what you'd want to generate";
- expanded (click it): a card with mode tabs (Agent, Image, Video, 3D, Environment, Tools), the prompt, and a chip
  row (attachment, model, aspect, duration) with the cost and the send button; "What will you create today?" above
  it when there is no conversation yet. Click outside or press Esc to collapse.
- a status capsule at the top while generations run, and the conversation panel at the bottom right (opens from a
  bubble; the agent keeps working while it is closed). Approvals show as a card above the box.

Agent mode sends to the chat agent (which can generate); the other modes generate directly with the chosen model.

Mechanics: drawn with gpu + blf in a POST_PIXEL handler (no extra libraries). Clicks reach it through an invisible
gizmo (test_select), and a modal runs only while the box is open, so Blender's autosave is never blocked. While open,
the box takes text keys and Cmd/Ctrl+V; navigation and other shortcuts still reach Blender.
"""
import math
import time

import blf
import bpy
import gpu
from gpu_extras.batch import batch_for_shader

from . import agent, catalog, jobs, link, safety

PLACEHOLDER = "Describe what you'd want to generate"
HEADING = "What will you create today?"
MODES = [("agent", "Agent"), ("image", "Image"), ("video", "Video"), ("model3d", "3D"), ("environment", "Environment"),
         ("tools", "Tools")]
ATTACH = [("viewport", "Viewport"), ("camera", "Camera view"), ("selection", "Selected mesh"), ("", "None")]
bar = {"text": "", "focus": False, "mode": "agent", "attach": "", "feature": {}, "opts": {}, "popup": None,
       "rects": {}, "t0": time.time(), "chat_open": False, "flash": ("", 0.0)}
_handle = [None]

# palette
C_CARD = (0.075, 0.075, 0.078, 0.97)
C_EDGE = (1, 1, 1, 0.09)
C_EDGE_HI = (1, 1, 1, 0.18)
C_BTN = (1, 1, 1, 0.07)
C_BTN_HI = (1, 1, 1, 0.14)
C_TAB_ON = (1, 1, 1, 0.12)
C_TEXT = (0.96, 0.96, 0.96, 1.0)
C_DIM = (0.56, 0.56, 0.58, 1.0)
C_FAINT = (0.40, 0.40, 0.42, 1.0)
C_ACCENT = (0.62, 0.42, 1.0, 1.0)   # ImagineArt violet
C_ACCENT_BG = (0.62, 0.42, 1.0, 0.18)
C_WHITE = (0.96, 0.96, 0.96, 1.0)
C_INK = (0.05, 0.05, 0.06, 1.0)


def _enabled():
    return bool(getattr(link.prefs(), "show_prompt_bar", True))


def _scale():
    return bpy.context.preferences.system.ui_scale


# ---------------- primitives ----------------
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
    gpu.state.blend_set('ALPHA')  # blf.draw turns blending off after each label (B-15)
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


def _circle(cx, cy, r, fill=None, edge=None, width=1.0, seg=36):
    pts = [(cx + r * math.cos(2 * math.pi * i / seg), cy + r * math.sin(2 * math.pi * i / seg)) for i in range(seg)]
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


def _wrap(s, size, width):
    out = []
    for para in str(s).splitlines() or [""]:
        line = ""
        for word in para.split(" "):
            t = (line + " " + word).strip()
            if _tw(t, size) <= width or not line:
                line = t
            else:
                out.append(line)
                line = word
        out.append(line)
    return out


def _inside(r, px, py):
    x, y, w, h = r
    return x <= px <= x + w and y <= py <= y + h


# ---------------- icons ----------------
def _icon_plus(cx, cy, k, col, s):
    _line([(cx - k, cy), (cx + k, cy)], col, 1.6 * s)
    _line([(cx, cy - k), (cx, cy + k)], col, 1.6 * s)


def _icon_mic(cx, cy, col, s):
    _rrect((cx - 3.5 * s, cy - 1 * s, 7 * s, 11 * s), 3.5 * s, None, col, 1.4 * s)
    cup = [(cx + 6.5 * s * math.cos(math.radians(d)), cy + 1 * s + 6.5 * s * math.sin(math.radians(d)))
           for d in range(180, 361, 15)]
    _line(cup, col, 1.4 * s)
    _line([(cx, cy - 5.5 * s), (cx, cy - 8.5 * s)], col, 1.4 * s)


def _icon_up(cx, cy, k, col, s):
    _line([(cx, cy - k), (cx, cy + k)], col, 1.6 * s)
    _line([(cx - k * 0.75, cy + k * 0.25), (cx, cy + k), (cx + k * 0.75, cy + k * 0.25)], col, 1.6 * s)


def _icon_caret(cx, cy, col, s):
    _line([(cx - 3 * s, cy + 1.5 * s), (cx, cy - 1.5 * s), (cx + 3 * s, cy + 1.5 * s)], col, 1.3 * s)


# ---------------- state helpers ----------------
def features_for(mode):
    return catalog.in_group(mode) if mode != "agent" else []


def current_feature():
    fs = features_for(bar["mode"])
    if not fs:
        return None
    fid = bar["feature"].get(bar["mode"])
    return next((f for f in fs if f["id"] == fid), fs[0])


def chips():
    """(id, label) for the chip row of the current mode."""
    out = [("attach", ATTACH_LABEL() if bar["attach"] else "Attach")]
    if bar["mode"] == "agent":
        model = agent.chat_settings()[2].split("/")[-1]
        out.append(("chatmodel", model))
        return out
    f = current_feature()
    if not f:
        return out
    out.append(("model", f["label"]))
    o = bar["opts"].setdefault(f["id"], {})
    if f.get("aspect_values"):
        out.append(("aspect", o.get("aspect") or f["aspect_values"][0]))
    if f.get("duration_values"):
        d = o.get("duration") or f["duration_values"][0]
        out.append(("duration", f"{d} s" if str(d).isdigit() else d))
    return out


def ATTACH_LABEL():
    return dict(ATTACH).get(bar["attach"], "Attach")


def popup_items(kind):
    f = current_feature()
    if kind == "attach":
        return ATTACH
    if kind == "model":
        return [(x["id"], x["label"]) for x in features_for(bar["mode"])]
    if kind == "aspect" and f:
        return [(v, v) for v in f.get("aspect_values", [])]
    if kind == "duration" and f:
        return [(str(v), f"{v} s" if str(v).isdigit() else str(v)) for v in f.get("duration_values", [])]
    return []


def flash(msg):
    bar["flash"] = (msg, time.time())


# ---------------- layout + draw ----------------
def _visible_span(area, region):
    x0, x1 = 0, region.width
    for r in area.regions:
        if r.type == 'UI' and r.width > 1 and r.x > region.x:
            x1 = min(x1, r.x - region.x)
        if r.type == 'TOOLS' and r.width > 1:
            x0 = max(x0, r.x + r.width - region.x)
    return x0, x1


def draw():
    ctx = bpy.context
    area, region = ctx.area, ctx.region
    if not _enabled() or area is None or region is None or region.type != 'WINDOW':
        return
    s = _scale()
    x0, x1 = _visible_span(area, region)
    w = max(300 * s, min(720 * s, (x1 - x0) - 48 * s))
    x = x0 + ((x1 - x0) - w) / 2
    y = 22 * s
    R = {}
    gpu.state.blend_set('ALPHA')
    btn = 38 * s
    if not bar["focus"]:
        top = _draw_collapsed(x, y, w, s, btn, R)
    else:
        top = _draw_expanded(x, y, w, s, btn, R)
    _draw_approval(x, top + 10 * s, w, s, R)
    _draw_status(region, x0, x1, s)
    _draw_chat(region, x1, s, R, R["card"], top)
    if bar["popup"]:
        _draw_popup(s, R)
    msg, t = bar["flash"]
    if msg and time.time() - t < 3:
        tw = _tw(msg, 12 * s) + 28 * s
        r = (x + (w - tw) / 2, y - 2 * s + (0 if not bar["focus"] else 0), tw, 0)
        _rrect((r[0], top + 12 * s, tw, 26 * s), 13 * s, C_CARD, C_EDGE)
        _text(r[0] + 14 * s, top + 21 * s, msg, 12 * s, C_TEXT)
    gpu.state.blend_set('NONE')
    bar["rects"][area.as_pointer()] = R


def _draw_collapsed(x, y, w, s, btn, R):
    h = 52 * s
    R["card"] = (x, y, w, h)
    _rrect((x, y, w, h), h / 2, C_CARD, C_EDGE)
    plus = (x + 7 * s, y + (h - btn) / 2, btn, btn)
    _rrect(plus, 12 * s, C_BTN)
    _icon_plus(plus[0] + btn / 2, plus[1] + btn / 2, 7 * s, C_TEXT, s)
    R["plus"] = plus
    send = (x + w - 7 * s - btn, y + (h - btn) / 2, btn, btn)
    mic = (send[0] - 8 * s - btn, send[1], btn, btn)
    _draw_mic(mic, s, R)
    _draw_send(send, s, bool(bar["text"].strip()), R)
    fx = plus[0] + btn + 14 * s
    t = bar["text"] or PLACEHOLDER
    _text(fx, y + h / 2 - 5 * s, _fit(t, 14 * s, mic[0] - fx - 10 * s), 14 * s, C_TEXT if bar["text"] else C_DIM)
    return y + h


def _draw_expanded(x, y, w, s, btn, R):
    pad = 14 * s
    tab_h, text_h, row_h = 30 * s, 40 * s, btn
    h = pad + row_h + 8 * s + text_h + 8 * s + tab_h + pad
    R["card"] = (x, y, w, h)
    _rrect((x, y, w, h), 24 * s, C_CARD, C_EDGE_HI)
    # tabs
    tx, ty = x + pad, y + h - pad - tab_h
    for key, label in MODES:
        tw = _tw(label, 12.5 * s) + 24 * s
        r = (tx, ty, tw, tab_h)
        on = bar["mode"] == key
        if on:
            _rrect(r, tab_h / 2, C_TAB_ON)
        _text(tx + 12 * s, ty + 10 * s, label, 12.5 * s, C_TEXT if on else C_DIM)
        R[f"tab:{key}"] = r
        tx += tw + 4 * s
    # prompt text
    py = ty - 8 * s - text_h
    fx, fw = x + pad + 4 * s, w - 2 * pad - 8 * s
    tsize = 15 * s
    if bar["text"]:
        t = bar["text"]
        while t and _tw(t, tsize) > fw - 6 * s:
            t = t[1:]
        _text(fx, py + text_h / 2 - 5 * s, t, tsize, C_TEXT)
        cx = fx + _tw(t, tsize) + 2 * s
    else:
        ph = PLACEHOLDER if bar["mode"] != "agent" else "Ask the agent to build, light or generate anything"
        _text(fx, py + text_h / 2 - 5 * s, ph, tsize, C_DIM)
        cx = fx
    if int((time.time() - bar["t0"]) * 2) % 2 == 0:
        _line([(cx, py + 10 * s), (cx, py + text_h - 10 * s)], C_TEXT, 1.2 * s)
    R["field"] = (x, py, w, text_h)
    # bottom row: +, chips, cost, mic, send
    ry = y + pad
    plus = (x + pad - 4 * s, ry, btn, btn)
    _rrect(plus, 12 * s, C_BTN_HI if bar["popup"] and bar["popup"][0] == "attach" else C_BTN)
    _icon_plus(plus[0] + btn / 2, plus[1] + btn / 2, 7 * s, C_TEXT, s)
    R["plus"] = plus
    send = (x + w - pad + 4 * s - btn, ry, btn, btn)
    mic = (send[0] - 8 * s - btn, ry, btn, btn)
    _draw_mic(mic, s, R)
    _draw_send(send, s, bool(bar["text"].strip()), R)
    cx = plus[0] + btn + 8 * s
    limit = mic[0] - 10 * s
    f = current_feature()
    price = (f or {}).get("price", "")
    if price:
        pw = _tw(_fit(price, 11 * s, 150 * s), 11 * s)
        limit -= pw + 12 * s
        _text(limit + 6 * s, ry + btn / 2 - 4 * s, _fit(price, 11 * s, 150 * s), 11 * s, C_FAINT)
    for cid, label in chips():
        if cid == "attach" and not bar["attach"]:
            continue  # the + button is the attach control; a chip appears once something is attached
        cw = _tw(label, 12 * s) + (34 if cid != "chatmodel" else 22) * s
        if cx + cw > limit:
            break
        r = (cx, ry + 4 * s, cw, btn - 8 * s)
        accent = cid == "attach"
        _rrect(r, (btn - 8 * s) / 2, C_ACCENT_BG if accent else C_BTN, None)
        _text(cx + 11 * s, ry + btn / 2 - 4 * s, label, 12 * s, (0.82, 0.74, 1, 1) if accent else C_TEXT)
        if cid != "chatmodel":
            _icon_caret(cx + cw - 13 * s, ry + btn / 2, C_DIM, s)
            R[f"chip:{cid}"] = r
        cx += cw + 6 * s
    top = y + h
    if not agent.state["transcript"]:
        hs = 30 * s
        _text(x + (w - _tw(HEADING, hs)) / 2, top + 22 * s, HEADING, hs, C_TEXT)
        top += 22 * s + hs
    return top


def _draw_mic(r, s, R):
    cx, cy, rad = r[0] + r[2] / 2, r[1] + r[3] / 2, r[2] / 2
    _circle(cx, cy, rad, C_CARD, (1, 1, 1, 0.14), 1.0 * s)
    arc = [(cx + rad * math.cos(math.radians(d)), cy + rad * math.sin(math.radians(d))) for d in range(120, 241, 6)]
    _line(arc, C_ACCENT, 1.4 * s)
    _icon_mic(cx, cy, C_TEXT, s)
    R["mic"] = r


def _draw_send(r, s, live, R):
    cx, cy = r[0] + r[2] / 2, r[1] + r[3] / 2
    if agent.state["busy"] and bar["mode"] == "agent":
        _circle(cx, cy, r[2] / 2, C_WHITE)
        _rrect((cx - 5 * s, cy - 5 * s, 10 * s, 10 * s), 2 * s, C_INK)
    else:
        _circle(cx, cy, r[2] / 2, C_WHITE if live else (1, 1, 1, 0.06))
        _icon_up(cx, cy, 7 * s, C_INK if live else C_FAINT, s)
    R["send"] = r


def _draw_approval(x, y, w, s, R):
    pend = next((p for p in safety.pending.values()), None)
    if not pend:
        return
    lines = _wrap(pend["summary"], 12 * s, w - 40 * s)[:6]
    ch = (50 + 17 * len(lines) + 44) * s
    _rrect((x, y, w, ch), 20 * s, C_CARD, C_EDGE_HI)
    ty = y + ch - 28 * s
    who = "The agent" if pend["origin"] == "chat" else "An external agent"
    _text(x + 20 * s, ty, f"{who}: {safety.ASK_TEXT[pend['kind']]}", 14 * s, C_TEXT)
    ty -= 24 * s
    for ln in lines:
        _text(x + 20 * s, ty, ln, 12 * s, C_DIM)
        ty -= 17 * s
    bw, bh = 96 * s, 32 * s
    yes = (x + w - 20 * s - bw, y + 14 * s, bw, bh)
    no = (yes[0] - 10 * s - bw, yes[1], bw, bh)
    _rrect(yes, bh / 2, C_WHITE)
    _text(yes[0] + (bw - _tw("Yes", 13 * s)) / 2, yes[1] + 11 * s, "Yes", 13 * s, C_INK)
    _rrect(no, bh / 2, C_BTN, C_EDGE)
    _text(no[0] + (bw - _tw("No", 13 * s)) / 2, no[1] + 11 * s, "No", 13 * s, C_TEXT)
    R["yes"], R["no"] = yes, no


def _draw_status(region, x0, x1, s):
    running = [j for j in jobs.jobs.values() if j.get("status") not in ("done", "failed", "import failed")]
    recent = [j for j in jobs.jobs.values() if j.get("status") in ("done", "failed", "import failed")
              and time.time() - j.get("finished", 0) < 6]
    if running:
        label = f"{running[-1].get('label', '')}  {running[-1].get('status', '').replace('_', ' ').lower()}"
        if len(running) > 1:
            label += f"  +{len(running) - 1}"
        dot = C_ACCENT
    elif recent:
        j = recent[-1]
        ok = j["status"] == "done"
        label = f"{j.get('label', '')} {'ready' if ok else 'failed'}"
        dot = (0.35, 0.85, 0.55, 1) if ok else (1, 0.45, 0.4, 1)
    else:
        return
    label = _fit(label, 12 * s, 360 * s)
    tw = _tw(label, 12 * s) + 40 * s
    cx = x0 + ((x1 - x0) - tw) / 2
    cy = region.height - 46 * s
    _rrect((cx, cy, tw, 28 * s), 14 * s, C_CARD, C_EDGE)
    pulse = 0.55 + 0.45 * math.sin(time.time() * 4) if running else 1
    _circle(cx + 16 * s, cy + 14 * s, 4 * s, (dot[0], dot[1], dot[2], pulse))
    _text(cx + 28 * s, cy + 9.5 * s, label, 12 * s, C_TEXT)


def _draw_chat(region, x1, s, R, card, card_top):
    tr = agent.state["transcript"]
    if not tr and not agent.state["busy"]:
        return
    bub = 44 * s
    bx, by = x1 - bub - 18 * s, 22 * s + 4 * s
    if not bar["chat_open"]:
        _circle(bx + bub / 2, by + bub / 2, bub / 2, C_CARD, C_EDGE_HI, 1 * s)
        # speech glyph
        _rrect((bx + 13 * s, by + 15 * s, 18 * s, 13 * s), 5 * s, None, C_TEXT, 1.4 * s)
        if agent.state["busy"]:
            _circle(bx + bub - 8 * s, by + bub - 8 * s, 4.5 * s,
                    (C_ACCENT[0], C_ACCENT[1], C_ACCENT[2], 0.55 + 0.45 * math.sin(time.time() * 4)))
        R["chatbubble"] = (bx, by, bub, bub)
        return
    pw = min(380 * s, x1 - 60 * s)
    # sit beside the prompt box if there is room, else above it
    if x1 - pw - 18 * s < card[0] + card[2] + 12 * s:
        by = card_top + 12 * s + (90 * s if safety.pending else 0)
    rows = []
    for e in tr[-14:]:
        if e["role"] == "tool":
            rows.append(("  " + _fit(e["text"], 11 * s, pw - 50 * s), C_FAINT, False, 11))
            continue
        col = C_TEXT if e["role"] == "assistant" else ((1, 0.45, 0.4, 1) if e["role"] == "error" else C_DIM)
        for ln in _wrap(e["text"], 12.5 * s, pw - 44 * s):
            rows.append((ln, col, e["role"] == "user", 12.5))
        rows.append(("", C_DIM, False, 6))
    if agent.state["busy"]:
        rows.append(((agent.state["status"] or "working").rstrip(".") + "." * (1 + int(time.time() * 2) % 3),
                     C_ACCENT, False, 12))
    maxh = region.height - by - 90 * s
    hgt = 0
    keep = []
    for row in reversed(rows):
        rh = (row[3] + 7) * s
        if hgt + rh > maxh - 70 * s:
            break
        keep.insert(0, row)
        hgt += rh
    ph = hgt + 64 * s
    px, py = x1 - pw - 18 * s, by
    _rrect((px, py, pw, ph), 20 * s, C_CARD, C_EDGE_HI)
    _text(px + 20 * s, py + ph - 30 * s, "ImagineArt agent", 13 * s, C_TEXT)
    close = (px + pw - 40 * s, py + ph - 40 * s, 28 * s, 28 * s)
    ccx, ccy = close[0] + 14 * s, close[1] + 14 * s
    _line([(ccx - 5 * s, ccy - 5 * s), (ccx + 5 * s, ccy + 5 * s)], C_DIM, 1.4 * s)
    _line([(ccx - 5 * s, ccy + 5 * s), (ccx + 5 * s, ccy - 5 * s)], C_DIM, 1.4 * s)
    R["chatclose"] = close
    ty = py + ph - 56 * s
    for ln, col, right, size in keep:
        tx = px + pw - 22 * s - _tw(ln, size * s) if right else px + 22 * s
        _text(tx, ty, ln, size * s, col)
        ty -= (size + 7) * s
    R["chatpanel"] = (px, py, pw, ph)


def _draw_popup(s, R):
    kind, anchor = bar["popup"]
    items = popup_items(kind)
    if not items:
        return
    rowh = 30 * s
    pw = max(200 * s, max(_tw(lbl, 13 * s) for _, lbl in items) + 48 * s)
    ph = rowh * len(items) + 12 * s
    px, py = anchor[0], anchor[1] + anchor[3] + 8 * s
    _rrect((px, py, pw, ph), 16 * s, (0.10, 0.10, 0.105, 0.99), C_EDGE_HI)
    f = current_feature()
    cur = {"attach": bar["attach"], "model": (f or {}).get("id"),
           "aspect": bar["opts"].get((f or {}).get("id"), {}).get("aspect"),
           "duration": str(bar["opts"].get((f or {}).get("id"), {}).get("duration"))}.get(kind)
    for i, (key, label) in enumerate(items):
        ry = py + 6 * s + rowh * (len(items) - 1 - i)
        if key == cur and key:
            _rrect((px + 6 * s, ry + 2 * s, pw - 12 * s, rowh - 4 * s), 10 * s, C_BTN_HI)
        _text(px + 18 * s, ry + 10 * s, label, 13 * s, C_TEXT if key else C_DIM)
        R[f"pick:{kind}:{key}"] = (px, ry, pw, rowh)
    R["popup"] = (px, py, pw, ph)


# ---------------- interaction ----------------
def hit(area, px, py):
    rects = bar["rects"].get(area.as_pointer(), {})
    order = sorted(rects, key=lambda n: (not n.startswith("pick:"), n in ("card", "popup", "chatpanel", "field")))
    for name in order:
        if _inside(rects[name], px, py):
            if name == "card":
                return "field"
            if name in ("popup", "chatpanel"):
                return name
            return name
    return None


def redraw_all():
    for win in bpy.context.window_manager.windows:
        for a in win.screen.areas:
            if a.type == 'VIEW_3D':
                a.tag_redraw()


def submit(op=None):
    text = bar["text"].strip()
    mode = bar["mode"]
    if mode == "agent":
        if not text or agent.state["busy"]:
            return False
        if agent.send(text, attach=bar["attach"] or None):
            bar["text"], bar["attach"], bar["chat_open"] = "", "", True
            return True
        return False
    f = current_feature()
    if not f:
        return False
    o = bar["opts"].get(f["id"], {})
    knobs = f.get("knobs", {})
    params = {}
    if o.get("aspect") and "aspect" in knobs:
        params[knobs["aspect"]] = o["aspect"]
    if o.get("duration") and "duration" in knobs:
        d = o["duration"]
        params[knobs["duration"]] = int(d) if str(d).isdigit() and not f.get("duration_is_string") else d
    src = bar["attach"] if bar["attach"] in ("viewport", "camera") else None
    try:
        jobs.start(f["id"], text, [], src, params, origin="user")
        safety.log("generate", "spend", True, f"{f['label']} started", "user")
        flash(f"{f['label']} started")
        bar["text"] = ""
        return True
    except Exception as e:
        flash(str(e)[:90])
        if op:
            op.report({'WARNING'}, f"ImagineArt: {e}")
        return False


def click(name, op=None):
    """Returns True if the box should stay open."""
    if name and name.startswith("pick:"):
        _, kind, key = name.split(":", 2)
        f = current_feature()
        if kind == "attach":
            bar["attach"] = key
        elif kind == "model":
            bar["feature"][bar["mode"]] = key
        elif f:
            bar["opts"].setdefault(f["id"], {})[kind] = key
        bar["popup"] = None
        return True
    if name == "popup":
        return True
    prev = bar["popup"]
    bar["popup"] = None
    rects = bar["rects"]
    if name == "plus" or (name and name.startswith("chip:")):
        kind = "attach" if name == "plus" else name[5:]
        anchor = next((r[name] for r in rects.values() if name in r), (0, 0, 0, 0))
        bar["popup"] = None if prev and prev[0] == kind else (kind, anchor)
        return True
    if name and name.startswith("tab:"):
        bar["mode"] = name[4:]
        return True
    if name == "yes":
        safety.decide(True)
        return bar["focus"]
    if name == "no":
        safety.decide(False)
        return bar["focus"]
    if name == "mic":
        flash("Voice input is coming. Type for now.")
        return True
    if name == "send":
        if agent.state["busy"] and bar["mode"] == "agent":
            agent.stop()
        else:
            submit(op)
        return True
    if name == "chatbubble":
        bar["chat_open"] = True
        return bar["focus"]
    if name == "chatclose":
        bar["chat_open"] = False
        return bar["focus"]
    if name == "chatpanel":
        return bar["focus"]
    return name == "field"


TEXT_COMBOS = {'V', 'C', 'A', 'X'}


class IAB_OT_prompt_bar(bpy.types.Operator):
    """ImagineArt prompt box: type, Enter sends, Esc closes"""
    bl_idname = "iab.prompt_bar"
    bl_label = "ImagineArt prompt"

    def invoke(self, context, event):
        area = context.area
        if area is None or area.type != 'VIEW_3D':
            area = next((a for a in context.screen.areas if a.type == 'VIEW_3D'), None)
            if area is None:
                return {'CANCELLED'}
        self.area = area
        self.region = next(r for r in area.regions if r.type == 'WINDOW')
        name = hit(area, event.mouse_x - self.region.x, event.mouse_y - self.region.y)
        stay = click(name or "field", self)
        if name in ("chatbubble", "chatclose", "chatpanel", "yes", "no") and not bar["focus"]:
            redraw_all()
            return {'FINISHED'}
        if not stay and not bar["focus"]:
            redraw_all()
            return {'FINISHED'}
        if bar["focus"]:
            redraw_all()
            return {'FINISHED'}  # a modal is already running
        bar["focus"], bar["t0"] = True, time.time()
        self._timer = context.window_manager.event_timer_add(0.25, window=context.window)
        context.window_manager.modal_handler_add(self)
        redraw_all()
        return {'RUNNING_MODAL'}

    def _end(self, context):
        bar["focus"] = False
        bar["popup"] = None
        context.window_manager.event_timer_remove(self._timer)
        redraw_all()
        return {'FINISHED'}

    def modal(self, context, event):
        if not bar["focus"]:
            return self._end(context)
        if event.type == 'TIMER':
            redraw_all()
            return {'PASS_THROUGH'}
        px, py = event.mouse_x - self.region.x, event.mouse_y - self.region.y
        inside = 0 <= px <= self.region.width and 0 <= py <= self.region.height
        name = hit(self.area, px, py) if inside else None
        if event.type in ('LEFTMOUSE', 'RIGHTMOUSE') and event.value == 'PRESS':
            if name is None:
                return self._end(context) if event.type == 'LEFTMOUSE' else {'PASS_THROUGH'}
            if event.type == 'LEFTMOUSE':
                if not click(name, self):
                    return self._end(context)
                bar["t0"] = time.time()
                redraw_all()
            return {'RUNNING_MODAL'}
        if event.type in ('LEFTMOUSE', 'RIGHTMOUSE'):
            return {'RUNNING_MODAL'} if name else {'PASS_THROUGH'}
        if event.type in ('WHEELUPMOUSE', 'WHEELDOWNMOUSE', 'TRACKPADPAN', 'TRACKPADZOOM', 'MIDDLEMOUSE'):
            return {'RUNNING_MODAL'} if name else {'PASS_THROUGH'}  # over a card: don't spin the view
        if event.value != 'PRESS':
            return {'PASS_THROUGH'}
        mod = event.ctrl or event.oskey
        if event.type == 'ESC':
            if bar["popup"]:
                bar["popup"] = None
                redraw_all()
                return {'RUNNING_MODAL'}
            return self._end(context)
        if event.type in ('RET', 'NUMPAD_ENTER'):
            submit(self)
        elif event.type == 'BACK_SPACE':
            if mod or event.alt:
                t = bar["text"].rstrip()
                bar["text"] = t.rsplit(" ", 1)[0] + " " if " " in t else ""
            else:
                bar["text"] = bar["text"][:-1]
        elif mod and event.type == 'V':
            bar["text"] += context.window_manager.clipboard.replace("\n", " ")
        elif mod and event.type == 'C':
            context.window_manager.clipboard = bar["text"]
        elif mod and event.type in ('A', 'X'):
            if event.type == 'X':
                context.window_manager.clipboard = bar["text"]
            bar["text"] = "" if event.type == 'X' else bar["text"]
        elif mod or event.type.startswith('F') and event.type[1:].isdigit():
            return {'PASS_THROUGH'}  # window shortcuts (save, undo...) still work
        elif event.unicode and event.unicode.isprintable():
            bar["text"] += event.unicode
        else:
            return {'PASS_THROUGH'}  # arrows, tab and other non-text keys reach Blender
        bar["t0"] = time.time()
        redraw_all()
        return {'RUNNING_MODAL'}


class IAB_GT_prompt_hit(bpy.types.Gizmo):
    """Invisible: makes the drawn prompt box clickable."""
    bl_idname = "IAB_GT_prompt_hit"

    def draw(self, context):
        pass

    def test_select(self, context, location):
        if not _enabled() or context.area is None:
            return -1
        return 0 if hit(context.area, location[0], location[1]) else -1


class IAB_GGT_prompt(bpy.types.GizmoGroup):
    bl_idname = "IAB_GGT_prompt"
    bl_label = "ImagineArt prompt box"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'WINDOW'
    bl_options = {'PERSISTENT', 'SHOW_MODAL_ALL'}

    @classmethod
    def poll(cls, context):
        return _enabled()

    @classmethod
    def setup_keymap(cls, keyconfig):
        # The fallback "Generic Gizmo" keymap is empty for add-on gizmos (B-14): give the box its own click.
        km = keyconfig.keymaps.new(name="ImagineArt Prompt Box", space_type='EMPTY', region_type='WINDOW')
        km.keymap_items.new("gizmogroup.gizmo_tweak", 'LEFTMOUSE', 'PRESS', any=True)
        return km

    def setup(self, context):
        gz = self.gizmos.new(IAB_GT_prompt_hit.bl_idname)
        gz.target_set_operator("iab.prompt_bar")


class IAB_OT_prompt_focus(bpy.types.Operator):
    """Open the ImagineArt prompt box in the 3D viewport"""
    bl_idname = "iab.prompt_focus"
    bl_label = "ImagineArt prompt box"
    mode: bpy.props.StringProperty(default="")

    def invoke(self, context, event):
        area = next((a for a in context.screen.areas if a.type == 'VIEW_3D'), None)
        if area is None:
            self.report({'WARNING'}, "Open a 3D viewport first")
            return {'CANCELLED'}
        if self.mode:
            bar["mode"] = self.mode
        if bar["focus"]:
            return {'FINISHED'}
        region = next(r for r in area.regions if r.type == 'WINDOW')
        with context.temp_override(area=area, region=region):
            bpy.ops.iab.prompt_bar('INVOKE_DEFAULT')
        return {'FINISHED'}


CLASSES = (IAB_OT_prompt_bar, IAB_GT_prompt_hit, IAB_GGT_prompt, IAB_OT_prompt_focus)


def register():
    for c in CLASSES:
        bpy.utils.register_class(c)
    _handle[0] = bpy.types.SpaceView3D.draw_handler_add(draw, (), 'WINDOW', 'POST_PIXEL')


def unregister():
    if _handle[0]:
        bpy.types.SpaceView3D.draw_handler_remove(_handle[0], 'WINDOW')
        _handle[0] = None
    for c in reversed(CLASSES):
        bpy.utils.unregister_class(c)
