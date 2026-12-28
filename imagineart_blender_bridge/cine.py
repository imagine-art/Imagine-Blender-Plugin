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


def _set_euler(o, e):
    """Set a rotation as Euler, switching QUATERNION / AXIS_ANGLE objects (glTF imports) to XYZ first."""
    if o.rotation_mode in {'QUATERNION', 'AXIS_ANGLE'}:
        o.rotation_mode = 'XYZ'
    o.rotation_euler = e.to_matrix().to_euler(o.rotation_mode)


def _set_world(o, p):
    if o.parent:
        o.location = (o.parent.matrix_world @ o.matrix_parent_inverse).inverted() @ p
    else:
        o.location = p


def _keep_items(keep):
    """keep: name | [x,y,z] | [names and/or points] -> [(label, objects, point)]."""
    if keep is None or keep == []:
        return []
    is_pt = lambda v: isinstance(v, (list, tuple)) and len(v) == 3 and all(isinstance(x, (int, float)) for x in v)  # noqa
    if isinstance(keep, str) or is_pt(keep):
        keep = [keep]
    out = []
    for k in keep:
        if isinstance(k, str):
            out.append((_obj(k).name, [_obj(k)], None))
        elif is_pt(k):
            out.append((str(_r(k, 1)), [], Vector([float(x) for x in k])))
        else:
            raise ValueError("keep must be object names and/or [x, y, z] points")
    return out


def _grid(lo, hi, n=3):
    st = [i / (n - 1) for i in range(n)]
    return [Vector((lo.x + (hi.x - lo.x) * a, lo.y + (hi.y - lo.y) * b, lo.z + (hi.z - lo.z) * c))
            for a in st for b in st for c in st]


def _overlap(pts, pos, aim, th, tv):
    """Fraction of the frame covered by the projected bbox of the points in front of the camera (0 if none)."""
    f = aim - pos
    if f.length < 1e-6:
        return 0.0
    f.normalize()
    rt = f.cross(Z)
    rt = Vector((1, 0, 0)) if rt.length < 1e-6 else rt.normalized()
    up = rt.cross(f)
    xs, ys = [], []
    for p in pts:
        v = p - pos
        z = v.dot(f)
        if z > 0.05:
            xs.append(v.dot(rt) / (z * th))
            ys.append(v.dot(up) / (z * tv))
    if not xs:
        return 0.0
    w = min(max(xs), 1) - max(min(xs), -1)
    h = min(max(ys), 1) - max(min(ys), -1)
    return max(0.0, w) * max(0.0, h) / 4


def _first_hit(sc, dg, org, end, skip):
    """Distance and name of the first surface from org toward end that is not in skip, or None."""
    dvec = end - org
    dist = dvec.length
    if dist < 1e-6:
        return None
    dvec.normalize()
    o, gone = org.copy(), 0.0
    for _ in range(60):
        ok, loc, _n, _i, hit, _m = sc.ray_cast(dg, o, dvec, distance=dist - gone)
        if not ok:
            return None
        gone = (loc - org).length
        if hit is not None and hit.name not in skip:
            return gone, hit.name
        o = loc + dvec * 0.02
        gone += 0.02
        if gone >= dist:
            return None
    return None


KEEP_AZ = (0, 10, -10, 20, -20, 30, -30, 45, -45, 60, -60, 75, -75, 90, -90, 120, -120, 150, -150, 180)
KEEP_LENS = (1.0, 0.72, 0.5)
KEEP_MIN = 0.004   # a keep object counts as in frame when its box covers at least 0.4% of the frame


def shot(args):
    """args: {rig, target, camera?, start?, duration_s?: 6, fps?, lens?, distance?, height?, side?: azimuth deg
    (0 = from -Y, 90 = from +X; default 35), fill?: 0.45, aspect?, handheld?: 0..1, ease?: true, dof?: false,
    along?: [x,y,z], degrees?: orbit arc (90), keep?: name | [x,y,z] | [names/points] that must stay (at least
    partly) in frame with the target at the start and end keys: side, height and lens are searched for it}"""
    sc = bpy.context.scene
    rig = str(args.get("rig", "static")).lower().replace("-", "_").replace(" ", "_")
    if rig not in RIGS:
        near = difflib.get_close_matches(rig, RIGS, n=2)
        raise ValueError(f"unknown rig {rig!r}" + (f" (did you mean {near}?)" if near else "") +
                         f"; rigs: {', '.join(RIGS)}")
    objs, point = _target(args.get("target"))
    keeps = _keep_items(args.get("keep"))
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
    boxes, kboxes = {}, {}

    def box_at(f):
        if not moving:
            f = None
        if f not in boxes:
            if f is not None:
                sc.frame_set(f)
            boxes[f] = _target_box(objs, point)
        return boxes[f]

    def keep_pts(i, f):
        label, kobjs, kpt = keeps[i]
        kf = f if _moving(kobjs) else None
        if (i, kf) not in kboxes:
            if kf is not None:
                sc.frame_set(kf)
            lo, hi = (kpt - Vector((0.05,) * 3), kpt + Vector((0.05,) * 3)) if kpt is not None else _corners(kobjs)
            kboxes[(i, kf)] = _grid(lo, hi)
        return kboxes[(i, kf)]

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

    def plan_key(t, daz=0.0, lm=1.0, low=False):
        """Camera pose for the key at progress t (0..1), with the keep search's side/lens/height changes."""
        f = start + round(t * (n_frames - 1))
        s = _ease(t) if ease else t
        p = _rig(rig, s, side + daz, lens_arg, args)
        if lm != 1.0:
            p["lens"] = max(16.0, p["lens"] * lm)
        if low and p["el"] is not None:
            p["el"] = min(p["el"], 1.5)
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
        return dict(f=f, pos=pos, aim=aim_of(d), lens=p["lens"], d=d, fill=f_fill, th=th, tv=tv)

    # keep: search side / lens / height (cheapest change first) until every keep object is in frame at both ends
    choice, keep_rep = (0.0, 1.0, False), None
    if keeps:
        dg = bpy.context.evaluated_depsgraph_get()
        tnames = {d.name for o in objs for d in _descendants(o)}
        cands = sorted(((abs(daz) / 30 + (1 - lm) * 1.5 + (0.4 if low else 0), daz, lm, low)
                        for daz in KEEP_AZ for lm in KEEP_LENS for low in (False, True)))
        ok_list, best = [], None
        for cost, daz, lm, low in cands:
            ks = (plan_key(0.0, daz, lm, low), plan_key(1.0, daz, lm, low))
            ov = min(_overlap(keep_pts(i, k["f"]), k["pos"], k["aim"], k["th"], k["tv"])
                     for i in range(len(keeps)) for k in ks)
            if best is None or ov > best[0] + 1e-9:
                best = (ov, (daz, lm, low))
            if ov >= KEEP_MIN:   # well framed beats cheapest: up to 15% of the frame is worth 3 "cost" points
                ok_list.append((20 * min(ov, 0.15) - cost, cost, daz, lm, low, ks))
        ok_list.sort(key=lambda t: -t[0])
        pick, pick_val, pick_vis = None, None, None
        for val, cost, daz, lm, low, ks in ok_list[:8]:   # then how much of the keep buildings leave visible
            seen = tot = 0
            for i in range(len(keeps)):
                kn = {d.name for o in keeps[i][1] for d in _descendants(o)}
                for k in ks:
                    for p in keep_pts(i, k["f"])[::3]:
                        pr = _project([p], k["pos"], k["aim"], k["th"], k["tv"])
                        if pr is None or abs(pr[0][0]) > 1 or abs(pr[1][0]) > 1:
                            continue
                        tot += 1
                        h = _first_hit(sc, dg, k["pos"], p, tnames | {cam.name})
                        seen += h is None or h[1] in kn
            vis = seen / tot if tot else 0.0
            v = val + 3 * vis
            if pick is None or v > pick_val:
                pick, pick_val, pick_vis = (daz, lm, low), v, vis
        choice = pick or best[1]
        keep_rep = {"objects": [k[0] for k in keeps], "side_change_deg": choice[0], "lens_x": choice[1],
                    "lowered": choice[2], "tried": len(cands),
                    "unblocked": None if pick_vis is None else round(pick_vis, 2)}

    lenses, dists, fills_target = [], [], []
    for k in range(n_keys):
        kp = plan_key(k / (n_keys - 1), *choice)
        _set_world(cam, kp["pos"])
        aim.location = kp["aim"]
        cd.lens = kp["lens"]
        cam.keyframe_insert("location", frame=kp["f"])
        aim.keyframe_insert("location", frame=kp["f"])
        lenses.append(kp["lens"])
        dists.append(kp["d"])
        fills_target.append(kp["fill"])
        if rig == "dolly_zoom":
            cd.keyframe_insert("lens", frame=kp["f"])
    cd.clip_start = min(cd.clip_start, 0.05)
    far = max(dists) * 30
    if keeps:
        far = max(far, max((p - cam.location).length for i in range(len(keeps))
                           for p in keep_pts(i, start)) * 1.2)
    cd.clip_end = max(cd.clip_end, far)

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
                                 "start": start, "end": end, "keep": [k[0] for k in keeps]})

    # measure what the camera actually frames at the first and last frame
    measured, kin = [], {k[0]: [] for k in keeps}
    for f in (start, end):
        sc.frame_set(f)
        lo, hi = _target_box(objs, point)
        vs = [world_to_camera_view(sc, cam, p) for p in _box(lo, hi)]
        measured.append(round(max(v.y for v in vs) - min(v.y for v in vs), 3))
        for i, (label, kobjs, kpt) in enumerate(keeps):
            klo, khi = (kpt - Vector((0.05,) * 3), kpt + Vector((0.05,) * 3)) if kpt is not None else \
                _corners(kobjs)
            vv = [world_to_camera_view(sc, cam, p) for p in _grid(klo, khi)]
            vv = [v for v in vv if v.z > cd.clip_start]
            cov = 0.0
            if vv:
                w = min(max(v.x for v in vv), 1) - max(min(v.x for v in vv), 0)
                h = min(max(v.y for v in vv), 1) - max(min(v.y for v in vv), 0)
                cov = max(0.0, w) * max(0.0, h)
            kin[label].append(round(cov, 3))
    sc.frame_set(frame0)
    res = {"camera": cam.name, "aim": aim.name, "rig": rig, "frames": [start, end], "fps": fps,
           "keys": n_keys, "lens": [round(lenses[0], 1), round(lenses[-1], 1)],
           "distance": [round(dists[0], 2), round(dists[-1], 2)],
           "fill": {"target": [round(fills_target[0], 3), round(fills_target[-1], 3)], "measured": measured},
           "resolution": [sc.render.resolution_x, sc.render.resolution_y], "handheld": handheld,
           "dof": dof, "moving_target": moving}
    if keep_rep is not None:
        keep_rep["in_frame"] = kin   # fraction of the frame each keep object covers at [start, end]
        keep_rep["satisfied"] = all(v >= KEEP_MIN for vals in kin.values() for v in vals)
        keep_rep["side_deg"] = round(side + choice[0], 1)
        res["keep"] = keep_rep
    return res


# ---------------- frame_check ----------------
def _is_card(o):
    """A cutout card, whatever it was renamed to: an upright image plane that tracks the camera, or one the plugin
    placed in its scene pieces collection. Crowd copies count as one subject each only when asked for."""
    if o.name.startswith("IA Crowd"):
        return False
    if any(c.type in {'LOCKED_TRACK', 'TRACK_TO', 'DAMPED_TRACK'} for c in o.constraints) and o.type == 'MESH':
        return len(o.data.polygons) <= 4
    return any(c.name.startswith("ImagineArt scene pieces") for c in o.users_collection) and o.type == 'MESH' \
        and len(o.data.polygons) <= 4


def _not_surface(o):
    """Fog boxes, helpers and cards are not ground to stand on."""
    if o.name.startswith(("IA Look", "ImagineArt cutout", "IA Crowd")) or o.hide_render:
        return True
    if o.display_type in {'BOUNDS', 'WIRE'}:
        return True
    return any(c.type in {'LOCKED_TRACK', 'TRACK_TO', 'DAMPED_TRACK'} for c in o.constraints)


def _grounded_kind(o, subjects):
    """Only things that should stand on something are checked: subjects, generated models and their parts. Joined
    building blocks, roofs, lamp bars, the ground itself and volumes are layout, not props."""
    if o.name.startswith("IA Wheel "):  # a car's wheels are judged with the car
        return False
    if o in subjects:
        return True
    if _not_surface(o):
        return False
    return any(c.name.startswith("ImagineArt 3D model") for c in o.users_collection)


def _true_bottom(names, dg, fallback):
    """Lowest evaluated vertex of an object and its parts (bounding boxes of rotated parts overshoot)."""
    low = None
    for n in names:
        ob = bpy.data.objects.get(n)
        if ob is None or ob.type != 'MESH':
            continue
        e = ob.evaluated_get(dg)
        vs = e.data.vertices
        step = max(1, len(vs) // 20000)
        mw = e.matrix_world
        for i in range(0, len(vs), step):
            z = (mw @ vs[i].co).z
            if low is None or z < low:
                low = z
    return fallback if low is None else low


def _ground_below(o, lo, hi, dg, sc, selfnames):
    """Z of the first surface under the object's bbox centre that is not the object itself, or None."""
    org = Vector(((lo.x + hi.x) / 2, (lo.y + hi.y) / 2, hi.z + 0.01))
    down = Vector((0, 0, -1))
    for _ in range(80):
        ok, loc, _n, _i, hit, _m = sc.ray_cast(dg, org, down, distance=1e5)
        if not ok:
            return None
        if hit is not None and hit.name not in selfnames and not _not_surface(hit):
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
    (default: the shot target), hero_min_pct?: 8, mode?: "strict" | "shot" (default: shot for a subject that moves
    or when the camera moves, else strict), min_seen?: 0.25, hero_seen?: 0.9}. Subjects (objects passed, heroes,
    "ImagineArt cutout*", "Car*") are checked for off-frame, cut off, too small, hidden; every visible mesh in frame
    for floating/buried. strict: every sampled frame must pass. shot: a subject may pass through the frame; it is
    flagged only when seen (in frame and not hidden) in < min_seen of the frames (heroes: < hero_seen), and size
    problems count only on frames where it is in frame. `seen` lists the fraction for every subject."""
    sc = bpy.context.scene
    cam = _camera(args.get("camera"))
    mode = str(args.get("mode") or "auto").lower()
    if mode not in ("auto", "strict", "shot"):
        raise ValueError("mode must be strict, shot, or left out (auto)")
    min_pct = float(args.get("min_pct", 0.5))
    hero_min = float(args.get("hero_min_pct", 8.0))
    min_seen = float(args.get("min_seen", 0.25))
    hero_seen = float(args.get("hero_seen", 0.9))
    # a film cut with timeline markers (timeline.sequence) switches cameras: unless one was named, judge every frame
    # through the camera that is live at that frame (2026-12-18: one camera judged a 3-shot film, "hero seen 0.4")
    seq = None
    if not args.get("camera"):
        marks = sorted(((m.frame, m.camera) for m in sc.timeline_markers if m.camera is not None), key=lambda t: t[0])
        if len({c.name for _f, c in marks}) >= 2:
            seq = marks

    def live_cam(f):
        c = seq[0][1]
        for fr, cc in seq:
            if fr <= f:
                c = cc
        return c
    heroes = [_obj(n).name for n in (args.get("heroes") or [])] or \
        list(dict.fromkeys(n for c in ([c for _f, c in seq] if seq else [cam]) for n in _shot_targets(c)
                           if n in bpy.data.objects))
    if args.get("objects"):
        subjects = [_obj(n) for n in args["objects"]]
        others = []
    else:
        vis = [o for o in sc.objects if o.type == 'MESH' and o.visible_get() and not o.hide_render]
        subjects = [o for o in vis if o.name.startswith("ImagineArt cutout") or o.name.startswith("Car")
                    or o.name in heroes or _is_card(o) or o.get("ia_kind")]
        subjects += [bpy.data.objects[n] for n in heroes if bpy.data.objects[n] not in subjects]
        others = [o for o in vis if o not in subjects]
    frames = _frames_arg(args.get("frames") or ({"samples": max(5, 3 * len(seq))} if seq else None), sc)  # 3 per shot
    frame0 = sc.frame_current
    found = {}
    ev = {o.name: [] for o in subjects}          # per-frame subject problems, judged per mode after the loop
    st = {o.name: {"in": 0, "seen": 0, "cent": [], "miss": []} for o in subjects}
    track = []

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
            if seq:
                cam = live_cam(f)
            dg = bpy.context.evaluated_depsgraph_get()
            mw = cam.matrix_world
            cpos = mw.translation.copy()
            fwd = (mw.to_3x3() @ Vector((0, 0, -1))).normalized()
            right = (mw.to_3x3() @ Vector((1, 0, 0))).normalized()
            track.append((cpos, fwd, cam.data.lens))
            clip = cam.data.clip_start
            for o in subjects + others:
                is_subject = o in subjects
                try:
                    lo, hi = _corners([o])
                except ValueError:
                    continue
                selfnames = {d.name for d in _descendants(o)}
                root = o
                while root.parent is not None:
                    root = root.parent
                family = {d.name for d in _descendants(root)}
                centre = (lo + hi) / 2
                if is_subject:
                    st[o.name]["cent"].append(centre)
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
                    st[o.name]["miss"].append(f)
                    ev[o.name].append(("off_frame", f, 1.0,
                                       f"move {o.name} {mv.length:.1f} m to {_r(goal.to_2d(), 2)} (frame centre at "
                                       f"its depth), or aim the camera at it"))
                    continue
                if not in_frame:
                    continue
                if is_subject:
                    st[o.name]["in"] += 1
                    if cut:
                        edges = [n for n, c in (("left", x0 < -0.002), ("right", x1 > 1.002),
                                                ("bottom", y0 < -0.002), ("top", y1 > 1.002)) if c]
                        ev[o.name].append(("cut_off", f, round(pct, 2),
                                           f"{o.name} runs off the {'/'.join(edges) or 'near'} edge: move it inward "
                                           f"or pull the camera back (lower shot fill)"))
                    need = hero_min if o.name in heroes else min_pct
                    if pct < need:
                        k = math.sqrt(need / max(pct, 1e-3))
                        mv = depth - depth / k
                        ev[o.name].append(("hero_too_small" if o.name in heroes else "too_small", f,
                                           round(need - pct, 2),
                                           f"{o.name} fills {pct:.1f}% (needs {need:g}%): move it {mv:.1f} m toward "
                                           f"the camera or raise shot fill"))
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
                        st[o.name]["miss"].append(f)
                        occ = max(by, key=by.get)
                        olo, ohi = _corners([bpy.data.objects[occ]])
                        ors = [p.dot(right) for p in _box(olo, ohi)]
                        srs = [p.dot(right) for p in _box(lo, hi)]
                        sc_r, oc_r = sum(srs) / 8, sum(ors) / 8
                        if sc_r >= oc_r:
                            side, mv = "right", max(ors) - min(srs) + 0.2
                        else:
                            side, mv = "left", max(srs) - min(ors) + 0.2
                        tip = (f"move it {mv:.1f} m to the camera's {side}, or in front of {occ}" if mv <= 30
                               else f"move it in front of {occ} (toward the camera)")  # a city-wide joined mesh
                        ev[o.name].append(("hidden", f, round(frac, 2), f"{o.name} is {frac:.0%} hidden behind {occ}: {tip}"))
                    else:
                        st[o.name]["seen"] += 1
                g = _ground_below(o, lo, hi, dg, sc, family) if _grounded_kind(o, subjects) else None
                if g is not None:
                    gap = _true_bottom(family, dg, lo.z) - g  # real vertices: a spinning wheel's box dips below
                    if gap > 0.05:
                        note(o, "floating", f, round(gap, 3),
                             f"lower {o.name} {gap:.2f} m to the ground (bottom at z={g:.2f})")
                    elif gap < -0.10:
                        note(o, "buried", f, round(-gap, 3),
                             f"raise {o.name} {-gap:.2f} m to the ground (bottom at z={g:.2f})")
    finally:
        sc.frame_set(frame0)

    c0 = track[0] if track else None
    cam_moves = any((p - c0[0]).length > 0.05 or fw.angle(c0[1], 0) > 0.005 or abs(ln - c0[2]) > 0.01
                    for p, fw, ln in track)
    seen_rep, shot_names = {}, []
    nf = max(1, len(frames))
    for o in subjects:
        s, is_hero = st[o.name], o.name in heroes
        moves = any((c - s["cent"][0]).length > 0.25 for c in s["cent"])
        m = mode if mode != "auto" else ("shot" if cam_moves or moves else "strict")
        frac = s["seen"] / nf
        seen_rep[o.name] = round(frac, 2)
        evs = ev[o.name]
        if m == "strict":
            for e in evs:
                note(o, *e)
            continue
        shot_names.append(o.name)
        need = hero_seen if is_hero else min_seen
        if frac < need - 1e-9:
            offs = [e for e in evs if e[0] == "off_frame"]
            hids = [e for e in evs if e[0] == "hidden"]
            why = hids[len(hids) // 2][3] if len(hids) > len(offs) else (offs[len(offs) // 2][3] if offs else "")
            kind = "hero_not_seen" if is_hero else "rarely_seen"
            found[(o.name, kind)] = {
                "object": o.name, "problem": kind, "frames": s["miss"], "value": round(need - frac, 2),
                "fix": f"{o.name} is in view {frac:.0%} of the shot (needs {need:.0%}): " +
                       (why or "move it into the camera's path") + "; or run place_in_view"}
        for kind in ("cut_off", "too_small", "hero_too_small"):
            es = [e for e in evs if e[0] == kind]
            # heroes must hold size on every in-frame frame; a passer-by is cut off as it enters and leaves, so it
            # is flagged only when it is never shown whole (or never big enough) while in frame
            if es and (is_hero or len(es) >= max(1, s["in"])):
                for e in es:
                    note(o, *e)
    rows = sorted(found.values(), key=lambda r: (r["object"], r["problem"]))
    res = {"pass": not rows, "camera": cam.name if not seq else [c.name for _f, c in seq], "frames": frames, "checked": len(subjects) + len(others),
           "subjects": [o.name for o in subjects][:50], "heroes": heroes, "mode": mode, "camera_moves": cam_moves,
           "seen": dict(list(seen_rep.items())[:50]), "problems": rows, "fixes": [r["fix"] for r in rows]}
    if shot_names and mode == "auto" and len(shot_names) < len(subjects):
        res["shot_mode"] = shot_names[:50]
    return res


# ---------------- place_in_view ----------------
TRACKERS = {'LOCKED_TRACK', 'TRACK_TO', 'DAMPED_TRACK'}
MOTION_REST = "ia_motion_rest"   # motion.py's stored rest pose (local location)


def _loc_fcurves(o):
    return {fc.array_index: fc for fc in _fcurves(o) if fc.data_path == "location"}


def _shift(o, delta):
    """Move an object by a world-space delta; an animated one has its whole location path moved."""
    dl = delta.copy()
    if o.parent:
        dl = (o.parent.matrix_world @ o.matrix_parent_inverse).to_3x3().inverted() @ delta
    fcs = _loc_fcurves(o)
    for i in range(3):
        fc = fcs.get(i)
        if fc is None:
            o.location[i] += dl[i]
            continue
        for kp in fc.keyframe_points:
            kp.co[1] += dl[i]
            kp.handle_left[1] += dl[i]
            kp.handle_right[1] += dl[i]
        fc.update()
    rest = o.get(MOTION_REST)
    if rest:  # keep motion.py's rest pose in step so a later walk re-run starts from here
        r = rest.to_dict() if hasattr(rest, "to_dict") else dict(rest)
        r["loc"] = [float(r["loc"][i]) + dl[i] for i in range(3)]
        o[MOTION_REST] = r
    return bool(fcs)


class _Proj:
    """Fast world -> camera-view (0..1, depth) for the camera at the current frame (perspective)."""

    def __init__(self, sc, cam):
        self.m = cam.matrix_world.normalized().inverted()
        fr = cam.data.view_frame(scene=sc)
        self.d0 = -fr[0].z
        self.x0, self.x1 = min(v.x for v in fr), max(v.x for v in fr)
        self.y0, self.y1 = min(v.y for v in fr), max(v.y for v in fr)
        self.pos = cam.matrix_world.translation.copy()
        self.right = (cam.matrix_world.to_3x3() @ Vector((1, 0, 0))).normalized()

    def __call__(self, p):
        v = self.m @ p
        z = -v.z
        if z <= 1e-4:
            return None
        return ((v.x / z * self.d0 - self.x0) / (self.x1 - self.x0),
                (v.y / z * self.d0 - self.y0) / (self.y1 - self.y0), z)


def place_in_view(args):
    """args: {objects: [card or mesh names], near: hero name, camera?, frames?: [start, end] (the shot), side?:
    "left"|"right"|"both", band?: [3, 15] m from the hero, ground?: true, along?: [x, y] street direction (default:
    the hero's motion, else the camera's view), face?: true (cards that track another camera are turned to this
    one), spacing?: 1.5 m, samples?: 9, min_pct?: 0.5 (% of the frame an object
    must cover for a frame to count as seen)}. Finds spots on walkable ground near
    the hero (pavement, slightly above the road, preferred) that the camera sees for most of the shot, not hidden by
    the hero or each other and not covering the hero, spaced apart, and moves the objects there. A walker's whole
    path is moved so it passes the spot at mid-shot."""
    sc = bpy.context.scene
    names = args.get("objects") or []
    names = [names] if isinstance(names, str) else list(names)
    if not names:
        raise ValueError("place_in_view needs objects: [names]")
    obs = [_obj(n) for n in names]
    if not args.get("near"):
        raise ValueError("place_in_view needs near: the hero object's name")
    hero = _obj(args["near"])
    if hero in obs:
        raise ValueError(f"{hero.name} is the hero: leave it out of objects")
    cam = _camera(args.get("camera"))
    if args.get("frames"):
        start, end = int(args["frames"][0]), int(args["frames"][-1])
    else:
        try:
            meta = json.loads(cam.get("ia_shot", "{}"))
            start, end = int(meta["start"]), int(meta["end"])
        except Exception:
            start, end = sc.frame_start, sc.frame_end
    side = str(args.get("side", "both")).lower()
    if side not in ("left", "right", "both"):
        raise ValueError("side must be left, right or both")
    band = args.get("band") or [3, 15]
    bmin, bmax = float(band[0]), float(band[1])
    if not 0 <= bmin < bmax:
        raise ValueError("band is [min_m, max_m] with min < max")
    ground = bool(args.get("ground", True))
    spacing = float(args.get("spacing", 1.5))
    min_pct = float(args.get("min_pct", 0.5))
    n = max(3, min(25, int(args.get("samples", 9))))
    fm = round((start + end) / 2)
    frames = sorted({round(start + (end - start) * i / (n - 1)) for i in range(n)} | {fm})
    frame0 = sc.frame_current
    hnames = {d.name for d in _descendants(hero)}
    cards = {o.name for o in sc.objects if any(c.type in TRACKERS for c in o.constraints)}
    retarget = {}
    if args.get("face", True):   # a card that faces another camera is edge-on to this one: turn it to this one
        for o in obs:
            for c in o.constraints:
                if c.type in TRACKERS and c.target is not None and c.target.type == 'CAMERA' and c.target != cam:
                    retarget[o.name] = c.target.name
                    c.target = cam
    mine = {d.name for o in obs for d in _descendants(o)}

    # pass 1: hero, camera and each object's footprint per sampled frame
    hero_at, anchor, size, half, projs = {}, {o.name: {} for o in obs}, {}, {}, {}
    try:
        for f in frames:
            sc.frame_set(f)
            hero_at[f] = _corners([hero])
            projs[f] = _Proj(sc, cam)
            for o in obs:
                lo, hi = _corners([o])
                anchor[o.name][f] = Vector(((lo.x + hi.x) / 2, (lo.y + hi.y) / 2, lo.z))
                if f == fm:
                    size[o.name] = (hi.z - lo.z, max(hi.x - lo.x, hi.y - lo.y))
                    half[o.name] = ((hi.x - lo.x) / 2, (hi.y - lo.y) / 2)
        sc.frame_set(fm)
        dg = bpy.context.evaluated_depsgraph_get()
        hlo, hhi = hero_at[fm]
        road = _ground_below(hero, hlo, hhi, dg, sc, hnames)
        road = hlo.z if road is None else road
        c0 = (hero_at[frames[0]][0] + hero_at[frames[0]][1]) / 2
        c1 = (hero_at[frames[-1]][0] + hero_at[frames[-1]][1]) / 2
        if args.get("along"):
            along = Vector((float(args["along"][0]), float(args["along"][1]), 0))
        elif (c1 - c0).to_2d().length > 0.5:
            along = c1 - c0
        else:
            along = cam.matrix_world.to_3x3() @ Vector((0, 0, -1))
        along.z = 0
        along = Vector((1, 0, 0)) if along.length < 1e-6 else along.normalized()
        left = Z.cross(along).normalized()
        hw = min(hhi.x - hlo.x, hhi.y - hlo.y) / 2
        path = [((a + b) / 2).to_2d() for a, b in hero_at.values()]

        def lane_dist(q):
            best = 1e9
            for a, b in zip(path, path[1:] or path):
                ab = b - a
                t = 0.0 if ab.length < 1e-9 else max(0.0, min(1.0, (q - a).dot(ab) / ab.length_squared))
                best = min(best, (q - (a + ab * t)).length)
            return best

        # candidates: rings around the hero at a few sampled frames, on walkable ground, not in its lane
        cands, seen_xy = [], set()
        centres = [(hero_at[f][0] + hero_at[f][1]) / 2 for f in frames[::2]]
        step = max(1.0, (bmax - bmin) / 8)
        skip_down = mine | hnames | cards
        gcache = {}

        def ground_at(x, y):
            """Z of walkable ground (facing up, within 1 m of the road) at x, y, or None."""
            key = (round(x * 4), round(y * 4))
            if key not in gcache:
                o_, gz = Vector((x, y, road + 2.5)), None
                for _ in range(20):
                    ok, loc, nrm, _i, hit, _m = sc.ray_cast(dg, o_, Vector((0, 0, -1)), distance=6.0)
                    if not ok:
                        break
                    if hit is not None and hit.name not in skip_down:
                        if nrm.z > 0.7 and abs(loc.z - road) < 1.0:
                            gz = loc.z
                        break
                    o_ = loc - Vector((0, 0, 0.02))
                gcache[key] = gz
            return gcache[key]

        for C in centres:
            r = bmin
            while r <= bmax + 1e-6:
                for ang in range(0, 360, 15):
                    a = math.radians(ang)
                    off = along * (r * math.cos(a)) + left * (r * math.sin(a))
                    lat = off.dot(left)
                    if (side == "left" and lat < 0.5) or (side == "right" and lat > -0.5):
                        continue
                    q = C + off
                    key = (round(q.x / 0.75), round(q.y / 0.75))
                    if key in seen_xy:
                        continue
                    seen_xy.add(key)
                    if lane_dist(q.to_2d()) < hw + 1.2:
                        continue
                    # inside a building? the hero's eye line must reach the spot
                    eye = Vector((C.x, C.y, road + 1.0))
                    if _first_hit(sc, dg, eye, Vector((q.x, q.y, road + 1.0)), skip_down) is not None:
                        continue
                    gz, pave = road, False
                    if ground:
                        gz = ground_at(q.x, q.y)
                        if gz is None:
                            continue
                        pave = gz > road + 0.05
                    cands.append({"p": Vector((q.x, q.y, gz)), "pave": pave, "lat": lat})
                r += step
        if not cands:
            raise RuntimeError(f"no walkable ground within {bmin:g}-{bmax:g} m of {hero.name}: widen band or pass "
                               f"ground: false")

        # per object: which spots it may take. Walkers keep to one ground height along their whole path (no
        # floating off a kerb); people and props take the pavement when there is one; fast movers (> 3 m/s, a
        # card car) take road level. Distance = closest approach to the hero over the shot.
        dur = max(1e-6, (frames[-1] - frames[0]) / (sc.render.fps / sc.render.fps_base))
        hc = {f: (hero_at[f][0] + hero_at[f][1]) / 2 for f in frames}
        valid, near_d, kind = {}, {}, {}
        for o in obs:
            an = anchor[o.name]
            travel = (an[frames[-1]] - an[frames[0]]).to_2d().length
            fast = travel / dur > 3.0
            walker = max((an[f] - an[fm]).to_2d().length for f in frames) > 0.3
            kind[o.name] = "traffic" if fast else "walker" if walker else "static"
            ok_c, nd = [], {}
            for ci, c in enumerate(cands):
                if ground and walker:
                    gs = [ground_at(c["p"].x + (an[f] - an[fm]).x, c["p"].y + (an[f] - an[fm]).y) for f in frames]
                    if any(g_ is None or abs(g_ - c["p"].z) > 0.08 for g_ in gs):
                        continue
                ok_c.append(ci)
                nd[ci] = min(((c["p"] + an[f] - an[fm]) - hc[f]).to_2d().length for f in frames)
            want = [ci for ci in ok_c if cands[ci]["pave"] != fast]
            valid[o.name] = set(want or ok_c)
            near_d[o.name] = nd

        # pass 2: per frame, each object at each candidate: in frame (any part), not hidden (frame_check's rule:
        # under half of 5 body points blocked), cut off, standing in front of the hero
        score = {o.name: [[0, 0, 0, 0] for _ in cands] for o in obs}   # [seen, covers hero, cut off, in frame]
        rects = {o.name: [{} for _ in cands] for o in obs}           # frame -> screen box + depth, in frame
        for f in frames:
            sc.frame_set(f)
            dg = bpy.context.evaluated_depsgraph_get()
            pj = projs[f]
            hlo, hhi = hero_at[f]
            hv = [pj(c) for c in _box(hlo, hhi)]
            hv = [v for v in hv if v is not None]
            hx = (min(v[0] for v in hv), max(v[0] for v in hv), min(v[1] for v in hv), max(v[1] for v in hv),
                  min(v[2] for v in hv)) if hv else None
            rt = pj.right
            for o in obs:
                h, w = size[o.name]
                rel = anchor[o.name][f] - anchor[o.name][fm]
                rel.z = 0
                if o.name in cards:   # a card turns to the camera: its width is across the view
                    ext = [rt * (sx * w / 2) + Vector((0, 0, sz * h)) for sx in (-1, 1) for sz in (0, 1)]
                else:
                    ex, ey = half[o.name]
                    ext = [Vector((sx * ex, sy * ey, sz * h)) for sx in (-1, 1) for sy in (-1, 1) for sz in (0, 1)]
                body = [Vector((0, 0, h / 2))] + [rt * (sx * w * 0.35) + Vector((0, 0, sz * h))
                                                  for sx in (-1, 1) for sz in (0.15, 0.85)]
                for ci, c in enumerate(cands):
                    if ci not in valid[o.name]:
                        continue
                    base = c["p"] + rel
                    ev = [pj(base + e) for e in ext]
                    if any(v is None for v in ev):
                        continue
                    x0, x1 = min(v[0] for v in ev), max(v[0] for v in ev)
                    y0, y1 = min(v[1] for v in ev), max(v[1] for v in ev)
                    if x1 <= 0 or x0 >= 1 or y1 <= 0 or y0 >= 1:
                        continue
                    sco = score[o.name][ci]
                    rects[o.name][ci][f] = (x0, x1, y0, y1, ev[0][2])
                    sco[3] += 1
                    vis = blocked = 0
                    for b in body:
                        q = base + b
                        v = pj(q)
                        if v is None or not (0 <= v[0] <= 1 and 0 <= v[1] <= 1):
                            continue
                        vis += 1
                        blocked += _first_hit(sc, dg, pj.pos, q, mine) is not None
                    pct = max(0.0, min(x1, 1) - max(x0, 0)) * max(0.0, min(y1, 1) - max(y0, 0)) * 100
                    if vis and blocked / vis < 0.5 and pct >= min_pct:   # frame_check's hidden + too_small
                        sco[0] += 1
                    if x0 < 0 or x1 > 1 or y0 < 0 or y1 > 1:
                        sco[2] += 1
                    vc = pj(base + body[0])
                    if hx and vc and hx[0] - 0.02 < vc[0] < hx[1] + 0.02 and vc[1] < hx[3] and vc[2] < hx[4]:
                        sco[1] += 1      # stands in front of the hero

        # assign: the object whose best free spot is worst goes first (so one walker doesn't take every good
        # spot); spots must be spaced from earlier picks in the world and on screen at mid-shot
        nf = len(frames)
        pjm = projs[fm]
        picks, out, left_obs = [], {}, list(obs)

        def overlaps(ra, rb):
            """Frames where two placed things overlap on screen by over a third of the narrower one."""
            n_ = 0
            for f, a in ra.items():
                b = rb.get(f)
                if b is None:
                    continue
                ox = min(a[1], b[1]) - max(a[0], b[0])
                oy = min(a[3], b[3]) - max(a[2], b[2])
                if ox > min(a[1] - a[0], b[1] - b[0]) / 3 and oy > 0:
                    n_ += 1
            return n_

        def best_for(o):
            h, w = size[o.name]
            best = None
            for ci, c in enumerate(cands):
                if ci not in valid[o.name]:
                    continue
                sn, cov, cut, inf = score[o.name][ci]
                if picks:   # one in front of another hides it: count those frames against both
                    sn -= sum(overlaps(rects[o.name][ci], q["rects"]) for q in picks)
                if any((c["p"] - q["p"]).to_2d().length < max(spacing, (w + q["w"]) / 2 + 0.4) for q in picks):
                    continue
                vm = pjm(c["p"] + Vector((0, 0, h * 0.5)))
                if vm and any(q["x"] is not None and abs(vm[0] - q["x"]) < 0.04 for q in picks):
                    continue
                whole = not (inf and cut >= inf)   # never shown whole: frame_check flags that
                val = (sn * (1.0 if whole else 0.4) - 0.8 * cov - 0.1 * cut) / nf - 0.004 * near_d[o.name][ci]
                if side == "both" and picks:   # spread both sides of the street
                    val += 0.03 * (1 if (c["lat"] > 0) != (picks[-1]["lat"] > 0) else 0)
                if best is None or val > best[0]:
                    best = (val, ci, vm)
            return best

        while left_obs:
            bests = [(best_for(o), o) for o in left_obs]
            none = [o for b_, o in bests if b_ is None]
            for o in none:
                out[o.name] = {"object": o.name, "note": "no free spot left: widen band or lower spacing"}
                left_obs.remove(o)
            bests = [(b_, o) for b_, o in bests if b_ is not None]
            if not bests:
                break
            best, o = min(bests, key=lambda t: t[0][0])
            left_obs.remove(o)
            h, w = size[o.name]
            c = cands[best[1]]
            picks.append({"p": c["p"], "w": w, "x": best[2][0] if best[2] else None, "lat": c["lat"],
                          "rects": rects[o.name][best[1]]})
            a = anchor[o.name][fm]
            delta = Vector((c["p"].x - a.x, c["p"].y - a.y, (c["p"].z - a.z) if ground else 0.0))
            walker = _shift(o, delta)
            out[o.name] = {"object": o.name, "at": _r(c["p"], 2), "moved_m": round(delta.length, 2),
                           "walker": walker, "pavement": c["pave"], "side": "left" if c["lat"] > 0 else "right",
                           "from_hero_m": round(near_d[o.name][best[1]], 1), "kind": kind[o.name],
                           "planned_seen": round(score[o.name][best[1]][0] / nf, 2)}
            if o.name in retarget:
                out[o.name]["faces_camera_was"] = retarget[o.name]
            sn_, _cv, cut_, inf_ = score[o.name][best[1]]
            if sn_ / nf < 0.25:
                out[o.name]["note"] = ("the best spot is in view under 25% of the shot: the camera passes it "
                                       "quickly; widen band, use a wider lens, or walk it the hero's way")
            elif inf_ and cut_ >= inf_:
                out[o.name]["note"] = ("never shown whole from this camera (too tall or too close for the framing): "
                                       "try the other side, a lower fill or a wider lens")
        out = [out[o.name] for o in obs if o.name in out]
    finally:
        sc.frame_set(frame0)
    placed = [r["object"] for r in out if "at" in r]
    chk = frame_check({"camera": cam.name, "objects": placed, "frames": frames, "mode": "shot",
                       "heroes": [hero.name]}) if placed else {"seen": {}, "problems": [], "pass": True}
    for r in out:
        if r["object"] in chk["seen"]:
            r["seen"] = chk["seen"][r["object"]]
    return {"placed": out, "frames": [start, end], "samples": frames, "along": _r(along.to_2d(), 3),
            "road_z": round(road, 3), "candidates": len(cands),
            "check": {"pass": chk["pass"], "problems": chk["problems"][:8]}}


# ---------------- render helpers ----------------
class _Keep:
    """Set attributes and put every original value back, in the order first changed."""

    def __init__(self):
        self.saved, self.seen = [], set()

    def keep(self, owner, attr):
        k = (owner.as_pointer() if hasattr(owner, "as_pointer") else id(owner), attr)
        if k not in self.seen:
            self.seen.add(k)
            self.saved.append((owner, attr, getattr(owner, attr)))

    def set(self, owner, attr, value):
        self.keep(owner, attr)
        setattr(owner, attr, value)

    def keep_output(self, sc):
        """Remember the whole output format before any of it changes: picking another file type also changes the colour
        mode and depth. They go back in this order, because the file type decides which values the rest can have."""
        im, ff = sc.render.image_settings, sc.render.ffmpeg
        for owner, attrs in ((im, ("media_type", "file_format", "color_mode", "color_depth", "exr_codec")),
                             (ff, ("format", "codec", "constant_rate_factor", "audio_codec"))):
            for attr in attrs:
                if hasattr(owner, attr):
                    self.keep(owner, attr)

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
    k.keep_output(sc)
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
    tiles, paths, temp, angle_notes = [], [], None, []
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
            dg = bpy.context.evaluated_depsgraph_get()
            skip = {d.name for o in objs for d in _descendants(o)} | {temp.name}
            el = math.radians(20)
            for i, az in enumerate((0, 90, 180, 270)):
                placed = None
                # the planned view first; if a wall is between the target and the camera, pull in to just in
                # front of it (target still fits) or swing round to the nearest clear direction
                for daz in (0, 15, -15, 30, -30, 45, -45, 60, -60, 90, -90):
                    a = math.radians(az + 35 + daz)
                    hdir = Vector((math.sin(a), -math.cos(a), 0))
                    pos_of = lambda d, h=hdir: aim + d * (math.cos(el) * h + math.sin(el) * Z)  # noqa: E731
                    d = _solve(pts, aim, pos_of, th, tv, 0.5)
                    hit = _first_hit(sc, dg, aim, pos_of(d), skip)
                    if hit is None:
                        placed = (pos_of(d), daz, "clear" if daz == 0 else f"turned {daz:+d} deg (view blocked)")
                        break
                    d_fit = _solve(pts, aim, pos_of, th, tv, 0.92)
                    dd = hit[0] - max(0.3, 0.04 * hit[0])
                    if dd >= d_fit:
                        placed = (pos_of(dd), daz, f"moved in {d - dd:.1f} m in front of {hit[1]}" +
                                  (f", turned {daz:+d} deg" if daz else ""))
                        break
                view = {"view": f"A{i + 1}", "azimuth": az + 35}
                if placed is None:
                    view["note"] = "skipped: no clear view of the target from this side"
                    angle_notes.append(view)
                    continue
                pos, daz, why = placed
                temp.location = pos
                _set_euler(temp, (aim - pos).to_track_quat('-Z', 'Y').to_euler())
                view.update(azimuth=az + 35 + daz, note=why, at=_r(pos, 2))
                angle_notes.append(view)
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
            "angles": angle_notes,
            "check": {"pass": chk["pass"], "seen": chk["seen"], "problems": chk["problems"][:12],
                      "fixes": chk["fixes"][:12]}}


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
        k.keep_output(sc)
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
    "place_in_view": (place_in_view, "edit"),
    "review": (review, "file"),
    "render_video": (render_video, "file"),
}
