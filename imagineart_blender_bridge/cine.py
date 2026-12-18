# SPDX-License-Identifier: GPL-3.0-or-later
"""Camera and quality gate: cinematic camera rigs (shot), a framing check (frame_check), a rendered contact sheet
(review) and the final video (render_video). Commands follow commands.py: fn(args) -> short JSON-able dict,
friendly errors that name close matches. No compositor use. Blender 5.x: slotted actions (no Action.fcurves).

Importable standalone by file path: it uses only bpy, mathutils, bpy_extras and numpy.
"""
import difflib
import glob
import json
import math
import os
import shutil
import time

import bpy
from mathutils import Vector

try:
    from bpy_extras import anim_utils as _anim
except Exception:  # pragma: no cover
    _anim = None
from bpy_extras.object_utils import world_to_camera_view

DEFAULT_CAMERA = "IA Shot Camera"
AIM_SUFFIX = " Aim"
AIM_CONSTRAINT = "IA Aim"
RIGS = ("static", "push_in", "pull_out", "orbit", "crane_up", "crane_down", "tracking", "drone_reveal",
        "dolly_zoom", "low_hero")
ASPECTS = {"16:9": (1920, 1080), "9:16": (1080, 1920), "1:1": (1920, 1920), "4:5": (1536, 1920),
           "21:9": (1920, 824)}
GEOM = {'MESH', 'CURVE', 'FONT', 'SURFACE', 'META'}
Z = Vector((0, 0, 1))


def _r(v, n=3):
    return [round(float(x), n) for x in v]


# ---------------- lookups ----------------
def _obj(name):
    o = bpy.data.objects.get(name) if isinstance(name, str) else None
    if o is None:
        keys = list(bpy.data.objects.keys())
        near = [n for n in keys if str(name).lower() in n.lower()][:5]
        near += [n for n in difflib.get_close_matches(str(name), keys, n=3) if n not in near]
        raise KeyError(f"no object named {name!r}" + (f" (did you mean {near[:5]}?)" if near else ""))
    return o


def _camera(name=None, create=False):
    sc = bpy.context.scene
    if name:
        o = bpy.data.objects.get(name)
        if o is None and not create:
            _obj(name)
    else:
        o = sc.camera if not create else bpy.data.objects.get(DEFAULT_CAMERA)
        name = DEFAULT_CAMERA
    if o is None:
        if not create:
            raise RuntimeError("the scene has no camera: run shot first or pass camera")
        cd = bpy.data.cameras.new(name)
        o = bpy.data.objects.new(name, cd)
        (bpy.context.collection or sc.collection).objects.link(o)
    if o.type != 'CAMERA':
        raise TypeError(f"{o.name} is a {o.type.lower()}, not a camera")
    return o


def _descendants(o):
    out = [o]
    for c in o.children:
        out += _descendants(c)
    return out


def _corners(objs):
    """World bbox corners of the geometry under objs (empties count their mesh children)."""
    pts = []
    for o in objs:
        for d in _descendants(o):
            if d.type in GEOM:
                pts += [d.matrix_world @ Vector(c) for c in d.bound_box]
    if not pts:
        raise ValueError(f"{', '.join(o.name for o in objs)} has no geometry to frame")
    lo = Vector([min(p[i] for p in pts) for i in range(3)])
    hi = Vector([max(p[i] for p in pts) for i in range(3)])
    return lo, hi


def _box(lo, hi):
    return [Vector((x, y, z)) for x in (lo.x, hi.x) for y in (lo.y, hi.y) for z in (lo.z, hi.z)]


def _target(t):
    """-> (objects, point or None). target: name | [names] | [x, y, z]."""
    if t is None:
        raise ValueError("target is required: an object name, a list of names, or [x, y, z]")
    if isinstance(t, str):
        return [_obj(t)], None
    if isinstance(t, (list, tuple)) and len(t) == 3 and all(isinstance(x, (int, float)) for x in t):
        return [], Vector([float(x) for x in t])
    if isinstance(t, (list, tuple)) and t and all(isinstance(x, str) for x in t):
        return [_obj(n) for n in t], None
    raise ValueError("target must be an object name, a list of names, or [x, y, z]")


def _target_box(objs, point):
    if point is not None:
        return point - Vector((0.5, 0.5, 0.5)), point + Vector((0.5, 0.5, 0.5))
    return _corners(objs)


def _moving(objs):
    for o in objs:
        p = o
        while p is not None:
            if (p.animation_data and p.animation_data.action) or len(p.constraints):
                return True
            p = p.parent
    return False


# ---------------- camera maths ----------------
def _tans(cam_data, lens=None):
    """tan(half FOV) horizontally and vertically for the scene's render size (honours sensor_fit)."""
    sc = bpy.context.scene
    r = sc.render
    w, h = r.resolution_x * r.pixel_aspect_x, r.resolution_y * r.pixel_aspect_y
    lens = lens or cam_data.lens
    fit = cam_data.sensor_fit
    if fit == 'AUTO':
        t = cam_data.sensor_width / 2 / lens
        return (t, t * h / w) if w >= h else (t * w / h, t)
    if fit == 'HORIZONTAL':
        t = cam_data.sensor_width / 2 / lens
        return t, t * h / w
    t = cam_data.sensor_height / 2 / lens
    return t * w / h, t


def _project(pts, pos, aim, th, tv):
    """Pinhole projection with a level horizon (Track To, up = +Z). -> (xs, ys) in -1..1, or None if behind."""
    f = aim - pos
    if f.length < 1e-6:
        return None
    f.normalize()
    rt = f.cross(Z)
    rt = Vector((1, 0, 0)) if rt.length < 1e-6 else rt.normalized()
    up = rt.cross(f)
    xs, ys = [], []
    for p in pts:
        v = p - pos
        z = v.dot(f)
        if z < 0.05:
            return None
        xs.append(v.dot(rt) / (z * th))
        ys.append(v.dot(up) / (z * tv))
    return xs, ys


def _metric(pts, pos, aim, th, tv, fill):
    pr = _project(pts, pos, aim, th, tv)
    if pr is None:
        return float("inf")
    xs, ys = pr
    hf, wf = (max(ys) - min(ys)) / 2, (max(xs) - min(xs)) / 2
    edge = max(abs(v) for v in xs + ys)
    return max(hf / fill, wf / 0.9, edge / 0.97)


def _solve(pts, aim, pos_of, th, tv, fill):
    """Distance D at which the target fills `fill` of the frame height (width and edges kept inside)."""
    lo, hi = 0.02, 20000.0
    for _ in range(64):
        mid = math.sqrt(lo * hi)
        if _metric(pts, pos_of(mid), aim(mid) if callable(aim) else aim, th, tv, fill) > 1:
            lo = mid
        else:
            hi = mid
    return hi


def _ease(t):
    sm = t * t * (3 - 2 * t)
    return 0.25 * t + 0.75 * sm


def _fstop(lens):
    return 4.0 if lens <= 28 else 2.8 if lens <= 40 else 2.0 if lens <= 60 else 1.8


# ---------------- rigs ----------------
# Each rig at progress s (0..1, already eased): azimuth offset (deg), elevation (deg) or None for a fixed low height,
# fill multiplier, lens (mm).
def _rig(rig, s, side, lens, args):
    lerp = lambda a, b: a + (b - a) * s  # noqa: E731
    deg = float(args.get("degrees", 90))
    if rig == "static":
        return dict(az=side, el=8, fm=1.0, lens=lens or 50)
    if rig == "push_in":
        return dict(az=side, el=7, fm=lerp(0.8, 1.25), lens=lens or 50)
    if rig == "pull_out":
        return dict(az=side, el=10, fm=lerp(1.25, 0.8), lens=lens or 35)
    if rig == "orbit":
        return dict(az=side - deg / 2 + deg * s, el=12, fm=1.0, lens=lens or 35)
    if rig == "crane_up":
        return dict(az=side + lerp(-6, 6), el=lerp(-4, 36), fm=lerp(1.05, 0.9), lens=lens or 35, crane=s)
    if rig == "crane_down":
        return dict(az=side + lerp(6, -6), el=lerp(36, -4), fm=lerp(0.9, 1.05), lens=lens or 35, crane=1 - s)
    if rig == "tracking":
        return dict(az=side, el=4, fm=1.0, lens=lens or 50, track=s - 0.5)
    if rig == "drone_reveal":
        return dict(az=side + lerp(25, -10), el=lerp(5, 40), fm=lerp(1.2, 0.78), lens=lens or 24)
    if rig == "dolly_zoom":
        l0 = lens or 70
        return dict(az=side, el=5, fm=1.0, lens=lerp(l0, l0 * 0.45))
    if rig == "low_hero":
        return dict(az=side + lerp(-10, 10), el=None, low=0.3, fm=lerp(0.95, 1.15), lens=lens or 24, lift=0.15)
    raise ValueError(f"unknown rig {rig!r}; rigs: {', '.join(RIGS)}")


def _fcurves(idb):
    ad = getattr(idb, "animation_data", None)
    if not ad or not ad.action:
        return []
    if _anim is not None and hasattr(_anim, "animdata_get_channelbag_for_assigned_slot"):
        cb = _anim.animdata_get_channelbag_for_assigned_slot(ad)
        return list(cb.fcurves) if cb else []
    return list(getattr(ad.action, "fcurves", []))  # Blender < 4.4


def _clear_anim(idb):
    ad = getattr(idb, "animation_data", None)
    if ad is None:
        return
    act = ad.action
    idb.animation_data_clear()
    if act is not None and act.users == 0:
        bpy.data.actions.remove(act)


def _aim_empty(cam):
    name = cam.name + AIM_SUFFIX
    e = bpy.data.objects.get(name)
    if e is None or e.type != 'EMPTY':
        e = bpy.data.objects.new(name, None)
        e.empty_display_type = 'SPHERE'
        e.empty_display_size = 0.25
        for c in (cam.users_collection or [bpy.context.scene.collection]):
            c.objects.link(e)
    e.hide_render = True
    e.parent = None
    return e


def _set_world(o, p):
    if o.parent:
        o.location = (o.parent.matrix_world @ o.matrix_parent_inverse).inverted() @ p
    else:
        o.location = p


def shot(args):
    """args: {rig, target, camera?, start?, duration_s?: 6, fps?, lens?, distance?, height?, side?: azimuth deg
    (0 = from -Y, 90 = from +X; default 35), fill?: 0.45, aspect?, handheld?: 0..1, ease?: true, dof?: false,
    along?: [x,y,z], degrees?: orbit arc (90)}"""
    sc = bpy.context.scene
    rig = str(args.get("rig", "static")).lower().replace("-", "_").replace(" ", "_")
    if rig not in RIGS:
        near = difflib.get_close_matches(rig, RIGS, n=2)
        raise ValueError(f"unknown rig {rig!r}" + (f" (did you mean {near}?)" if near else "") +
                         f"; rigs: {', '.join(RIGS)}")
    objs, point = _target(args.get("target"))
    if args.get("aspect"):
        if args["aspect"] not in ASPECTS:
            raise ValueError(f"aspect must be one of {', '.join(ASPECTS)}")
        sc.render.resolution_x, sc.render.resolution_y = ASPECTS[args["aspect"]]
        sc.render.pixel_aspect_x = sc.render.pixel_aspect_y = 1.0
    if args.get("fps"):
        sc.render.fps, sc.render.fps_base = int(args["fps"]), 1.0
    fps = sc.render.fps / sc.render.fps_base
    start = int(args.get("start", sc.frame_start))
    n_frames = max(2, int(round(float(args.get("duration_s", 6)) * fps)))
    end = start + n_frames - 1
    sc.frame_start = min(sc.frame_start, start)
    sc.frame_end = end
    fill = float(args.get("fill", 0.45))
    if not 0.02 <= fill <= 0.95:
        raise ValueError("fill is a fraction of frame height, 0.02 to 0.95")
    ease = bool(args.get("ease", True))
    handheld = max(0.0, min(1.0, float(args.get("handheld", 0) or 0)))
    lens_arg = float(args["lens"]) if args.get("lens") else None
    dist_arg = float(args["distance"]) if args.get("distance") else None
    height_arg = float(args["height"]) if args.get("height") is not None else None

    cam = _camera(args.get("camera"), create=True)
    cd = cam.data
    cd.sensor_fit = 'AUTO'
    aim = _aim_empty(cam)
    _clear_anim(cam)
    _clear_anim(cd)
    _clear_anim(aim)
    for c in list(cam.constraints):
        if c.name == AIM_CONSTRAINT:
            cam.constraints.remove(c)
    con = cam.constraints.new('TRACK_TO')
    con.name, con.target = AIM_CONSTRAINT, aim
    con.track_axis, con.up_axis = 'TRACK_NEGATIVE_Z', 'UP_Y'
    sc.camera = cam

    moving = _moving(objs)
    frame0 = sc.frame_current

    def box_at(f):
        if moving:
            sc.frame_set(f)
        return _target_box(objs, point)

    lo0, hi0 = box_at(start)
    lo1, hi1 = box_at(end) if moving else (lo0, hi0)
    if args.get("along"):
        along = Vector([float(x) for x in args["along"]])
    elif moving and ((lo1 + hi1) - (lo0 + hi0)).length > 0.1:
        along = (lo1 + hi1) - (lo0 + hi0)
    else:
        along = Vector((1, 0, 0))
    along.z = 0
    along = Vector((1, 0, 0)) if along.length < 1e-6 else along.normalized()
    if args.get("side") is not None:
        side = float(args["side"])
    elif rig == "tracking":
        side = math.degrees(math.atan2(along.y, along.x))  # camera on the -perpendicular of the move
    else:
        side = 35.0

    n_keys = 2 if rig == "static" else max(3, min(25, n_frames // 6 + 1))
    lenses, dists, fills_target = [], [], []
    for k in range(n_keys):
        t = k / (n_keys - 1)
        f = start + round(t * (n_frames - 1))
        s = _ease(t) if ease else t
        p = _rig(rig, s, side, lens_arg, args)
        lo, hi = box_at(f)
        pts = _box(lo, hi)
        size = hi - lo
        centre = (lo + hi) / 2
        target_pt = centre + Vector((0, 0, size.z * p.get("lift", 0)))
        th, tv = _tans(cd, p["lens"])
        az = math.radians(p["az"])
        hdir = Vector((math.sin(az), -math.cos(az), 0))
        f_fill = fill * p["fm"]
        min_z = lo.z + 0.25
        if height_arg is not None and "crane" in p:
            zfix = lo.z + 0.4 + (height_arg - 0.4) * p["crane"]
        elif height_arg is not None:
            zfix = lo.z + height_arg
        elif p["el"] is None:
            zfix = lo.z + p["low"]
        else:
            zfix = None
        el = math.radians(p["el"]) if p["el"] is not None else 0.0

        def pos_el(d, aim_pt=target_pt):
            return aim_pt + d * (math.cos(el) * hdir + math.sin(el) * Z)

        def pos_fix(d, aim_pt=target_pt, z=zfix):
            q = aim_pt + d * hdir
            return Vector((q.x, q.y, z))

        base_of = pos_fix if zfix is not None else pos_el
        # tracking: the camera slides along `along` (and the aim a third as far), both in proportion to the
        # distance so the solver frames the offset shot, not the centred one
        tr = p.get("track", 0.0) * (0.35 if not moving else 0.12)
        aim_of = lambda dd, a=target_pt, k=tr: a + along * (k * 0.35 * dd)  # noqa: E731
        pos_of = lambda dd, b=base_of, k=tr: b(dd) + along * (k * dd)  # noqa: E731
        d = dist_arg / p["fm"] if dist_arg else _solve(pts, aim_of, pos_of, th, tv, f_fill)
        pos = pos_of(d)
        if zfix is None and pos.z < min_z:  # never under the ground the target stands on
            base_of = lambda dd, a=target_pt, z=min_z: Vector(((a + dd * hdir).x, (a + dd * hdir).y, z))  # noqa
            pos_of = lambda dd, b=base_of, k=tr: b(dd) + along * (k * dd)  # noqa: E731
            d = dist_arg / p["fm"] if dist_arg else _solve(pts, aim_of, pos_of, th, tv, f_fill)
            pos = pos_of(d)
        aim_pt = aim_of(d)
        _set_world(cam, pos)
        aim.location = aim_pt
        cd.lens = p["lens"]
        cam.keyframe_insert("location", frame=f)
        aim.keyframe_insert("location", frame=f)
        lenses.append(p["lens"])
        dists.append(d)
        fills_target.append(f_fill)
        if rig == "dolly_zoom":
            cd.keyframe_insert("lens", frame=f)
    cd.clip_start = min(cd.clip_start, 0.05)
    cd.clip_end = max(cd.clip_end, max(dists) * 30)

    interp = 'BEZIER' if ease or rig != "static" else 'LINEAR'
    for idb in (cam, aim, cd):
        for fc in _fcurves(idb):
            for kp in fc.keyframe_points:
                kp.interpolation = interp
                kp.handle_left_type = kp.handle_right_type = 'AUTO_CLAMPED'
            fc.update()
    if handheld > 0:
        dm = sum(dists) / len(dists)
        for idb, strength, scale in ((cam, 0.012, 45.0), (aim, 0.007, 30.0)):
            for i, fc in enumerate(fc for fc in _fcurves(idb) if fc.data_path == "location"):
                m = fc.modifiers.new('NOISE')
                m.strength = strength * handheld * dm * (0.6 if fc.array_index == 2 else 1.0)
                m.scale = scale
                m.phase = 7.3 * (i + 1) + (11 if idb is aim else 0)
    dof = bool(args.get("dof"))
    cd.dof.use_dof = dof
    if dof:
        cd.dof.focus_object = aim
        cd.dof.aperture_fstop = _fstop(min(lenses))
    cam["ia_shot"] = json.dumps({"rig": rig, "target": [o.name for o in objs] if objs else list(point),
                                 "start": start, "end": end})

    # measure what the camera actually frames at the first and last frame
    measured = []
    for f in (start, end):
        sc.frame_set(f)
        lo, hi = _target_box(objs, point)
        vs = [world_to_camera_view(sc, cam, p) for p in _box(lo, hi)]
        measured.append(round(max(v.y for v in vs) - min(v.y for v in vs), 3))
    sc.frame_set(frame0)
    return {"camera": cam.name, "aim": aim.name, "rig": rig, "frames": [start, end], "fps": fps,
            "keys": n_keys, "lens": [round(lenses[0], 1), round(lenses[-1], 1)],
            "distance": [round(dists[0], 2), round(dists[-1], 2)],
            "fill": {"target": [round(fills_target[0], 3), round(fills_target[-1], 3)], "measured": measured},
            "resolution": [sc.render.resolution_x, sc.render.resolution_y], "handheld": handheld,
            "dof": dof, "moving_target": moving}


# ---------------- frame_check ----------------
def _ground_below(o, lo, hi, dg, sc, selfnames):
    """Z of the first surface under the object's bbox centre that is not the object itself, or None."""
    org = Vector(((lo.x + hi.x) / 2, (lo.y + hi.y) / 2, hi.z + 0.01))
    down = Vector((0, 0, -1))
    for _ in range(80):
        ok, loc, _n, _i, hit, _m = sc.ray_cast(dg, org, down, distance=1e5)
        if not ok:
            return None
        if hit is not None and hit.name not in selfnames:
            return loc.z
        org = loc + down * 0.02
    return None


def _frames_arg(v, sc):
    a, b = sc.frame_start, sc.frame_end
    if isinstance(v, list):
        return [int(x) for x in v] or [sc.frame_current]
    n = int((v or {}).get("samples", 5)) if isinstance(v, dict) else int(v or 5)
    n = max(1, n)
    if n == 1 or a == b:
        return [a]
    return sorted({round(a + (b - a) * i / (n - 1)) for i in range(n)})


def _shot_targets(cam):
    try:
        t = json.loads(cam.get("ia_shot", "{}")).get("target")
        return [n for n in t if isinstance(n, str)] if isinstance(t, list) else []
    except Exception:
        return []


def frame_check(args):
    """args: {camera?, objects?: [names], frames?: [..] | {samples: n} (5), min_pct?: 0.5, heroes?: [names]
    (default: the shot target), hero_min_pct?: 8}. Subjects (objects passed, heroes, "ImagineArt cutout*", "Car*")
    are checked for off-frame, cut off, too small, hidden; every visible mesh in frame for floating/buried."""
    sc = bpy.context.scene
    cam = _camera(args.get("camera"))
    min_pct = float(args.get("min_pct", 0.5))
    hero_min = float(args.get("hero_min_pct", 8.0))
    heroes = [_obj(n).name for n in (args.get("heroes") or [])] or \
        [n for n in _shot_targets(cam) if n in bpy.data.objects]
    if args.get("objects"):
        subjects = [_obj(n) for n in args["objects"]]
        others = []
    else:
        vis = [o for o in sc.objects if o.type == 'MESH' and o.visible_get() and not o.hide_render]
        subjects = [o for o in vis if o.name.startswith("ImagineArt cutout") or o.name.startswith("Car")
                    or o.name in heroes]
        subjects += [bpy.data.objects[n] for n in heroes if bpy.data.objects[n] not in subjects]
        others = [o for o in vis if o not in subjects]
    frames = _frames_arg(args.get("frames"), sc)
    frame0 = sc.frame_current
    found = {}

    def note(o, kind, f, value, fix):
        k = (o.name, kind)
        row = found.get(k)
        if row is None:
            found[k] = {"object": o.name, "problem": kind, "frames": [f], "value": value, "fix": fix}
        else:
            row["frames"].append(f)
            if value > row["value"]:
                row["value"], row["fix"] = value, fix

    try:
        for f in frames:
            sc.frame_set(f)
            dg = bpy.context.evaluated_depsgraph_get()
            mw = cam.matrix_world
            cpos = mw.translation.copy()
            fwd = (mw.to_3x3() @ Vector((0, 0, -1))).normalized()
            right = (mw.to_3x3() @ Vector((1, 0, 0))).normalized()
            clip = cam.data.clip_start
            for o in subjects + others:
                is_subject = o in subjects
                try:
                    lo, hi = _corners([o])
                except ValueError:
                    continue
                selfnames = {d.name for d in _descendants(o)}
                centre = (lo + hi) / 2
                vs = [world_to_camera_view(sc, cam, p) for p in _box(lo, hi)]
                front = [v for v in vs if v.z > clip]
                if not front:
                    in_frame, cut, pct = False, True, 0.0
                else:
                    x0, x1 = min(v.x for v in front), max(v.x for v in front)
                    y0, y1 = min(v.y for v in front), max(v.y for v in front)
                    cx0, cx1, cy0, cy1 = max(x0, 0), min(x1, 1), max(y0, 0), min(y1, 1)
                    in_frame = cx1 > cx0 and cy1 > cy0
                    pct = max(0.0, cx1 - cx0) * max(0.0, cy1 - cy0) * 100 if in_frame else 0.0
                    cut = len(front) < len(vs) or x0 < -0.002 or y0 < -0.002 or x1 > 1.002 or y1 > 1.002
                depth = max((centre - cpos).dot(fwd), 0.5)
                if is_subject and not in_frame:
                    goal = cpos + fwd * max(depth, 2.0)
                    mv = goal - centre
                    mv.z = 0
                    note(o, "off_frame", f, 1.0,
                         f"move {o.name} {mv.length:.1f} m to {_r(goal.to_2d(), 2)} (frame centre at its depth), "
                         f"or aim the camera at it")
                    continue
                if not in_frame:
                    continue
                if is_subject:
                    if cut:
                        edges = [n for n, c in (("left", x0 < -0.002), ("right", x1 > 1.002),
                                                ("bottom", y0 < -0.002), ("top", y1 > 1.002)) if c]
                        note(o, "cut_off", f, round(pct, 2),
                             f"{o.name} runs off the {'/'.join(edges) or 'near'} edge: move it inward or pull the "
                             f"camera back (lower shot fill)")
                    need = hero_min if o.name in heroes else min_pct
                    if pct < need:
                        k = math.sqrt(need / max(pct, 1e-3))
                        mv = depth - depth / k
                        note(o, "hero_too_small" if o.name in heroes else "too_small", f, round(need - pct, 2),
                             f"{o.name} fills {pct:.1f}% (needs {need:g}%): move it {mv:.1f} m toward the camera "
                             f"or raise shot fill")
                    # occlusion: 9 points (centre + bbox corners pulled 30% in), visible in frame
                    pts = [centre] + [centre + (p - centre) * 0.7 for p in _box(lo, hi)]
                    seen, hidden, by = 0, 0, {}
                    for p in pts:
                        v = world_to_camera_view(sc, cam, p)
                        if v.z <= clip or not (0 <= v.x <= 1 and 0 <= v.y <= 1):
                            continue
                        seen += 1
                        dvec = p - cpos
                        dist = dvec.length
                        ok, _loc, _n, _i, hit, _m = sc.ray_cast(dg, cpos, dvec.normalized(), distance=dist - 0.02)
                        if ok and hit is not None and hit.name not in selfnames:
                            hidden += 1
                            by[hit.name] = by.get(hit.name, 0) + 1
                    frac = hidden / seen if seen else 0.0
                    limit = 0.3 if o.name in heroes else 0.5
                    if frac >= limit:
                        occ = max(by, key=by.get)
                        olo, ohi = _corners([bpy.data.objects[occ]])
                        ors = [p.dot(right) for p in _box(olo, ohi)]
                        srs = [p.dot(right) for p in _box(lo, hi)]
                        sc_r, oc_r = sum(srs) / 8, sum(ors) / 8
                        if sc_r >= oc_r:
                            side, mv = "right", max(ors) - min(srs) + 0.2
                        else:
                            side, mv = "left", max(srs) - min(ors) + 0.2
                        note(o, "hidden", f, round(frac, 2),
                             f"{o.name} is {frac:.0%} hidden behind {occ}: move it {mv:.1f} m to the camera's "
                             f"{side}, or in front of {occ}")
                g = _ground_below(o, lo, hi, dg, sc, selfnames)
                if g is not None:
                    gap = lo.z - g
                    if gap > 0.05:
                        note(o, "floating", f, round(gap, 3),
                             f"lower {o.name} {gap:.2f} m to the ground (bottom at z={g:.2f})")
                    elif gap < -0.10:
                        note(o, "buried", f, round(-gap, 3),
                             f"raise {o.name} {-gap:.2f} m to the ground (bottom at z={g:.2f})")
    finally:
        sc.frame_set(frame0)
    rows = sorted(found.values(), key=lambda r: (r["object"], r["problem"]))
    return {"pass": not rows, "camera": cam.name, "frames": frames, "checked": len(subjects) + len(others),
            "subjects": [o.name for o in subjects][:50], "heroes": heroes, "problems": rows,
            "fixes": [r["fix"] for r in rows]}


# ---------------- render helpers ----------------
class _Keep:
    """Set attributes and put every original value back, in the order first changed."""

    def __init__(self):
        self.saved, self.seen = [], set()

    def set(self, owner, attr, value):
        k = (owner.as_pointer() if hasattr(owner, "as_pointer") else id(owner), attr)
        if k not in self.seen:
            self.seen.add(k)
            self.saved.append((owner, attr, getattr(owner, attr)))
        setattr(owner, attr, value)

    def restore(self):
        for owner, attr, v in self.saved:
            try:
                setattr(owner, attr, v)
            except Exception:
                pass


def _eevee_id():
    for e in ("BLENDER_EEVEE", "BLENDER_EEVEE_NEXT"):
        try:
            items = bpy.types.RenderSettings.bl_rna.properties["engine"].enum_items
            if e in items.keys() or e == "BLENDER_EEVEE":
                return e
        except Exception:
            pass
    return "BLENDER_EEVEE"


def _use_eevee(k, sc, samples):
    try:
        k.set(sc.render, "engine", _eevee_id())
    except TypeError:
        k.set(sc.render, "engine", "BLENDER_EEVEE_NEXT")
    if samples:
        k.set(sc.eevee, "taa_render_samples", int(samples))


def _still_png(k, sc):
    im = sc.render.image_settings
    if hasattr(im, "media_type"):
        k.set(im, "media_type", 'IMAGE')
    k.set(im, "file_format", 'PNG')
    k.set(im, "color_mode", 'RGB')
    k.set(sc.render, "use_file_extension", True)


def _render_still(sc, path):
    sc.render.filepath = path
    bpy.ops.render.render(write_still=True)
    if not os.path.exists(path):
        raise RuntimeError(f"the render wrote no file at {path}")
    return path


# 5x7 bitmap glyphs for the frame labels
_G = {
    '0': "01110 10001 10011 10101 11001 10001 01110", '1': "00100 01100 00100 00100 00100 00100 01110",
    '2': "01110 10001 00001 00010 00100 01000 11111", '3': "11110 00001 00001 01110 00001 00001 11110",
    '4': "00010 00110 01010 10010 11111 00010 00010", '5': "11111 10000 11110 00001 00001 10001 01110",
    '6': "00110 01000 10000 11110 10001 10001 01110", '7': "11111 00001 00010 00100 01000 01000 01000",
    '8': "01110 10001 10001 01110 10001 10001 01110", '9': "01110 10001 10001 01111 00001 00010 01100",
    'F': "11111 10000 10000 11110 10000 10000 10000", 'A': "01110 10001 10001 11111 10001 10001 10001",
    '-': "00000 00000 00000 11111 00000 00000 00000", ' ': "00000 00000 00000 00000 00000 00000 00000",
}


def _label(arr, text, x, y, px):
    """Burn text into a top-down RGBA float array at (x, y), white on a dark box."""
    w = len(text) * 6 * px + 2 * px
    h = 9 * px
    arr[y:y + h, x:x + w, :3] *= 0.25
    for i, ch in enumerate(text.upper()):
        rows = _G.get(ch, _G[' ']).split()
        for ry, row in enumerate(rows):
            for rx, bit in enumerate(row):
                if bit == "1":
                    yy, xx = y + px + ry * px, x + px + (i * 6 + rx) * px
                    arr[yy:yy + px, xx:xx + px, :3] = 1.0


def _sheet(tiles, out, cols):
    import numpy as np
    imgs = []
    for path, label in tiles:
        im = bpy.data.images.load(path, check_existing=False)
        w, h = im.size
        px = np.empty(w * h * 4, dtype=np.float32)
        im.pixels.foreach_get(px)
        bpy.data.images.remove(im)
        imgs.append((px.reshape(h, w, 4)[::-1].copy(), label))
    th = max(a.shape[0] for a, _ in imgs)
    tw = max(a.shape[1] for a, _ in imgs)
    pad = 8
    rows = (len(imgs) + cols - 1) // cols
    W, H = cols * tw + (cols + 1) * pad, rows * th + (rows + 1) * pad
    sheet = np.zeros((H, W, 4), dtype=np.float32)
    sheet[..., :3] = 0.06
    sheet[..., 3] = 1.0
    gpx = max(2, th // 90)
    for i, (a, label) in enumerate(imgs):
        r, c = divmod(i, cols)
        y, x = pad + r * (th + pad), pad + c * (tw + pad)
        sheet[y:y + a.shape[0], x:x + a.shape[1]] = a
        sheet[y:y + a.shape[0], x:x + a.shape[1], 3] = 1.0
        _label(sheet, label, x + gpx * 2, y + gpx * 2, gpx)
    img = bpy.data.images.new("ia_review_sheet", W, H, alpha=False)
    try:
        img.pixels.foreach_set(sheet[::-1].ravel())
        img.filepath_raw = out
        img.file_format = 'PNG'
        img.save()
    finally:
        bpy.data.images.remove(img)
    return [W, H]


def review(args):
    """args: {file: absolute .png, frames?: n (6) | [frames], scale?: 25, samples?: 8, angles?: false,
    target?: name(s) for the angle views (default: the shot target)}. Renders stills (EEVEE), restores every
    render setting, writes a labelled contact sheet."""
    sc = bpy.context.scene
    out = args.get("file", "")
    if not (isinstance(out, str) and os.path.isabs(out) and out.lower().endswith(".png")):
        raise ValueError("file must be an absolute path ending in .png")
    if os.path.exists(out):
        raise FileExistsError(f"{out} exists: pick a new name")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    cam = _camera(None)
    fa = args.get("frames", 6)
    frames = _frames_arg(fa if isinstance(fa, list) else {"samples": int(fa)}, sc)
    fdir = out[:-4] + "_frames"
    os.makedirs(fdir, exist_ok=True)
    k = _Keep()
    frame0 = sc.frame_current
    tiles, paths, temp = [], [], None
    t0 = time.time()
    try:
        _use_eevee(k, sc, args.get("samples", 8))
        _still_png(k, sc)
        k.set(sc.render, "resolution_percentage", int(args.get("scale", 25)))
        k.set(sc.render, "use_compositing", False)
        k.set(sc.render, "use_sequencer", False)
        k.set(sc.render, "filepath", sc.render.filepath)
        for f in frames:
            sc.frame_set(f)
            p = _render_still(sc, os.path.join(fdir, f"f{f:05d}.png"))
            tiles.append((p, f"F{f}"))
            paths.append(p)
        if args.get("angles"):
            names = args.get("target") or _shot_targets(cam)
            if not names:
                raise ValueError("angles needs a target (or a camera made by shot)")
            objs, point = _target(names)
            mid = frames[len(frames) // 2]
            sc.frame_set(mid)
            lo, hi = _target_box(objs, point)
            pts, aim = _box(lo, hi), (lo + hi) / 2
            temp = bpy.data.objects.new("IA Review Angle", cam.data.copy())
            sc.collection.objects.link(temp)
            temp.data.dof.use_dof = False
            temp.data.lens = 35
            k.set(sc, "camera", temp)
            th, tv = _tans(temp.data)
            for i, az in enumerate((0, 90, 180, 270)):
                a = math.radians(az + 35)
                hdir = Vector((math.sin(a), -math.cos(a), 0))
                el = math.radians(20)
                pos_of = lambda d: aim + d * (math.cos(el) * hdir + math.sin(el) * Z)  # noqa: E731
                d = _solve(pts, aim, pos_of, th, tv, 0.5)
                temp.location = pos_of(d)
                temp.rotation_euler = (aim - temp.location).to_track_quat('-Z', 'Y').to_euler()
                p = _render_still(sc, os.path.join(fdir, f"angle{i + 1}_f{mid:05d}.png"))
                tiles.append((p, f"A{i + 1} F{mid}"))
                paths.append(p)
    finally:
        k.restore()
        if temp is not None:
            data = temp.data
            bpy.data.objects.remove(temp, do_unlink=True)
            bpy.data.cameras.remove(data)
        sc.frame_set(frame0)
    size = _sheet(tiles, out, cols=3 if len(tiles) > 4 else 2 if len(tiles) > 1 else 1)
    chk = frame_check({"camera": cam.name, "frames": frames})
    return {"file": out, "size": size, "frames": frames, "stills": paths, "seconds": round(time.time() - t0, 1),
            "check": {"pass": chk["pass"], "problems": chk["problems"][:12], "fixes": chk["fixes"][:12]}}


# ---------------- render_video ----------------
def _sound_strips(sc):
    se = sc.sequence_editor
    if se is None:
        return []
    allst = getattr(se, "strips_all", None) or getattr(se, "sequences_all", [])
    return [s for s in allst if s.type == 'SOUND' and not s.mute]


def render_video(args):
    """args: {file: absolute .mp4, start?, end?, scale?: 100, samples?, quality?: draft|final, audio?: true}.
    H.264 MP4 with AAC from the scene's sound strips. Restores every render setting. Blocks until done."""
    sc = bpy.context.scene
    out = args.get("file", "")
    if not (isinstance(out, str) and os.path.isabs(out) and out.lower().endswith(".mp4")):
        raise ValueError("file must be an absolute path ending in .mp4")
    if os.path.exists(out):
        raise FileExistsError(f"{out} exists: pick a new name")
    if sc.camera is None:
        raise RuntimeError("the scene has no camera: run shot first")
    quality = str(args.get("quality", "draft")).lower()
    if quality not in ("draft", "final"):
        raise ValueError("quality must be draft or final")
    start = int(args.get("start", sc.frame_start))
    end = int(args.get("end", sc.frame_end))
    if end < start:
        raise ValueError(f"end ({end}) is before start ({start})")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    tmpdir = os.path.join(os.path.dirname(out), f".ia_render_{int(time.time() * 1000)}")
    os.makedirs(tmpdir)
    r, im, ff = sc.render, sc.render.image_settings, sc.render.ffmpeg
    sounds = _sound_strips(sc) if args.get("audio", True) else []
    k = _Keep()
    frame0 = sc.frame_current
    t0 = time.time()
    try:
        if quality == "draft":
            _use_eevee(k, sc, args.get("samples", 16))
        elif args.get("samples"):
            if r.engine == 'CYCLES':
                k.set(sc.cycles, "samples", int(args["samples"]))
            else:
                k.set(sc.eevee, "taa_render_samples", int(args["samples"]))
        k.set(r, "resolution_percentage", int(args.get("scale", 100)))
        k.set(sc, "frame_start", start)
        k.set(sc, "frame_end", end)
        k.set(r, "use_compositing", False)
        k.set(r, "filepath", os.path.join(tmpdir, "out_"))
        k.set(r, "use_file_extension", True)
        if hasattr(im, "media_type"):
            k.set(im, "media_type", 'VIDEO')
        k.set(im, "file_format", 'FFMPEG')
        k.set(ff, "format", 'MPEG4')
        k.set(ff, "codec", 'H264')
        k.set(ff, "constant_rate_factor", 'MEDIUM' if quality == "draft" else 'HIGH')
        k.set(ff, "ffmpeg_preset", 'REALTIME' if quality == "draft" else 'GOOD')
        if sounds:
            k.set(ff, "audio_codec", 'AAC')
            k.set(ff, "audio_bitrate", 192)
            k.set(ff, "audio_channels", 'STEREO')
            k.set(ff, "audio_mixrate", 48000)
        else:
            k.set(ff, "audio_codec", 'NONE')
        bpy.ops.render.render(animation=True)
    finally:
        k.restore()
        sc.frame_set(frame0)
    got = sorted(glob.glob(os.path.join(tmpdir, "*.mp4")), key=os.path.getmtime)
    if not got:
        shutil.rmtree(tmpdir, ignore_errors=True)
        raise RuntimeError("the render wrote no video")
    shutil.move(got[-1], out)
    shutil.rmtree(tmpdir, ignore_errors=True)
    fps = sc.render.fps / sc.render.fps_base
    return {"file": out, "frames": [start, end], "count": end - start + 1,
            "duration_s": round((end - start + 1) / fps, 3), "audio": bool(sounds), "quality": quality,
            "mb": round(os.path.getsize(out) / 1e6, 2), "seconds": round(time.time() - t0, 1)}


COMMANDS = {
    "shot": (shot, "edit"),
    "frame_check": (frame_check, "read"),
    "review": (review, "file"),
    "render_video": (render_video, "file"),
}
