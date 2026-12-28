# SPDX-License-Identifier: GPL-3.0-or-later
"""Make things move (main thread only). Commands for agents, same shape as commands.py: fn(args) -> small dict.

- drive: a car (usually ONE mesh from ImagineArt) along a smoothed street path at a real speed, heading on the
  tangent, snapped to the ground, with optional wheel spin and body motion (bob, pitch on accel/brake, roll in turns).
- walk: people (cutout cards or meshes) along a path at walking pace with a footstep bob and a small sway. Cards keep
  their LOCKED_TRACK to the camera: walk only keys location.
- spin: a product turntable that loops seamlessly (the last key sits one frame past the end).
- crowd: linked duplicates of cards walking both ways along a pavement line or across an area.

Everything is baked into keyframes (one per frame, linear) on the object's action, so it survives save, reload and
render with no handlers or drivers. Blender 5.x has no Action.fcurves: keys go through the slot's channelbag.
Re-running a command on an object replaces the motion it wrote before (the rest pose is stored on the object).
"""
import math
import random

import bpy
from mathutils import Euler, Matrix, Quaternion, Vector

try:
    from bpy_extras import anim_utils
except Exception:  # pragma: no cover
    anim_utils = None

REST = "ia_motion_rest"      # custom prop: the object's pose before we first moved it
KIND = "ia_motion"           # custom prop: which command moved it
AXES = {"+X": Vector((1, 0, 0)), "-X": Vector((-1, 0, 0)), "+Y": Vector((0, 1, 0)), "-Y": Vector((0, -1, 0))}
TRACKERS = {'LOCKED_TRACK', 'TRACK_TO', 'DAMPED_TRACK'}


# ---------------- small helpers ----------------
def _obj(name):
    o = bpy.data.objects.get(name) if isinstance(name, str) else None
    if o is None:
        near = [n for n in bpy.data.objects.keys() if str(name).lower() in n.lower()][:5]
        raise KeyError(f"no object named {name!r}" + (f" (did you mean {near}?)" if near else ""))
    return o


def _pts(v, what="points"):
    if not isinstance(v, (list, tuple)) or len(v) < 2:
        raise ValueError(f"{what} must be a list of at least 2 [x, y, z] points")
    out = []
    for p in v:
        if not (isinstance(p, (list, tuple)) and len(p) in (2, 3)):
            raise ValueError(f"each of {what} must be [x, y, z] (or [x, y])")
        out.append(Vector((float(p[0]), float(p[1]), float(p[2]) if len(p) == 3 else 0.0)))
    return out


def _fps():
    r = bpy.context.scene.render
    return r.fps / (r.fps_base or 1.0)


def _rest(o):
    """The pose before we first moved it: location, rotation matrix, bottom offset (origin z - lowest point)."""
    st = o.get(REST)
    if st:
        return Vector(st["loc"]), Matrix([st["rot"][0:3], st["rot"][3:6], st["rot"][6:9]]), float(st["bottom"])
    rot = o.matrix_basis.to_3x3().normalized()
    lo = 0.0
    if o.type in {'MESH', 'CURVE', 'FONT', 'SURFACE', 'META'}:
        m = Matrix.LocRotScale(None, rot, o.scale)
        lo = min((m @ Vector(c)).z for c in o.bound_box)
    o[REST] = {"loc": list(o.location), "rot": [x for row in rot for x in row], "bottom": -lo}
    return o.location.copy(), rot, -lo


def _channelbag(o):
    ad = o.animation_data or o.animation_data_create()
    act = ad.action
    if act is None:
        act = bpy.data.actions.new(f"{o.name} motion")
        ad.action = act
    if ad.action_slot is None:
        slot = next((s for s in act.slots if s.target_id_type == 'OBJECT'), None) or \
            act.slots.new(id_type='OBJECT', name=o.name)
        ad.action_slot = slot
    if anim_utils is not None and hasattr(anim_utils, "action_ensure_channelbag_for_slot"):
        return anim_utils.action_ensure_channelbag_for_slot(act, ad.action_slot)
    return act  # Blender < 4.4: legacy action, .fcurves lives on it


def _clear(o, paths):
    """Remove our earlier keys on these data paths (idempotent re-runs)."""
    ad = o.animation_data
    if not ad or not ad.action:
        return
    cb = _channelbag(o)
    for fc in [fc for fc in cb.fcurves if fc.data_path in paths]:
        cb.fcurves.remove(fc)


def _keys(o, path, index, frames, values, cycle=False):
    cb = _channelbag(o)
    fc = cb.fcurves.find(path, index=index)
    if fc is not None:
        cb.fcurves.remove(fc)
    fc = cb.fcurves.new(path, index=index)
    fc.keyframe_points.add(len(frames))
    co = []
    for f, v in zip(frames, values):
        co += [float(f), float(v)]
    fc.keyframe_points.foreach_set("co", co)
    for k in fc.keyframe_points:
        k.interpolation = 'LINEAR'
    if cycle:
        m = fc.modifiers.new('CYCLES')
        m.mode_before = m.mode_after = 'REPEAT_OFFSET'
    fc.update()
    return fc


def _key_vec(o, path, frames, vecs, cycle=False, n=3):
    for i in range(n):
        _keys(o, path, i, frames, [v[i] for v in vecs], cycle)


def _extend_end(end):
    sc = bpy.context.scene
    if end > sc.frame_end:
        sc.frame_end = int(math.ceil(end))
        return True
    return False


def _touching(dg, p, ignored):
    """(z, name) of a surface within 2 mm of p, or None. An object standing on it hides it from a scene ray."""
    up = Vector((0, 0, 0.002))
    for o in bpy.context.scene.objects:
        if o.type != 'MESH' or ignored(o) or not o.visible_get():
            continue
        ev = o.evaluated_get(dg)
        inv = ev.matrix_world.inverted_safe()
        a, b = inv @ (p + up), inv @ (p - up)
        if (b - a).length > 0:
            hit, q, _n, _i = ev.ray_cast(a, b - a, distance=(b - a).length)
            if hit:
                return (ev.matrix_world @ q).z, o.name
    return None


def surface_under(at, ignored):
    """(z, name) of the surface that something at `at` stands on, or None. ignored(object) -> True for what does not
    count. Under a roof, a ceiling or a bridge it is the floor below; when `at` is inside the ground (the nearest
    surface above it faces up) it is the top of that ground."""
    sc = bpy.context.scene
    dg = bpy.context.evaluated_depsgraph_get()
    origin = Vector((at.x, at.y, at.z + 50.0))
    buried = None
    for _ in range(64):
        hit, p, n, _i, ob, _m = sc.ray_cast(dg, origin, Vector((0, 0, -1)), distance=500.0)
        if not hit:
            break
        found = (p.z, ob.name)
        if ignored(ob.original):
            found = _touching(dg, p, ignored) if n.z < 0 and p.z <= at.z + 0.01 else None
        if found and found[0] <= at.z + 0.01:
            return buried or found
        if found:
            buried = found if n.z > 0 else None
        origin = p - Vector((0, 0, 1e-3))
    return buried


def _ground(o_skip, p, fallback):
    """Height of the surface under p, skipping the moving objects themselves."""
    on = surface_under(p, lambda o: o in o_skip or o.name.startswith("IA Path "))
    return on[0] if on else fallback


# ---------------- paths ----------------
def _fillet(pts, radius, closed=False):
    """Polyline with rounded corners (quadratic Bezier through each corner), densely sampled."""
    n = len(pts)
    if n < 2:
        return list(pts)
    seq = pts + [pts[0], pts[1]] if closed else pts
    out = [] if closed else [pts[0].copy()]
    rng = range(1, len(seq) - 1)
    for i in rng:
        a, p, b = seq[i - 1], seq[i], seq[i + 1]
        d1, d2 = (p - a), (b - p)
        l1, l2 = d1.length, d2.length
        if l1 < 1e-6 or l2 < 1e-6:
            continue
        ang = d1.normalized().angle(d2.normalized(), 0.0)
        if ang < math.radians(2):
            out.append(p.copy())
            continue
        t = min(radius * math.tan(ang / 2), 0.45 * l1, 0.45 * l2)
        t1, t2 = p - d1.normalized() * t, p + d2.normalized() * t
        steps = max(4, int(ang / math.radians(5)))
        for k in range(steps + 1):
            u = k / steps
            out.append((1 - u) ** 2 * t1 + 2 * (1 - u) * u * p + u * u * t2)
    if closed:
        out.append(out[0].copy())
    else:
        out.append(pts[-1].copy())
    return out


def _densify(poly, step=0.25):
    out = [poly[0]]
    for a, b in zip(poly, poly[1:]):
        L = (b - a).length
        k = max(1, int(L / step))
        for j in range(1, k + 1):
            out.append(a.lerp(b, j / k))
    return out


class Path:
    """Arc-length parameterised polyline: pos(s), tangent(s), curvature sign/size."""

    def __init__(self, poly, closed=False):
        self.p = [poly[0]] + [b for a, b in zip(poly, poly[1:]) if (b - a).length > 1e-6]
        self.s = [0.0]
        for a, b in zip(self.p, self.p[1:]):
            self.s.append(self.s[-1] + (b - a).length)
        self.length = self.s[-1]
        self.closed = closed

    def _wrap(self, s):
        if self.closed and self.length > 0:
            return s % self.length
        return min(max(s, 0.0), self.length)

    def pos(self, s):
        s = self._wrap(s)
        lo, hi = 0, len(self.s) - 1
        while hi - lo > 1:
            mid = (lo + hi) // 2
            if self.s[mid] <= s:
                lo = mid
            else:
                hi = mid
        seg = self.s[hi] - self.s[lo]
        u = 0.0 if seg <= 0 else (s - self.s[lo]) / seg
        return self.p[lo].lerp(self.p[hi], u)

    def tangent(self, s, eps=0.6):
        if not self.closed and self.length > 2 * eps:  # centre the window inside the path (no flip at the ends)
            s = min(max(s, eps), self.length - eps)
        a, b = s - eps, s + eps
        if not self.closed:
            a, b = max(0.0, a), min(self.length, b)
        d = self.pos(b) - self.pos(a)
        return d.normalized() if d.length > 1e-9 else Vector((0, 1, 0))

    def turn(self, s, eps=1.5):
        """Signed curvature in the ground plane (+ = turning left), 1/m."""
        t1, t2 = self.tangent(s - eps), self.tangent(s + eps)
        a1, a2 = math.atan2(t1.y, t1.x), math.atan2(t2.y, t2.x)
        d = (a2 - a1 + math.pi) % (2 * math.pi) - math.pi
        return d / (2 * eps)


def _curve_points(name):
    c = _obj(name)
    if c.type != 'CURVE':
        raise ValueError(f"{name!r} is a {c.type.lower()}, not a curve: pass points instead")
    dg = bpy.context.evaluated_depsgraph_get()
    ev = c.evaluated_get(dg)
    me = ev.to_mesh()
    try:
        pts = [c.matrix_world @ v.co for v in me.vertices]
    finally:
        ev.to_mesh_clear()
    closed = bool(c.data.splines and c.data.splines[0].use_cyclic_u)
    if len(pts) < 2:
        raise ValueError(f"curve {name!r} has fewer than 2 points")
    return pts, closed


def _path_curve(name, poly):
    """A visible, non-rendering poly curve of the route, replaced on re-runs."""
    old = bpy.data.objects.get(name)
    if old is not None:
        data = old.data
        bpy.data.objects.remove(old)
        if data is not None and data.users == 0:
            bpy.data.curves.remove(data)
    cu = bpy.data.curves.new(name, 'CURVE')
    cu.dimensions = '3D'
    sp = cu.splines.new('POLY')
    step = max(1, len(poly) // 400)
    pts = poly[::step] + ([poly[-1]] if (len(poly) - 1) % step else [])
    sp.points.add(len(pts) - 1)
    for pt, v in zip(sp.points, pts):
        pt.co = (v.x, v.y, v.z, 1.0)
    ob = bpy.data.objects.new(name, cu)
    col = bpy.data.collections.get("IA Paths")
    if col is None:
        col = bpy.data.collections.new("IA Paths")
        bpy.context.scene.collection.children.link(col)
    col.objects.link(ob)
    ob.hide_render = True
    return ob


# ---------------- speed profile ----------------
def _profile(L, v, ease, accel=3.0):
    """Returns (duration_s, s(t), a(t)). Trapezoid velocity when ease, else constant."""
    if not ease or v <= 0:
        T = L / v if v > 0 else 0.0
        return T, (lambda t: min(L, v * t)), (lambda t: 0.0)
    ta = v / accel
    da = 0.5 * accel * ta * ta
    if 2 * da > L:  # never reaches full speed: triangle
        ta = math.sqrt(L / accel)
        v = accel * ta
        da = L / 2
    tc = (L - 2 * da) / v
    T = 2 * ta + tc

    def s(t):
        if t <= ta:
            return 0.5 * accel * t * t
        if t <= ta + tc:
            return da + v * (t - ta)
        u = min(t, T) - ta - tc
        return da + v * tc + v * u - 0.5 * accel * u * u

    def a(t):
        return accel if t < ta else (0.0 if t < ta + tc else (-accel if t < T else 0.0))
    return T, s, a


def _smooth(vals, k):
    if k <= 1:
        return vals
    out, n = [], len(vals)
    for i in range(n):
        lo, hi = max(0, i - k), min(n, i + k + 1)
        out.append(sum(vals[lo:hi]) / (hi - lo))
    return out


# ---------------- drive ----------------
def _forward_local(o, axis):
    if axis and axis != "auto":
        if axis not in AXES:
            raise ValueError(f"forward_axis must be one of {list(AXES)} or 'auto'")
        return AXES[axis].copy(), axis
    bb = [Vector(c) for c in o.bound_box]
    dx = (max(c.x for c in bb) - min(c.x for c in bb)) * abs(o.scale.x)
    dy = (max(c.y for c in bb) - min(c.y for c in bb)) * abs(o.scale.y)
    key = "+X" if dx > dy else "+Y"
    return AXES[key].copy(), key


STEER = "IA Steer "


def _wheel_in_car(w, o):
    """The wheel's parent space as a matrix in the car's local space, with any steering at rest (0)."""
    p = w.parent
    if p == o:
        return w.matrix_parent_inverse.copy()
    if p is not None and p.parent == o and p.name.startswith(STEER):
        return p.matrix_parent_inverse @ w.matrix_parent_inverse
    if p is None:
        return o.matrix_world.inverted()
    return o.matrix_world.inverted() @ p.matrix_world @ w.matrix_parent_inverse


def _front_wheels(o, wheels, fwd_local):
    """Wheels that steer: vehicle_rig names them 'IA Wheel <car> F..'; other wheels: the front-most axle by position."""
    if len(wheels) < 2:
        return []
    tag = f"IA Wheel {o.name} "
    if all(w.name.startswith(tag) for w in wheels):
        return [w for w in wheels if w.name[len(tag):].startswith("F")]
    f = fwd_local.normalized()
    pos = {w: (_wheel_in_car(w, o) @ w.location).dot(f) for w in wheels}
    hi, lo = max(pos.values()), min(pos.values())
    if hi - lo < 0.5:
        return []
    return [w for w in wheels if pos[w] >= hi - 0.15 * (hi - lo)]


def _steer_empty(o, w, m_old, B):
    """A parent empty 'IA Steer <wheel>' at the wheel centre whose local Z is the car's up: steering is its Z rotation,
    the wheel spins inside it about its own axle (yaw and spin never share an Euler, so no gimbal fight)."""
    name = (STEER + w.name)[:63]
    st = bpy.data.objects.get(name)
    if st is None or st.type != 'EMPTY':
        st = bpy.data.objects.new(name, None)
        st.empty_display_type, st.empty_display_size = 'ARROWS', 0.3
        for c in (o.users_collection or [bpy.context.scene.collection]):
            c.objects.link(st)
    st.parent = o
    centre = m_old @ w.location
    pi = Matrix.Translation(centre) @ B.to_4x4()
    st.matrix_parent_inverse = pi
    st.location = (0, 0, 0)
    w.parent = st
    w.matrix_parent_inverse = pi.inverted() @ m_old
    return st


def drive(args):
    """args: {object, points?: [[x,y,z],..] | path?: curve name, speed_kmh?: 30, start?, end?, forward_axis?,
    ground?: true, wheels?: [names], body?: true, ease?: false, loop?: false, corner_radius?: 6}"""
    o = _obj(args["object"])
    sc = bpy.context.scene
    loop = bool(args.get("loop", False))
    if args.get("path"):
        raw, closed = _curve_points(args["path"])
        loop = loop or closed
        poly = _densify(raw, 0.25)
        curve_name = args["path"]
    else:
        pts = _pts(args.get("points"), "points")
        poly = _densify(_fillet(pts, float(args.get("corner_radius", 6.0)), closed=loop), 0.25)
        curve_name = None
    path = Path(poly, closed=loop)
    if path.length < 0.01:
        raise ValueError("the path is too short to drive")
    if curve_name is None:
        curve_name = _path_curve(f"IA Path {o.name}"[:63], poly).name

    fps = _fps()
    start = float(args["start"]) if args.get("start") is not None else float(sc.frame_start)
    ease = bool(args.get("ease", False)) and not loop
    v = float(args.get("speed_kmh") or 30.0) / 3.6
    note = None
    if args.get("end") is not None:
        dur = (float(args["end"]) - start) / fps
        if dur <= 0:
            raise ValueError("end must be after start")
        if args.get("speed_kmh") is not None:
            note = "end given: speed fitted to the path length and duration"
        # solve the cruise speed that covers the path in dur
        if ease:
            lo, hi = 0.01, 200.0
            for _ in range(60):
                mid = (lo + hi) / 2
                (lo, hi) = (mid, hi) if _profile(path.length, mid, True)[0] > dur else (lo, mid)
            v = hi
        else:
            v = path.length / dur
    T, s_of, a_of = _profile(path.length, v, ease)
    end = start + T * fps
    extended = _extend_end(end if not loop else end - 1)

    # rest pose and heading reference
    loc0, rot0, bottom = _rest(o)
    if o.rotation_mode in {'QUATERNION', 'AXIS_ANGLE'}:
        o.rotation_mode = 'XYZ'
    fwd_local, fwd_key = _forward_local(o, args.get("forward_axis", "auto"))
    fwd_w = rot0 @ fwd_local
    a0 = math.atan2(fwd_w.y, fwd_w.x)
    ground = bool(args.get("ground", True))
    wheel_objs = [_obj(n) for n in (args.get("wheels") or [])]
    if wheel_objs:  # a rigged car stands on its tyres, which vehicle_rig cut out of the body mesh: not on the underbody
        Mr = Matrix.LocRotScale(None, rot0, o.scale)
        lo_w = []
        for w in wheel_objs:
            wl, wr, _ = _rest(w)
            Mw = _wheel_in_car(w, o) @ Matrix.LocRotScale(wl, wr, w.scale)
            lo_w += [(Mr @ (Mw @ Vector(c))).z for c in w.bound_box]
        bottom = max(bottom, -min(lo_w))
    skip = {o} | set(wheel_objs) | set(o.children_recursive)

    _clear(o, {"location", "rotation_euler", "delta_location", "delta_rotation_euler"})
    n = int(math.ceil(T * fps))
    frames = [start + i for i in range(n + 1)]
    if frames[-1] < end - 1e-6:
        frames.append(end)
    ts = [(f - start) / fps for f in frames]
    ss = [s_of(t) for t in ts]
    locs, rots, gz = [], [], []
    prev = None
    for s in ss:
        p = path.pos(s)
        z = _ground(skip, p, p.z) if ground else p.z
        gz.append(z)
        tan = path.tangent(s)
        yaw = math.atan2(tan.y, tan.x) - a0
        hz = math.hypot(tan.x, tan.y)
        slope = math.atan2(tan.z, hz) if not ground else 0.0
        R = Matrix.Rotation(yaw, 3, 'Z') @ rot0
        if abs(slope) > 1e-4:
            lat = Vector((0, 0, 1)).cross(Vector((tan.x, tan.y, 0)).normalized())
            R = Matrix.Rotation(-slope, 3, lat) @ R
        e = R.to_euler(o.rotation_mode, prev) if prev else R.to_euler(o.rotation_mode, Euler(o.rotation_euler))
        prev = e
        locs.append(Vector((p.x, p.y, z + bottom)))
        rots.append(e)
    if ground:  # pitch with the ground's slope, measured over a car length
        half = 2.25
        for i, s in enumerate(ss):
            pa, pb = path.pos(s - half), path.pos(s + half)
            if (pb - pa).length < 0.5:
                continue
            slope = math.atan2(_ground(skip, pb, pb.z) - _ground(skip, pa, pa.z), (pb - pa).length)
            if abs(slope) > 1e-3:
                tan = path.tangent(s)
                lat = Vector((0, 0, 1)).cross(Vector((tan.x, tan.y, 0)).normalized())
                rots[i] = (Matrix.Rotation(-slope, 3, lat) @ rots[i].to_matrix()).to_euler(o.rotation_mode, rots[i])
    _key_vec(o, "location", frames, locs, cycle=loop)
    _key_vec(o, "rotation_euler", frames, rots, cycle=loop)

    # body: bob + pitch on acceleration + roll in turns, on the delta channels (so they stack on the path motion)
    body = bool(args.get("body", True))
    up_l = rot0.inverted() @ Vector((0, 0, 1))
    lat_l = up_l.cross(fwd_local).normalized()      # +angle about it dips the nose
    if body:
        k = max(1, int(0.2 * fps))
        acc = _smooth([a_of(t) for t in ts], k)
        vel = [(ss[min(i + 1, len(ss) - 1)] - ss[max(i - 1, 0)]) / max(1e-6, ts[min(i + 1, len(ts) - 1)] - ts[max(i - 1, 0)])
               for i in range(len(ss))]
        lat_acc = _smooth([vel[i] ** 2 * path.turn(ss[i]) for i in range(len(ss))], k)
        rng = random.Random(o.name)
        corners = [Vector((c[0] * o.scale.x, c[1] * o.scale.y, c[2] * o.scale.z)) for c in o.bound_box]
        ph1, ph2 = rng.random() * 6.28, rng.random() * 6.28
        dl, dr = [], []
        for i, t in enumerate(ts):
            moving = min(1.0, vel[i] / 2.0)
            bob = moving * (0.006 * math.sin(2 * math.pi * 1.3 * t + ph1) + 0.004 * math.sin(2 * math.pi * 2.9 * t + ph2))
            pitch = max(-0.045, min(0.045, -math.radians(0.6) * acc[i]))
            roll = max(-0.05, min(0.05, math.radians(0.5) * lat_acc[i]))
            # Blender applies delta rotation OUTSIDE the main one (world/parent axes): conjugate the local tilt
            Rm = rots[i].to_matrix()
            D = Rm @ Matrix.Rotation(pitch, 3, lat_l) @ Matrix.Rotation(roll, 3, fwd_local) @ Rm.inverted()
            e = D.to_euler(o.rotation_mode, dr[-1] if dr else None) if dr else D.to_euler(o.rotation_mode)
            dr.append(e)
            low0 = min((Rm @ c).z for c in corners)
            low1 = min((D @ Rm @ c).z for c in corners)
            dl.append(Vector((0, 0, bob + (low0 - low1))))  # tilting never sinks the lowest point (the tyres)
        _key_vec(o, "delta_location", frames, dl)
        _key_vec(o, "delta_rotation_euler", frames, dr)
    else:
        o.delta_location = (0, 0, 0)
        o.delta_rotation_euler = (0, 0, 0)

    # wheels: spin about their own axle (the thinnest bbox axis) by distance / radius; front wheels also steer
    wheels_out = []
    for w in wheel_objs:
        if w.parent is None:
            mw = w.matrix_world.copy()
            w.parent = o
            w.matrix_parent_inverse = o.matrix_world.inverted()
            w.matrix_world = mw
    front = _front_wheels(o, wheel_objs, fwd_local)
    rel = {w: _wheel_in_car(w, o) for w in wheel_objs}   # wheel basis space -> car local space, steering at rest
    rear = [rel[w] @ w.location for w in wheel_objs if w not in front]
    steer_names = {}
    if front:
        up_n = up_l.normalized()
        f_n = (fwd_local - up_n * fwd_local.dot(up_n)).normalized()
        B = Matrix((f_n, up_n.cross(f_n), up_n)).transposed()   # columns: forward, left, up (car local)
        fpos = [rel[w] @ w.location for w in front]
        fa = sum((p.dot(f_n) for p in fpos)) / len(fpos)
        # wheelbase: front axle to the rear wheels' mean (a three-axle truck steers about its rear bogie)
        wb = (fa - sum(p.dot(f_n) for p in rear) / len(rear)) if rear else 0.0
        wb *= (Matrix.Diagonal(o.scale) @ f_n).length   # local -> metres (model_prep scales generated cars)
        if wb < 0.3:
            dims = [(max(c[i] for c in o.bound_box) - min(c[i] for c in o.bound_box)) * abs(o.scale[i]) for i in range(3)]
            wb = 0.6 * max(dims)
        look = 0.5 * wb   # curvature sampled ahead, at the middle of the wheelbase (the car's origin is near it)
        k = max(1, int(0.12 * fps))
        ang = _smooth([math.atan(wb * path.turn(s + look)) for s in ss], k)
        lim = math.radians(35.0)
        ang = [0.0 if abs(a) < 1e-4 else max(-lim, min(lim, a)) for a in ang]
        for w in front:
            st = _steer_empty(o, w, rel[w], B)
            _clear(st, {"rotation_euler"})
            st.rotation_mode = 'ZXY'   # steering is the Z channel alone (the empty's Z is the car's up)
            st.rotation_euler = (0, 0, 0)
            for i in range(3):
                _keys(st, "rotation_euler", i, frames if i == 2 else [frames[0]], ang if i == 2 else [0.0],
                      cycle=loop and i == 2)
            st[KIND] = "steer"
            steer_names[w] = st.name
            rel[w] = _wheel_in_car(w, o)
    for w in wheel_objs:
        _, wrot0, _ = _rest(w)
        bb = [Vector(c) for c in w.bound_box]
        wsc = w.matrix_world.to_scale()  # world size: a wheel under a scaled car (a generated model) is scaled too
        dims = [(max(c[i] for c in bb) - min(c[i] for c in bb)) * abs(wsc[i]) for i in range(3)]
        ax = dims.index(min(dims))
        radius = max(0.05, max(d for i, d in enumerate(dims) if i != ax) / 2)
        axle_local = Vector([1.0 if i == ax else 0.0 for i in range(3)])
        # direction the wheel must turn: omega ~ up x forward (in the car's frame)
        axle_in_car = rel[w].to_3x3() @ wrot0 @ axle_local
        sign = 1.0 if axle_in_car.dot(lat_l) >= 0 else -1.0
        # an Euler order whose FIRST axis is the axle: then spinning is one channel, free of gimbal lock
        w.rotation_mode = ("XYZ", "YXZ", "ZXY")[ax]
        e0 = wrot0.to_euler(w.rotation_mode)
        _clear(w, {"rotation_euler"})
        for i in range(3):
            if i == ax:
                _keys(w, "rotation_euler", i, frames, [e0[i] + sign * s / radius for s in ss], cycle=loop)
            else:
                _keys(w, "rotation_euler", i, [frames[0]], [e0[i]])
        w[KIND] = "wheel"
        wo = {"object": w.name, "radius_m": round(radius, 3)}
        if w in steer_names:
            wo["steer"] = steer_names[w]
        wheels_out.append(wo)
    if front:
        out_steer = {"wheels": [w.name for w in front], "wheelbase_m": round(wb, 2),
                     "max_deg": round(math.degrees(max(abs(a) for a in ang)), 1)}

    o[KIND] = "drive"
    out = {"object": o.name, "path": curve_name, "length_m": round(path.length, 2), "speed_kmh": round(v * 3.6, 1),
           "speed_mps": round(v, 2), "frames": [int(start), int(round(end))], "seconds": round(T, 2),
           "forward_axis": fwd_key, "ground": ground, "eased": ease, "loop": loop, "body": body}
    if wheels_out:
        out["wheels"] = wheels_out
    if front:
        out["steering"] = out_steer
    if extended:
        out["scene_end"] = sc.frame_end
    if note:
        out["note"] = note
    return out


# ---------------- walk ----------------
def _is_card(o):
    return any(c.type in TRACKERS for c in o.constraints)


def _walk_one(o, pts, speed, start, phase, bob=True, sway=True, ground=True, forward_axis="-Y", until=None,
              skip=()):
    sc = bpy.context.scene
    fps = _fps()
    path = Path(_densify(_fillet(pts, 1.0), 0.25))
    loc0, rot0, bottom = _rest(o)
    card = _is_card(o)
    _clear(o, {"location"} | (set() if card else {"rotation_euler"}))
    T = path.length / speed if until is None else max(0.0, (until - start) / fps)
    n = int(math.ceil(T * fps))
    frames = [start + i for i in range(n + 1)]
    f_step = 1.9 * (speed / 1.35) ** 0.5   # step frequency scales a little with pace
    locs, rots, prev = [], [], None
    fwd_w = rot0 @ AXES.get(forward_axis, AXES["-Y"])
    a0 = math.atan2(fwd_w.y, fwd_w.x)
    skipset = {o} | set(skip)
    for f in frames:
        t = (f - start) / fps
        s = speed * t
        p = path.pos(s)
        tan = path.tangent(s, 0.3)
        z = _ground(skipset, p, p.z) if ground else p.z
        moving = 1.0 if s < path.length else 0.0
        side = Vector((-tan.y, tan.x, 0))
        bz = 0.03 * abs(math.sin(math.pi * f_step * t + phase)) * moving if bob else 0.0
        sw = 0.012 * math.sin(math.pi * f_step * t + phase) * moving if sway else 0.0
        locs.append(Vector((p.x, p.y, z + bottom + bz)) + side * sw)
        if not card:
            R = Matrix.Rotation(math.atan2(tan.y, tan.x) - a0, 3, 'Z') @ rot0
            e = R.to_euler(o.rotation_mode, prev or Euler(o.rotation_euler))
            prev = e
            rots.append(e)
    _key_vec(o, "location", frames, locs)
    if rots:
        _key_vec(o, "rotation_euler", frames, rots)
    o[KIND] = "walk"
    return {"object": o.name, "frames": [int(frames[0]), int(frames[-1])], "speed_mps": round(speed, 2),
            "length_m": round(min(path.length, speed * T), 2), "card": card}


def walk(args):
    """args: {objects: [names], points?: [[x,y,z],..] shared or [[[x,y,z],..], ..] per object, direction?: [x,y],
    distance?: 10, speed_mps?: 1.35 (±10% per object), start?, bob?: true, sway?: true, stagger?: true, ground?: true,
    seed?: 0, forward_axis?: '-Y' (meshes only; cards keep facing the camera)}"""
    names = args.get("objects") or ([args["object"]] if args.get("object") else [])
    if not names:
        raise ValueError("walk needs objects: [names]")
    obs = [_obj(n) for n in names]
    sc = bpy.context.scene
    start = float(args["start"]) if args.get("start") is not None else float(sc.frame_start)
    base = float(args.get("speed_mps") or 1.35)
    rng = random.Random(int(args.get("seed", 0)))
    P = args.get("points")
    per = bool(P) and isinstance(P[0], (list, tuple)) and P[0] and isinstance(P[0][0], (list, tuple))
    if per and len(P) != len(obs):
        raise ValueError(f"points per object: got {len(P)} paths for {len(obs)} objects")
    out = []
    for i, o in enumerate(obs):
        loc0, _, bottom = _rest(o)
        if per:
            pts = _pts(P[i], f"points[{i}]")
        elif P:
            pts = _pts(P, "points")
        elif args.get("direction"):
            d = Vector((float(args["direction"][0]), float(args["direction"][1]), 0))
            if d.length < 1e-6:
                raise ValueError("direction must be a non-zero [x, y]")
            g = loc0 - Vector((0, 0, bottom))
            pts = [g, g + d.normalized() * float(args.get("distance") or 10.0)]
        else:
            raise ValueError("walk needs points or direction (+ distance)")
        if P and not per and len(obs) > 1:  # shared path: offset each walker sideways a little so they don't overlap
            off = Vector((0, 0, 0))
            d = (pts[-1] - pts[0])
            if d.length > 0:
                side = Vector((-d.y, d.x, 0)).normalized()
                off = side * ((i - (len(obs) - 1) / 2) * 0.7)
            pts = [p + off for p in pts]
        speed = base * (1.0 + rng.uniform(-0.1, 0.1))
        phase = rng.uniform(0, math.pi) if args.get("stagger", True) else 0.0
        r = _walk_one(o, pts, speed, start, phase, args.get("bob", True), args.get("sway", True),
                      args.get("ground", True), args.get("forward_axis", "-Y"), skip=obs)
        out.append(r)
    end = max(r["frames"][1] for r in out)
    ext = _extend_end(end)
    res = {"walkers": out}
    if ext:
        res["scene_end"] = sc.frame_end
    return res


# ---------------- spin ----------------
def spin(args):
    """args: {object, turns?: 1, start?, end? | duration_s?, axis?: 'Z', ease?: false}
    Loops seamlessly: the final key (start + turns*360°) sits one frame past `end`, so frame end+1 == frame start."""
    o = _obj(args["object"])
    sc = bpy.context.scene
    fps = _fps()
    start = float(args["start"]) if args.get("start") is not None else float(sc.frame_start)
    if args.get("end") is not None:
        end = float(args["end"])
    elif args.get("duration_s") is not None:
        end = start + float(args["duration_s"]) * fps - 1
    else:
        end = float(sc.frame_end)
    if end <= start:
        raise ValueError("end must be after start")
    turns = float(args.get("turns", 1))
    axis = str(args.get("axis", "Z")).upper().lstrip("+")
    if axis not in "XYZ" or len(axis) != 1:
        raise ValueError("axis must be X, Y or Z")
    ax = "XYZ".index(axis)
    loc0, rot0, _ = _rest(o)
    if o.rotation_mode in {'QUATERNION', 'AXIS_ANGLE'}:
        o.rotation_mode = 'XYZ'
    _clear(o, {"rotation_euler"})
    e0 = rot0.to_euler(o.rotation_mode)
    o.rotation_euler = e0
    total = 2 * math.pi * turns
    f_last = end + 1
    ease = bool(args.get("ease", False))
    if ease:
        n = int(f_last - start)
        frames = [start + i for i in range(n + 1)]
        vals = [e0[ax] + total * (0.5 - 0.5 * math.cos(math.pi * (f - start) / (f_last - start))) for f in frames]
    else:
        frames, vals = [start, f_last], [e0[ax], e0[ax] + total]
    for i in range(3):
        if i == ax:
            _keys(o, "rotation_euler", i, frames, vals, cycle=not ease)
        else:
            _keys(o, "rotation_euler", i, [start], [e0[i]])
    o[KIND] = "spin"
    ext = _extend_end(end)
    res = {"object": o.name, "axis": axis, "turns": turns, "frames": [int(start), int(end)],
           "seconds": round((f_last - start) / fps, 2), "loops": not ease,
           "deg_per_frame": round(math.degrees(total) / (f_last - start), 3)}
    if ext:
        res["scene_end"] = sc.frame_end
    return res


# ---------------- crowd ----------------
def crowd(args):
    """args: {objects: [card names], points?: [[x,y,z],[x,y,z]] pavement line | area?: {center, size:[w,d]},
    count?: 4 (walkers per source, the source included; linked duplicates), width?: 2.5 (pavement width, m),
    speed_mps?: 1.35, start?, end?, seed?: 0}"""
    names = args.get("objects") or []
    if not names:
        raise ValueError("crowd needs objects: [card names]")
    srcs = [_obj(n) for n in names]
    count = max(1, int(args.get("count", 4)))
    if len(srcs) * count > 60:
        raise ValueError(f"{len(srcs)} x {count} = {len(srcs) * count} walkers: keep a crowd to 60 or fewer")
    sc = bpy.context.scene
    fps = _fps()
    start = float(args["start"]) if args.get("start") is not None else float(sc.frame_start)
    end = float(args["end"]) if args.get("end") is not None else float(sc.frame_end)
    if end <= start:
        raise ValueError("end must be after start")
    width = float(args.get("width", 2.5))
    if args.get("area"):
        ar = args["area"]
        c = Vector([float(x) for x in ar["center"]])
        w, d = float(ar["size"][0]), float(ar["size"][1])
        if w >= d:
            a, b, width = c - Vector((w / 2, 0, 0)), c + Vector((w / 2, 0, 0)), d
        else:
            a, b, width = c - Vector((0, d / 2, 0)), c + Vector((0, d / 2, 0)), w
    else:
        pa = _pts(args.get("points"), "points")
        a, b = pa[0], pa[-1]
    L = (b - a).length
    if L < 0.5:
        raise ValueError("the crowd line is too short")
    dirv = (b - a).normalized()
    side = Vector((-dirv.y, dirv.x, 0)).normalized()
    rng = random.Random(int(args.get("seed", 0)))
    base = float(args.get("speed_mps") or 1.35)

    col = bpy.data.collections.get("IA Crowd")
    if col is None:
        col = bpy.data.collections.new("IA Crowd")
        sc.collection.children.link(col)
    walkers = []
    for src in srcs:  # idempotent: drop the duplicates an earlier run made from this source
        for old in [ob for ob in bpy.data.objects if ob.get("ia_crowd_of") == src.name]:
            bpy.data.objects.remove(old)
        walkers.append(src)
        for k in range(count - 1):
            dup = src.copy()  # linked: shares the mesh and image
            dup.animation_data_clear()
            dup.name = f"IA Crowd {src.name} {k + 1:02d}"[:63]
            dup["ia_crowd_of"] = src.name
            if REST in dup:
                del dup[REST]
            col.objects.link(dup)
            walkers.append(dup)
    out = []
    dur = (end - start) / fps
    allw = list(walkers)
    for o in walkers:
        speed = base * (1.0 + rng.uniform(-0.1, 0.1))
        D = speed * dur
        fwd = rng.random() < 0.5
        u0 = rng.uniform(-0.15 * L, L)            # some enter from just off the line's end
        lat = rng.uniform(-width / 2, width / 2)
        if fwd:
            p0 = a + dirv * u0 + side * lat
            p1 = p0 + dirv * D
        else:
            p0 = b - dirv * u0 + side * lat
            p1 = p0 - dirv * D
        r = _walk_one(o, [p0, p1], speed, start, rng.uniform(0, math.pi), True, True,
                      args.get("ground", True), until=end, skip=allw)
        r["direction"] = "forward" if fwd else "back"
        out.append(r)
    return {"walkers": len(out), "collection": col.name, "line_m": round(L, 2), "frames": [int(start), int(end)],
            "objects": [r["object"] for r in out]}


# ---------------- vehicle rig: a generated car is one mesh; give it wheels that turn and lights that light ----------------
def _wheel_clusters(co, up_i, up_s, fwd_i, lat_i, bottom, H):
    """The tyre contact patches -> {(axle, side): [points]}. axle counts 0.. from the -fwd_i end; side is -1 / +1 along
    lat_i, or 0 for a wheel on the centre line (motorbike, bicycle). 2 in line, 4 (2 axles), 6 (3 axles, trucks) and
    up to 4 axles. How: the lowest vertices are clustered along the long axis by gaps (one row per axle), and a row is
    split left/right only when it is wide and has a clear gap in the middle (a single tyre's patch is narrow)."""
    low = [c for c in co if c[up_i] * up_s < bottom + 0.06 * H]
    if len(low) < 8:
        raise ValueError("could not find the tyres (no contact patches at the bottom of the mesh)")
    L = max(c[fwd_i] for c in co) - min(c[fwd_i] for c in co)
    W = max(c[lat_i] for c in co) - min(c[lat_i] for c in co)
    low.sort(key=lambda c: c[fwd_i])
    rows = [[low[0]]]
    for a, b in zip(low, low[1:]):
        if b[fwd_i] - a[fwd_i] > 0.05 * L:
            rows.append([])
        rows[-1].append(b)
    big = max(len(r) for r in rows)
    rows = [r for r in rows if len(r) >= max(4, 0.12 * big)]  # stray low points (a splitter, an exhaust) are not axles
    if len(rows) == 1 and (rows[0][-1][fwd_i] - rows[0][0][fwd_i]) > 0.5 * L:
        # one long contact (an underbody near the ground joins the axles): fall back to front/back halves
        r = rows[0]
        mid = (r[0][fwd_i] + r[-1][fwd_i]) / 2
        rows = [[c for c in r if c[fwd_i] <= mid], [c for c in r if c[fwd_i] > mid]]
    if not 2 <= len(rows) <= 4:
        raise ValueError(f"found {len(rows)} rows of ground contact along the length, not 2-4 axles")
    groups = {}
    for ai, r in enumerate(rows):
        ls = sorted(c[lat_i] for c in r)
        if ls[-1] - ls[0] > 0.35 * W:
            g, cut = max((ls[i + 1] - ls[i], (ls[i + 1] + ls[i]) / 2) for i in range(len(ls) - 1))
            if g < 0.12 * W:
                raise ValueError(f"axle {ai}: a wide ground contact with no gap (a slab or a skirt, not two tyres)")
            for c in r:
                groups.setdefault((ai, 1 if c[lat_i] > cut else -1), []).append(c)
        else:
            groups[(ai, 0)] = list(r)
    sides = {s for _, s in groups}
    if 0 in sides and len(sides) > 1 and len(rows) == 2:
        raise ValueError("one axle has two tyres and the other one centred: not a vehicle shape we can rig")
    return groups


def vehicle_rig(args):
    """args: {object, forward_axis: "+X"|"-X"|"+Y"|"-Y" (the car's front, local; same as drive), wheels?: true,
    headlights?: true, taillights?: true, headlight_w?: 600, beam_deg?: 50}. Splits the wheels out of a single-mesh
    vehicle (generated models are one mesh: 2 in line for a motorbike/bicycle, 4 for a car, 6 for a three-axle truck)
    as children that drive() spins, named F/M/R + L/R (the vehicle's own left/right), and adds headlight spots and red
    taillights (one each, centred, on a two-wheeler). Returns wheel_count. Run it once, then drive with wheels = the returned names. Re-running keeps the wheels, redoes the lights."""
    import bmesh, math
    o = _obj(args["object"])
    if o.type != 'MESH':
        raise ValueError(f"{o.name} is not a mesh")
    fwd_key = args.get("forward_axis")
    if fwd_key not in AXES:
        raise ValueError("forward_axis is required: the car's front as a local axis, " + ", ".join(AXES))
    me = o.data
    R = o.matrix_world.to_3x3().normalized()
    up_i = max(range(3), key=lambda i: abs(R.col[i].z))
    up_s = 1.0 if R.col[up_i].z >= 0 else -1.0
    fwd = AXES[fwd_key]
    fwd_i = 0 if abs(fwd.x) > 0.5 else 1
    if fwd_i == up_i:
        raise ValueError("forward_axis is the car's up axis: pick a horizontal one")
    fwd_s = 1.0 if fwd[fwd_i] > 0 else -1.0
    lat_i = 3 - up_i - fwd_i
    co = [v.co.copy() for v in me.vertices]
    ext = [(min(c[i] for c in co), max(c[i] for c in co)) for i in range(3)]
    hs = [c[up_i] * up_s for c in co]
    bottom, H = min(hs), max(hs) - min(hs)
    L = ext[fwd_i][1] - ext[fwd_i][0]
    W = ext[lat_i][1] - ext[lat_i][0]
    upv = Vector((0.0, 0.0, 0.0))
    upv[up_i] = up_s
    right_s = 1.0 if fwd.cross(upv)[lat_i] > 0 else -1.0  # forward x up = the vehicle's right, along lat_i
    tag = f"IA Wheel {o.name} "
    # our wheels hang off the car, or (front wheels once driven) off its 'IA Steer <wheel>' empty
    wheels = [w for w in bpy.data.objects if w.name.startswith(tag) and w.parent is not None and
              (w.parent == o or (w.parent.parent == o and w.parent.name.startswith(STEER)))]
    made = []
    if args.get("wheels", True) and not wheels:
        groups = _wheel_clusters(co, up_i, up_s, fwd_i, lat_i, bottom, H)
        hh = 0.06 * H
        bm = bmesh.new()
        bm.from_mesh(me)
        bm.faces.ensure_lookup_table()
        axles = sorted({a for a, _ in groups})
        order = axles if fwd_s < 0 else axles[::-1]  # front to back (axle 0 is at the -fwd_i end)
        names = {2: ["F", "R"], 3: ["F", "M", "R"], 4: ["F", "M1", "M2", "R"]}.get(len(order))
        label = dict(zip(order, names))
        for (axle, side), pts in sorted(groups.items()):
            f0, f1 = min(c[fwd_i] for c in pts), max(c[fwd_i] for c in pts)
            l0, l1 = min(c[lat_i] for c in pts), max(c[lat_i] for c in pts)
            chord = (f1 - f0) / 2
            sag = min(hh, max(1e-6, max(c[up_i] * up_s for c in pts) - bottom))  # the patch's real height (coarse meshes)
            r = max(0.045 * L, min((0.2 if side == 0 else 0.1) * L, (chord * chord + sag * sag) / (2 * sag)))
            fc, hc = (f0 + f1) / 2, bottom + r
            tw = max(l1 - l0, 0.08 * W)
            if side > 0:   # outer side is +lat: up to the body's edge
                lo_l, hi_l = l0 - 0.25 * tw, ext[lat_i][1]
            elif side < 0:
                lo_l, hi_l = ext[lat_i][0], l1 + 0.25 * tw
            else:          # a wheel on the centre line: its sidewalls bulge past the contact patch
                lo_l, hi_l = l0 - 1.0 * tw, l1 + 1.0 * tw
            rr = (r * 1.04) ** 2
            def inside(v):
                c = v.co
                return lo_l <= c[lat_i] <= hi_l and (c[fwd_i] - fc) ** 2 + (c[up_i] * up_s - hc) ** 2 <= rr
            faces = [f for f in bm.faces if all(inside(v) for v in f.verts)]
            if len(faces) < 20:
                continue
            centre = Vector((0.0, 0.0, 0.0))
            centre[fwd_i], centre[lat_i], centre[up_i] = fc, (l0 + l1) / 2, hc * up_s
            wb = bmesh.new()
            vmap = {}
            for f in faces:
                vs = []
                for v in f.verts:
                    if v not in vmap:
                        vmap[v] = wb.verts.new(v.co - centre)
                    vs.append(vmap[v])
                try:
                    nf = wb.faces.new(vs)
                    nf.material_index = f.material_index
                    nf.smooth = f.smooth
                except ValueError:
                    pass
            # carry the UVs so the generated texture stays on the tyre
            uv_src = bm.loops.layers.uv.active
            if uv_src is not None:
                uv_dst = wb.loops.layers.uv.new(uv_src.name)
                for f, nf in zip(faces, wb.faces):
                    for la, lb in zip(f.loops, nf.loops):
                        lb[uv_dst].uv = la[uv_src].uv
            wm = bpy.data.meshes.new(f"{tag}{label[axle]}{'' if side == 0 else ('R' if side * right_s > 0 else 'L')}")
            wb.to_mesh(wm)
            wb.free()
            for m in me.materials:
                wm.materials.append(m)
            w = bpy.data.objects.new(wm.name, wm)
            for c in o.users_collection:
                c.objects.link(w)
            w.parent = o
            w.matrix_parent_inverse.identity()
            w.location = centre
            bmesh.ops.delete(bm, geom=faces, context='FACES')
            made.append(w)
        bm.to_mesh(me)
        bm.free()
        me.update()
        wheels = made
    # lights: replace ours
    ltag = f"IA Light {o.name} "
    for x in [x for x in bpy.data.objects if x.name.startswith(ltag)]:
        bpy.data.objects.remove(x, do_unlink=True)
    lights = []
    front_f = ext[fwd_i][1] if fwd_s > 0 else ext[fwd_i][0]
    back_f = ext[fwd_i][0] if fwd_s > 0 else ext[fwd_i][1]
    lc = (ext[lat_i][0] + ext[lat_i][1]) / 2
    def add(name, kind, f, l, h, energy, color, aim=None, size=None):
        ld = bpy.data.lights.new(ltag + name, kind)
        ld.energy, ld.color = energy, color
        if kind == 'SPOT':
            ld.spot_size, ld.spot_blend = math.radians(float(args.get("beam_deg", 50))), 0.45
        ld.shadow_soft_size = 0.04
        lo_ = bpy.data.objects.new(ltag + name, ld)
        for c in o.users_collection:
            c.objects.link(lo_)
        lo_.parent = o
        lo_.matrix_parent_inverse.identity()
        p = Vector((0.0, 0.0, 0.0)); p[fwd_i], p[lat_i], p[up_i] = f, l, h * up_s
        lo_.location = p
        if aim is not None:
            lo_.rotation_euler = aim.to_track_quat('-Z', 'Z' if up_i == 2 else 'Y').to_euler()
        lights.append(lo_.name)
    # a two-wheeler (two wheels on the centre line) has one head lamp and one tail lamp
    two = len(wheels) == 2 or (not wheels and o.get("ia_wheel_count") == 2)
    pairs = ((("", 0),) if two else (("L", -right_s), ("R", right_s)))
    if args.get("headlights", True):
        d = Vector((0.0, 0.0, 0.0)); d[fwd_i] = fwd_s; d[up_i] = -0.1 * up_s
        for side, k in pairs:
            add(f"Head {side}".strip(), 'SPOT', front_f - fwd_s * 0.02 * L, lc + k * 0.32 * W,
                bottom + (0.6 if two else 0.42) * H, float(args.get("headlight_w", 600)), (1.0, 0.93, 0.82), aim=d)
    if args.get("taillights", True):
        for side, k in pairs:
            add(f"Tail {side}".strip(), 'POINT', back_f + fwd_s * 0.02 * L, lc + k * 0.34 * W, bottom + 0.55 * H, 6.0,
                (1.0, 0.05, 0.02))
    o["ia_vehicle_forward"] = fwd_key
    if wheels:
        o["ia_wheel_count"] = len(wheels)
    return {"object": o.name, "wheels": [w.name for w in wheels], "wheel_count": len(wheels),
            "split_now": [w.name for w in made],
            "lights": lights, "note": "drive it with wheels = these names (and the same forward_axis)"}


COMMANDS = {
    "vehicle_rig": (vehicle_rig, "edit"),
    "drive": (drive, "edit"),
    "walk": (walk, "edit"),
    "spin": (spin, "edit"),
    "crowd": (crowd, "edit"),
}
