# SPDX-License-Identifier: GPL-3.0-or-later
"""Weather / FX and physics (main thread only). Commands follow commands.py: fn(args) -> short JSON-able dict,
friendly errors that name close matches, idempotent re-runs.

- weather: rain, snow, fog banks, dust motes, steam, sparks, fireflies, falling leaves. Each is one Geometry Nodes
  system whose every point is a pure function of the frame (scene time, a seed and the particle index): nothing to
  bake, nothing simulated, the same frame always renders the same, in EEVEE and Cycles. Particles live in a box that
  wraps (world-fixed drops, recycled at the box edges); with a camera the box rides in front of the camera, so a 1 km
  city still only carries a few thousand drops. Materials are shader nodes only (no image textures). Everything is
  named "IA FX <kind> ..."; re-running a kind replaces it, kind "none" removes every IA FX.
  fog_bank is a low-lying volume box (noise density that drifts with the wind, soft edges), tinted to match an
  "IA Look Fog" from look_apply when there is one.
- physics: rigid bodies (drop a product onto a plinth, boxes tumbling), destruction (an object pre-split into convex
  voronoi chunks that fall as rigid bodies) and cloth (a sheet draped over a product, a pinned flag in the wind).
  Rigid results are baked to keyframes (one per frame) and the simulation is removed, so they survive save / reload
  and render deterministically; cloth is baked into its point cache, which the .blend keeps.

Importable standalone by file path: it uses only bpy, bmesh, mathutils, bpy_extras.
Blender 5.x: slotted actions (no Action.fcurves); glTF imports use QUATERNION rotation mode.
"""
import difflib
import math
import random
import time

import bmesh
import bpy
from mathutils import Matrix, Vector

try:
    from bpy_extras import anim_utils as _anim
except Exception:  # pragma: no cover
    _anim = None

TAG = "IA FX"
COLL = "IA FX"
PTAG = "IA Physics"
PREST = "ia_phys_rest"
KINDS = ("rain", "snow", "fog_bank", "dust", "steam", "sparks", "fireflies", "leaves", "none")
PKINDS = ("rigid", "cloth", "destruction", "clear")
GEOM = {'MESH', 'CURVE', 'FONT', 'SURFACE', 'META'}

# camera-space box per kind: (size x, size y, size z, metres in front of the camera), particles per m3 at intensity 1
NEAR_CLEAR = {"rain": 2.5, "snow": 1.2, "leaves": 1.5, "dust": 0.6}  # metres kept clear around the lens
BOX = {"rain": ((26, 26, 16, 9.0), 1.6), "snow": ((18, 18, 11, 6.5), 2.6), "dust": ((9, 9, 5, 3.5), 14.0),
       "leaves": ((16, 16, 9, 6.0), 0.25), "fireflies": ((16, 16, 4, 6.0), 0.06)}
CAP = 60000


# ---------------- lookups ----------------
def _near(name, keys):
    near = [n for n in keys if str(name).lower() in n.lower()][:5]
    near += [n for n in difflib.get_close_matches(str(name), keys, n=3) if n not in near]
    return near[:5]


def _obj(name):
    o = bpy.data.objects.get(name) if isinstance(name, str) else None
    if o is None:
        near = _near(name, list(bpy.data.objects.keys()))
        raise KeyError(f"no object named {name!r}" + (f" (did you mean {near}?)" if near else ""))
    return o


def _names(v, what):
    if v is None:
        return []
    if isinstance(v, str):
        v = [v]
    if not isinstance(v, (list, tuple)):
        raise ValueError(f"{what} must be an object name or a list of names")
    return [_obj(n) for n in v]


def _vec(v, n, what, default=None):
    if v is None:
        return default
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return [float(v)] * n
    if not isinstance(v, (list, tuple)) or len(v) < min(2, n) or len(v) > n:
        raise ValueError(f"{what} must be a list of {n} numbers")
    out = [float(x) for x in v] + [0.0] * (n - len(v))
    return out


def _fps():
    r = bpy.context.scene.render
    return r.fps / (r.fps_base or 1.0)


def _r(v, n=3):
    return [round(float(x), n) for x in v]


def _collection(name):
    c = bpy.data.collections.get(name)
    if c is None:
        c = bpy.data.collections.new(name)
    if c.name not in bpy.context.scene.collection.children:
        bpy.context.scene.collection.children.link(c)
    return c


def _ours(o):
    return o.name.startswith((TAG, "IA Look", PTAG))


def _bounds():
    """World bounds of the visible meshes that are not ours: (lo, hi)."""
    sc = bpy.context.scene
    bpy.context.view_layer.update()
    pts = []
    for o in sc.objects:
        if o.type != 'MESH' or _ours(o) or o.hide_render or not o.visible_get():
            continue
        pts += [o.matrix_world @ Vector(c) for c in o.bound_box]
    if not pts:
        return Vector((-10, -10, 0)), Vector((10, 10, 5))
    return (Vector((min(p.x for p in pts), min(p.y for p in pts), min(p.z for p in pts))),
            Vector((max(p.x for p in pts), max(p.y for p in pts), max(p.z for p in pts))))


def _ground_at(p, fallback):
    """Height of the first surface straight below p (ignoring our own objects)."""
    sc = bpy.context.scene
    dg = bpy.context.evaluated_depsgraph_get()
    org = Vector((p.x, p.y, p.z + 0.01))
    for _ in range(8):
        hit, loc, _n, _i, ob, _m = sc.ray_cast(dg, org, Vector((0, 0, -1)), distance=1e5)
        if not hit:
            return fallback
        if ob is not None and not _ours(ob) and not ob.hide_render:
            return loc.z
        org = loc - Vector((0, 0, 0.01))
    return fallback


# ---------------- node building ----------------
class _G:
    """Tiny node-graph builder for geometry and shader trees. Values are constants or output sockets."""

    def __init__(self, tree):
        self.t = tree
        self._time = None

    @staticmethod
    def _sock(socks, key):
        if isinstance(key, int):
            return socks[key]
        for s in socks:
            if s.identifier == key:
                return s
        for s in socks:
            if s.name == key and s.enabled:
                return s
        for s in socks:
            if s.name == key:
                return s
        raise KeyError(f"no socket {key!r} in {[s.identifier for s in socks]}")

    def put(self, n, key, val):
        s = self._sock(n.inputs, key)
        if isinstance(val, bpy.types.NodeSocket):
            self.t.links.new(val, s)
            return
        if s.type in ('VECTOR', 'ROTATION') and isinstance(val, (int, float)):
            val = (float(val),) * 3
        if s.type == 'RGBA' and len(val) == 3:
            val = (*val, 1.0)
        s.default_value = val

    def node(self, idname, ins=None, **props):
        n = self.t.nodes.new(idname)
        for k, v in props.items():
            setattr(n, k, v)
        for k, v in (ins or {}).items():
            if v is not None:
                self.put(n, k, v)
        return n

    def out(self, n, key=None):
        if key is None:
            return next(s for s in n.outputs if s.enabled)
        return self._sock(n.outputs, key)

    # math
    def m(self, op, a, b=0.0, c=0.0):
        n = self.node("ShaderNodeMath", operation=op)
        for i, v in enumerate((a, b, c)):
            self.put(n, i, v)
        return n.outputs[0]

    def v(self, op, a, b=None, c=None, s=None):
        n = self.node("ShaderNodeVectorMath", operation=op)
        for k, val in (("Vector", a), ("Vector_001", b), ("Vector_002", c), ("Scale", s)):
            if val is not None:
                self.put(n, k, val)
        return n.outputs["Value" if op in ("LENGTH", "DOT_PRODUCT", "DISTANCE") else "Vector"]

    def xyz(self, x, y, z):
        return self.out(self.node("ShaderNodeCombineXYZ", {"X": x, "Y": y, "Z": z}))

    def sep(self, vec):
        n = self.node("ShaderNodeSeparateXYZ", {"Vector": vec})
        return n.outputs["X"], n.outputs["Y"], n.outputs["Z"]

    def clamp01(self, a):
        return self.m("MINIMUM", self.m("MAXIMUM", a, 0.0), 1.0)

    # geometry-only helpers
    def rnd(self, lo, hi, seed):
        return self.out(self.node("FunctionNodeRandomValue", {"Min": lo, "Max": hi, "Seed": int(seed)},
                                  data_type='FLOAT'))

    def rndv(self, lo, hi, seed):
        return self.out(self.node("FunctionNodeRandomValue", {"Min": lo, "Max": hi, "Seed": int(seed)},
                                  data_type='FLOAT_VECTOR'))

    def time(self):
        if self._time is None:
            self._time = self.node("GeometryNodeInputSceneTime")
        return self._time.outputs["Seconds"]

    def frame(self):
        self.time()
        return self._time.outputs["Frame"]

    def pos(self):
        return self.out(self.node("GeometryNodeInputPosition"))

    def objinfo(self, ob):
        return self.node("GeometryNodeObjectInfo", {"Object": ob}, transform_space='RELATIVE')

    def store(self, geo, name, val, dt='FLOAT', domain='POINT'):
        n = self.node("GeometryNodeStoreNamedAttribute", data_type=dt, domain=domain)
        self.put(n, "Geometry", geo)
        self.put(n, "Name", name)
        self.put(n, "Value", val)
        return self.out(n)

    def transform(self, geo, t=(0, 0, 0), r=(0, 0, 0), s=(1, 1, 1)):
        return self.out(self.node("GeometryNodeTransform", {"Geometry": geo, "Translation": t, "Rotation": r,
                                                            "Scale": s}))

    def join(self, *geos):
        n = self.node("GeometryNodeJoinGeometry")
        for g in geos:
            self.t.links.new(g, n.inputs[0])
        return self.out(n)

    def quad(self, w, l, kind="flat"):
        """A w x l quad with an 'ia_uv' point attribute in [-1, 1]. flat: in XY (normal +Z, for billboards and
        splashes); streak: two crossed vertical quads, length along Z (rain, sparks)."""
        grid = self.node("GeometryNodeMeshGrid", {"Size X": 1.0, "Size Y": 1.0, "Vertices X": 2, "Vertices Y": 2})
        g = self.store(self.out(grid), "ia_uv", self.v("SCALE", self.pos(), s=2.0), 'FLOAT_VECTOR')
        if kind == "flat":
            return self.transform(g, s=(w, l, 1))
        a = self.transform(g, r=(math.pi / 2, 0, 0), s=(w, l, 1))
        b = self.transform(g, r=(math.pi / 2, 0, math.pi / 2), s=(w, l, 1))
        return self.join(a, b)

    def ico(self, sub=1):
        n = self.node("GeometryNodeMeshIcoSphere", {"Radius": 1.0, "Subdivisions": sub})
        return self.out(n, "Mesh")

    def align(self, vec, axis='Z'):
        return self.out(self.node("FunctionNodeAlignRotationToVector", {"Vector": vec}, axis=axis))

    def euler(self, vec):
        try:
            return self.out(self.node("FunctionNodeEulerToRotation", {"Euler": vec}))
        except RuntimeError:
            return vec


def _shader_base(name, blended=False):
    mat = bpy.data.materials.get(name)
    if mat is not None:
        bpy.data.materials.remove(mat)
    mat = bpy.data.materials.new(name)
    try:
        mat.use_nodes = True
    except Exception:
        pass
    nt = mat.node_tree
    for n in list(nt.nodes):
        nt.nodes.remove(n)
    if hasattr(mat, "surface_render_method"):
        mat.surface_render_method = "BLENDED" if blended else "DITHERED"
    if hasattr(mat, "use_transparent_shadow"):
        mat.use_transparent_shadow = True
    g = _G(nt)
    out = g.node("ShaderNodeOutputMaterial")
    return mat, g, out


def _attr(g, name, socket="Fac"):
    return g.out(g.node("ShaderNodeAttribute", attribute_type='GEOMETRY', attribute_name=name), socket)


def _radial(g, power=2.0):
    """1 at the quad's centre, 0 at its rim (from ia_uv)."""
    d = g.v("LENGTH", _attr(g, "ia_uv", "Vector"))
    return g.m("POWER", g.clamp01(g.m("SUBTRACT", 1.0, d)), power)


def _mix_alpha(g, out, surf, alpha):
    tr = g.node("ShaderNodeBsdfTransparent")
    mix = g.node("ShaderNodeMixShader", {0: alpha})
    g.t.links.new(tr.outputs[0], mix.inputs[1])
    g.t.links.new(surf, mix.inputs[2])
    g.t.links.new(mix.outputs[0], out.inputs["Surface"])


def _glow(g, out, colour, strength):
    tr = g.node("ShaderNodeBsdfTransparent")
    em = g.node("ShaderNodeEmission", {"Color": colour, "Strength": strength})
    add = g.node("ShaderNodeAddShader")
    g.t.links.new(tr.outputs[0], add.inputs[0])
    g.t.links.new(em.outputs[0], add.inputs[1])
    g.t.links.new(add.outputs[0], out.inputs["Surface"])


def _principled(g, colour, rough=0.5, emit=0.0, emit_col=None, extra=None):
    ins = {"Base Color": colour, "Roughness": rough}
    if emit:
        ins["Emission Color"] = emit_col or colour
        ins["Emission Strength"] = emit
    ins.update(extra or {})
    return g.out(g.node("ShaderNodeBsdfPrincipled", ins))


def _material(kind, key):
    mat, g, out = _shader_base(f"{TAG} {key}", blended=kind in ("sparks", "fireflies", "steam", "dust", "splash"))
    if kind == "rain":
        uv = _attr(g, "ia_uv", "Vector")
        _x, y, _z = g.sep(uv)
        taper = g.clamp01(g.m("SUBTRACT", 1.0, g.m("POWER", g.m("ABSOLUTE", y), 2.0)))
        surf = _principled(g, (0.85, 0.9, 1.0), 0.15, 0.25, (0.8, 0.86, 0.95))
        _mix_alpha(g, out, surf, g.m("MULTIPLY", taper, 0.55))
    elif kind == "splash":
        d = g.v("LENGTH", _attr(g, "ia_uv", "Vector"))
        ring = g.clamp01(g.m("SUBTRACT", 1.0, g.m("MULTIPLY", g.m("ABSOLUTE", g.m("SUBTRACT", d, 0.75)), 5.0)))
        surf = _principled(g, (0.9, 0.93, 1.0), 0.1, 0.15)
        _mix_alpha(g, out, surf, g.m("MULTIPLY", ring, g.m("MULTIPLY", _attr(g, "ia_fade"), 0.7)))
    elif kind == "snow":
        surf = _principled(g, (0.92, 0.94, 0.97), 0.7, 0.12, (0.9, 0.93, 1.0))
        g.t.links.new(surf, out.inputs["Surface"])
    elif kind == "dust":
        surf = _principled(g, (0.85, 0.75, 0.6), 0.9, 0.35, (1.0, 0.85, 0.65))
        _mix_alpha(g, out, surf, g.m("MULTIPLY", _radial(g, 1.5), 0.8))
    elif kind == "steam":
        # wispy: soft disc x 3D noise on the world position
        geo = g.node("ShaderNodeNewGeometry")
        noise = g.node("ShaderNodeTexNoise", {"Scale": 1.4, "Detail": 3.0, "Roughness": 0.55})
        g.t.links.new(geo.outputs["Position"], noise.inputs["Vector"])
        wisp = g.clamp01(g.m("MULTIPLY", g.m("SUBTRACT", g.out(noise, "Fac"), 0.3), 2.2))
        a = g.m("MULTIPLY", g.m("MULTIPLY", _radial(g, 1.6), wisp), _attr(g, "ia_fade"))
        # vapour scatters light through itself: half translucent, a little self-glow so it never reads as smoke
        tl = g.node("ShaderNodeBsdfTranslucent", {"Color": (0.9, 0.9, 0.9)})
        surf = _principled(g, (0.92, 0.92, 0.92), 1.0, 0.18)
        mix = g.node("ShaderNodeMixShader", {0: 0.5})
        g.t.links.new(surf, mix.inputs[1])
        g.t.links.new(tl.outputs[0], mix.inputs[2])
        _mix_alpha(g, out, mix.outputs[0], g.m("MINIMUM", a, 1.0))
    elif kind == "sparks":
        uv = _attr(g, "ia_uv", "Vector")
        _x, y, _z = g.sep(uv)
        taper = g.clamp01(g.m("SUBTRACT", 1.0, g.m("ABSOLUTE", y)))
        fade = _attr(g, "ia_fade")
        bb = g.node("ShaderNodeBlackbody", {"Temperature": 1500.0})
        g.t.links.new(g.m("MULTIPLY_ADD", fade, 1700.0, 1300.0), bb.inputs[0])
        _glow(g, out, g.out(bb), g.m("MULTIPLY", g.m("MULTIPLY", fade, taper), 60.0))
    elif kind == "fireflies":
        a = g.m("MULTIPLY", _radial(g, 2.5), _attr(g, "ia_fade"))
        _glow(g, out, (0.75, 1.0, 0.22), g.m("MULTIPLY", a, 40.0))
    elif kind == "leaves":
        uv = _attr(g, "ia_uv", "Vector")
        x, y, _z = g.sep(uv)
        # leaf outline: an ellipse pinched at the tips
        e = g.m("ADD", g.m("POWER", g.m("ABSOLUTE", x), 2.0),
                g.m("POWER", g.m("ABSOLUTE", y), 1.4))
        mask = g.m("LESS_THAN", e, 0.85)
        ramp = g.node("ShaderNodeValToRGB")
        cr = ramp.color_ramp
        cr.elements[0].color = (0.42, 0.12, 0.03, 1)
        cr.elements[1].color = (0.78, 0.55, 0.08, 1)
        mid = cr.elements.new(0.5)
        mid.color = (0.6, 0.3, 0.04, 1)
        g.t.links.new(_attr(g, "ia_rnd"), ramp.inputs[0])
        surf = _principled(g, g.out(ramp, "Color"), 0.6, 0.0, None, {"Subsurface Weight": 0.15})
        _mix_alpha(g, out, surf, mask)
    return mat


# ---------------- weather systems ----------------
def _remove_fx(key=None):
    """Remove IA FX objects (all, or those of one key) with their data, node groups and materials."""
    gone = []
    for o in list(bpy.data.objects):
        if not o.name.startswith(TAG):
            continue
        if key is not None and o.get("ia_fx") != key:
            continue
        d = o.data
        gone.append(o.name)
        bpy.data.objects.remove(o, do_unlink=True)
        if d is not None and d.users == 0:
            if isinstance(d, bpy.types.Mesh):
                bpy.data.meshes.remove(d)
    for ng in list(bpy.data.node_groups):
        if ng.name.startswith(TAG) and ng.users == 0 and (key is None or ng.get("ia_fx") == key):
            bpy.data.node_groups.remove(ng)
    for mat in list(bpy.data.materials):
        if mat.name.startswith(TAG) and mat.users == 0:
            bpy.data.materials.remove(mat)
    if key is None:
        c = bpy.data.collections.get(COLL)
        if c is not None and not c.objects:
            bpy.data.collections.remove(c)
    return gone


def _camera_follower(key, coll, cam, args):
    """The camera the weather box rides on. A film cut with timeline markers switches cameras (timeline.sequence), so
    unless a camera was named, the box rides an empty that copies whichever marker camera is live at each frame."""
    sc = bpy.context.scene
    cams = sorted({(m.frame, m.camera) for m in sc.timeline_markers if m.camera is not None}, key=lambda t: t[0])
    if args.get("camera") or len({c for _f, c in cams}) < 2:
        return cam
    f = bpy.data.objects.new(f"{TAG} {key} Camera Follow", None)
    f["ia_fx"] = key
    coll.objects.link(f)
    for i, (frame, c) in enumerate(cams):
        con = f.constraints.new('COPY_TRANSFORMS')
        con.name = f"follow {c.name}"
        con.target = c
        nxt = cams[i + 1][0] if i + 1 < len(cams) else None
        # live from its marker until the next one: step keys (one frame apart) so motion blur barely sees the switch
        for fr, val in ((frame - 1, 0.0), (frame, 1.0)) + (((nxt - 1, 1.0), (nxt, 0.0)) if nxt else ()):
            if i == 0 and fr == frame - 1:
                continue
            con.influence = val
            con.keyframe_insert("influence", frame=fr)
        if i == 0:
            con.influence = 1.0
            con.keyframe_insert("influence", frame=min(frame, sc.frame_start))
    return f


def _box(kind, args, cam, key, coll):
    """Where the particles live. Returns (mode, empty, size, center)."""
    area = args.get("area")
    sc = bpy.context.scene
    if area is not None:
        if not isinstance(area, dict):
            raise ValueError("area must be {center: [x, y, z], size: [sx, sy, sz] | number}")
        lo, hi = _bounds()
        c = Vector(_vec(area.get("center"), 3, "area.center", list((lo + hi) / 2)))
        dflt = {"steam": [0.6, 0.6, 2.0], "sparks": [0.2, 0.2, 0.2]}.get(kind, [6.0, 6.0, 4.0])
        size = Vector(_vec(area.get("size"), 3, "area.size", dflt))
        mode = "area"
    elif cam is not None and kind in BOX:
        (sx, sy, sz, fwd), _ = BOX[kind]
        size, mode = Vector((sx, sy, sz)), "camera"
        c = None
    else:
        lo, hi = _bounds()
        pad = Vector((2, 2, 0))
        size = (hi - lo) + 2 * pad
        size.z = max(size.z + 4.0, 4.0)
        c = (lo + hi) / 2
        c.z = lo.z + size.z / 2
        mode = "scene"
    e = bpy.data.objects.new(f"{TAG} {key} Box", None)
    e["ia_fx"] = key
    coll.objects.link(e)
    if mode == "camera":
        e.parent = _camera_follower(key, coll, cam, args)
        e.matrix_parent_inverse = Matrix.Identity(4)
        e.location = (0, 0, -BOX[kind][0][3])
        e.empty_display_type = 'PLAIN_AXES'
        e.empty_display_size = 0.5
        bpy.context.view_layer.update()
        c = e.matrix_world.translation.copy()
    else:
        e.location = c
        e.empty_display_type = 'CUBE'
        e.scale = size / 2
    e.hide_render = True
    e.hide_select = False
    return mode, e, size, c


def _build_points(g, kind, n, box, size, wind, inten, seed, ground, cam_info, start, end):
    """Fields for one particle system -> (points geometry, instance geometry, rotation, scale, extra stores)."""
    t = g.time()
    bloc = g.out(box, "Location")
    half = tuple(0.5 * x for x in size)
    bmin = g.v("SUBTRACT", bloc, half)
    bmax = g.v("ADD", bloc, half)
    W = (wind[0], wind[1], 0.0)

    def wrapped(p):
        return g.v("WRAP", p, bmax, bmin)

    base = g.v("ADD", g.rndv((0, 0, 0), tuple(size), seed + 1), bmin)
    stores = []  # (name, value field, data type)
    rot = scale = None
    if kind == "rain":
        vz = g.m("MULTIPLY", g.rnd(7.5, 10.0, seed + 2), -1.0)
        vel = g.xyz(wind[0], wind[1], vz)
        pos = wrapped(g.v("ADD", base, g.v("SCALE", vel, s=t)))
        inst = g.quad(0.009, 1.0, "streak")
        rot = g.align(vel)
        scale = g.xyz(1.0, 1.0, g.m("MULTIPLY", g.v("LENGTH", vel), 1.0 / 24.0))  # ~ a 1/48 s shutter streak
    elif kind == "snow":
        fall = g.rnd(0.5, 1.15, seed + 2)
        f1, f2 = g.rnd(0.5, 1.4, seed + 3), g.rnd(0.4, 1.2, seed + 4)
        p1, p2 = g.rnd(0, 6.283, seed + 5), g.rnd(0, 6.283, seed + 6)
        wob = g.xyz(g.m("MULTIPLY", g.m("SINE", g.m("MULTIPLY_ADD", t, f1, p1)), 0.3),
                    g.m("MULTIPLY", g.m("COSINE", g.m("MULTIPLY_ADD", t, f2, p2)), 0.3), 0.0)
        vel = g.xyz(0.7 * wind[0], 0.7 * wind[1], g.m("MULTIPLY", fall, -1.0))
        pos = wrapped(g.v("ADD", g.v("ADD", base, g.v("SCALE", vel, s=t)), wob))
        inst = g.ico(1)
        r = g.rnd(0.007, 0.017, seed + 7)
        scale = g.xyz(r, r, g.m("MULTIPLY", r, 0.55))
        rot = g.euler(g.rndv((0, 0, 0), (6.283, 6.283, 6.283), seed + 8))
    elif kind == "dust":
        f = g.rndv((0.1, 0.1, 0.1), (0.45, 0.45, 0.35), seed + 2)
        ph = g.rndv((0, 0, 0), (6.283, 6.283, 6.283), seed + 3)
        arg = g.v("ADD", g.v("SCALE", f, s=t), ph)
        wob = g.v("MULTIPLY", g.v("SINE", arg), (0.35, 0.35, 0.2))
        drift = g.v("SCALE", W, s=g.m("MULTIPLY", t, 0.25))
        pos = wrapped(g.v("ADD", g.v("ADD", base, drift), wob))
        inst = g.quad(1.0, 1.0, "flat")
        r = g.rnd(0.003, 0.009, seed + 4)
        scale = g.xyz(r, r, r)
        rot = g.align(g.v("SUBTRACT", g.out(cam_info, "Location"), g.pos())) if cam_info else None
    elif kind == "fireflies":
        f = g.rndv((0.25, 0.25, 0.2), (0.7, 0.7, 0.5), seed + 2)
        ph = g.rndv((0, 0, 0), (6.283, 6.283, 6.283), seed + 3)
        a1 = g.v("SINE", g.v("ADD", g.v("SCALE", f, s=t), ph))
        a2 = g.v("SINE", g.v("ADD", g.v("SCALE", f, s=g.m("MULTIPLY", t, 2.3)), g.v("SCALE", ph, s=1.7)))
        wob = g.v("ADD", g.v("MULTIPLY", a1, (0.9, 0.9, 0.35)), g.v("MULTIPLY", a2, (0.3, 0.3, 0.15)))
        drift = g.v("SCALE", W, s=g.m("MULTIPLY", t, 0.1))
        pos = wrapped(g.v("ADD", g.v("ADD", base, drift), wob))
        fb, pb = g.rnd(0.6, 1.8, seed + 4), g.rnd(0, 6.283, seed + 5)
        blink = g.clamp01(g.m("MULTIPLY_ADD", g.m("SINE", g.m("MULTIPLY_ADD", t, fb, pb)), 1.8, -0.7))
        stores.append(("ia_fade", blink, 'FLOAT'))
        inst = g.quad(1.0, 1.0, "flat")
        r = g.rnd(0.05, 0.09, seed + 6)
        scale = g.xyz(r, r, r)
        rot = g.align(g.v("SUBTRACT", g.out(cam_info, "Location"), g.pos())) if cam_info else None
    elif kind == "leaves":
        fall = g.rnd(0.7, 1.4, seed + 2)
        f1, p1 = g.rnd(0.4, 1.0, seed + 3), g.rnd(0, 6.283, seed + 4)
        sway = g.m("SINE", g.m("MULTIPLY_ADD", t, f1, p1))
        vel = g.xyz(wind[0] + 0.15, wind[1], g.m("MULTIPLY", fall, -1.0))
        wob = g.xyz(g.m("MULTIPLY", sway, 0.7), g.m("MULTIPLY", g.m("COSINE", g.m("MULTIPLY_ADD", t, f1, p1)), 0.4),
                    0.0)
        pos = wrapped(g.v("ADD", g.v("ADD", base, g.v("SCALE", vel, s=t)), wob))
        spin = g.rndv((-3, -3, -2), (3, 3, 2), seed + 5)
        rot = g.euler(g.v("ADD", g.v("SCALE", spin, s=t), g.rndv((0, 0, 0), (6.283, 6.283, 6.283), seed + 6)))
        inst = g.quad(1.0, 1.0, "flat")
        r = g.rnd(0.045, 0.08, seed + 7)
        scale = g.xyz(g.m("MULTIPLY", r, 0.62), r, r)
        stores.append(("ia_rnd", g.rnd(0.0, 1.0, seed + 8), 'FLOAT'))
    elif kind == "steam":
        life = g.rnd(2.2, 3.6, seed + 2)
        age = g.m("FRACT", g.m("ADD", g.m("DIVIDE", t, life), g.rnd(0, 1, seed + 3)))
        rr = 0.5 * size[0]
        disk = g.v("MULTIPLY", g.rndv((-1, -1, 0), (1, 1, 0), seed + 4), (rr, rr, 0))
        rise = g.m("MULTIPLY", age, g.m("MULTIPLY", life, g.rnd(0.5, 0.9, seed + 5)))
        spread = g.m("MULTIPLY_ADD", age, 1.5, 1.0)
        pos = g.v("ADD", g.v("ADD", g.out(box, "Location"), g.v("SCALE", disk, s=spread)),
                  g.v("ADD", g.xyz(0.0, 0.0, rise), g.v("SCALE", W, s=g.m("MULTIPLY", age, life))))
        fade = g.m("MULTIPLY", g.m("POWER", g.m("SINE", g.m("MULTIPLY", age, math.pi)), 1.3), 0.55 * min(1.5, inten))
        stores.append(("ia_fade", fade, 'FLOAT'))
        inst = g.quad(1.0, 1.0, "flat")
        r = g.m("MULTIPLY", g.m("MULTIPLY_ADD", age, 2.2, 0.5), max(0.25, rr * 1.2))
        scale = g.xyz(r, r, r)
        rot = g.align(g.v("SUBTRACT", g.out(cam_info, "Location"), g.pos())) if cam_info else None
    elif kind == "sparks":
        life = g.rnd(0.45, 1.1, seed + 2)
        a = g.m("MULTIPLY", g.m("FRACT", g.m("ADD", g.m("DIVIDE", t, life), g.rnd(0, 1, seed + 3))), life)
        d = g.v("NORMALIZE", g.rndv((-1, -1, 0.15), (1, 1, 1.4), seed + 4))
        v0 = g.v("SCALE", d, s=g.rnd(1.8, 5.5, seed + 5))
        grav = g.xyz(0.0, 0.0, g.m("MULTIPLY", g.m("MULTIPLY", a, a), -4.905))
        pos = g.v("ADD", g.v("ADD", g.out(box, "Location"), g.v("SCALE", g.v("ADD", v0, W), s=a)), grav)
        vel = g.v("ADD", v0, g.xyz(0.0, 0.0, g.m("MULTIPLY", a, -9.81)))
        stores.append(("ia_fade", g.clamp01(g.m("SUBTRACT", 1.0, g.m("DIVIDE", a, life))), 'FLOAT'))
        inst = g.quad(0.012, 1.0, "streak")
        rot = g.align(vel)
        ln = g.m("MULTIPLY_ADD", g.v("LENGTH", vel), 0.035, 0.015)
        scale = g.xyz(1.0, 1.0, ln)
    else:  # pragma: no cover
        raise ValueError(kind)

    pts = g.out(g.node("GeometryNodePoints", {"Count": int(n), "Position": pos, "Radius": 0.01}))
    if kind == "sparks":  # sparks die on the ground
        _x, _y, z = g.sep(g.pos())
        pts = g.out(g.node("GeometryNodeDeleteGeometry", {"Geometry": pts, "Selection": g.m("LESS_THAN", z, ground)},
                           domain='POINT'))
    for name, val, dt in stores:
        pts = g.store(pts, name, val, dt)
    return pts, inst, rot, scale


def _splashes(g, n, box, size, ground, seed):
    t = g.time()
    bloc = g.out(box, "Location")
    half = (0.5 * size[0], 0.5 * size[1], 0.0)
    bmin = g.v("SUBTRACT", bloc, half)
    xy = g.v("MULTIPLY", g.rndv((0, 0, 0), (1, 1, 0), seed + 21), (size[0], size[1], 0.0))
    p = g.v("ADD", g.v("MULTIPLY", g.v("ADD", bmin, xy), (1, 1, 0)), (0, 0, ground + 0.008))
    rate = g.rnd(2.5, 4.5, seed + 22)
    age = g.m("FRACT", g.m("MULTIPLY_ADD", t, rate, g.rnd(0, 1, seed + 23)))
    pts = g.out(g.node("GeometryNodePoints", {"Count": int(n), "Position": p, "Radius": 0.01}))
    pts = g.store(pts, "ia_fade", g.m("SUBTRACT", 1.0, age))
    r = g.m("MULTIPLY_ADD", age, 0.12, 0.02)
    inst = g.quad(1.0, 1.0, "flat")
    iop = g.node("GeometryNodeInstanceOnPoints", {"Points": pts, "Instance": inst, "Scale": g.xyz(r, r, r)})
    return g.out(g.node("GeometryNodeRealizeInstances", {"Geometry": g.out(iop)}))


def _system(kind, key, args, coll):
    sc = bpy.context.scene
    inten = max(0.0, min(2.0, float(args.get("intensity", 1.0))))
    seed = int(args.get("seed", 1))
    wind = _vec(args.get("wind"), 2, "wind", [0.0, 0.0])
    cam_arg = args.get("camera")
    cam = None
    if cam_arg is not False:
        cam = _obj(cam_arg) if isinstance(cam_arg, str) else sc.camera
        if cam is not None and cam.type != 'CAMERA':
            raise ValueError(f"{cam.name!r} is not a camera")
    mode, box_e, size, centre = _box(kind, args, cam if kind in BOX else None, key, coll)
    if kind in ("steam", "sparks") and args.get("area") is None:
        lo, hi = _bounds()
        c = (lo + hi) / 2
        c.z = _ground_at(Vector((c.x, c.y, hi.z + 1)), lo.z)
        box_e.location = c
        size = Vector((0.6, 0.6, 2.0)) if kind == "steam" else Vector((0.2, 0.2, 0.2))
        box_e.scale = size / 2
        centre = c
        mode = "point"
    gz = args.get("ground")
    if gz is None:
        lo, _hi = _bounds()
        probe = cam.matrix_world.translation if (cam is not None and mode == "camera") else centre
        gz = _ground_at(Vector((probe.x, probe.y, probe.z + 50.0)), lo.z)
    gz = float(gz)
    vol = size.x * size.y * size.z
    if kind in BOX:
        n = int(min(CAP, max(1, BOX[kind][1] * vol * inten)))
    elif kind == "steam":
        n = int(max(1, 36 * inten * max(1.0, size.x / 0.6)))
    else:  # sparks
        n = int(max(1, 90 * inten))
    start, end = args.get("start"), args.get("end")

    ng = bpy.data.node_groups.new(f"{TAG} {key}", "GeometryNodeTree")
    ng["ia_fx"] = key
    ng.interface.new_socket("Geometry", in_out='INPUT', socket_type='NodeSocketGeometry')
    ng.interface.new_socket("Geometry", in_out='OUTPUT', socket_type='NodeSocketGeometry')
    g = _G(ng)
    gout = g.node("NodeGroupOutput")
    g.node("NodeGroupInput")
    box = g.objinfo(box_e)
    cam_info = g.objinfo(cam) if (cam is not None and kind in ("dust", "fireflies", "steam")) else None
    pts, inst, rot, scale = _build_points(g, kind, n, box, size, wind, inten, seed, gz, cam_info, start, end)
    clear = NEAR_CLEAR.get(kind)
    if clear and mode == "camera" and box_e.parent is not None:
        # nothing at the lens: a drop a few centimetres from the camera renders as a thick white pole (2026-12-18)
        lens = g.objinfo(box_e.parent)
        d = g.v("LENGTH", g.v("SUBTRACT", g.pos(), g.out(lens, "Location")))
        pts = g.out(g.node("GeometryNodeDeleteGeometry", {"Geometry": pts, "Selection": g.m("LESS_THAN", d, clear)},
                           domain='POINT'))
    iop = g.node("GeometryNodeInstanceOnPoints", {"Points": pts, "Instance": inst, "Rotation": rot, "Scale": scale})
    geo = g.out(g.node("GeometryNodeRealizeInstances", {"Geometry": g.out(iop)}))
    mat = _material(kind, key)
    geo = g.out(g.node("GeometryNodeSetMaterial", {"Geometry": geo, "Material": mat}))
    splash_n = 0
    if kind == "rain" and args.get("splashes", True) and inten > 0:
        splash_n = int(min(8000, 0.35 * size.x * size.y * inten))
        sp = _splashes(g, splash_n, box, size, gz, seed)
        smat = _material("splash", f"{key} splash")
        sp = g.out(g.node("GeometryNodeSetMaterial", {"Geometry": sp, "Material": smat}))
        geo = g.join(geo, sp)
    if start is not None or end is not None:
        f = g.frame()
        ok = g.m("MULTIPLY", g.m("GREATER_THAN", f, float(start if start is not None else -1e9) - 0.5),
                 g.m("LESS_THAN", f, float(end if end is not None else 1e9) + 0.5))
        sw = g.node("GeometryNodeSwitch", input_type='GEOMETRY')
        g.put(sw, "Switch", ok)
        g.put(sw, "True", geo)
        geo = g.out(sw)
    ng.links.new(geo, gout.inputs[0])

    me = bpy.data.meshes.new(f"{TAG} {key}")
    o = bpy.data.objects.new(f"{TAG} {key}", me)
    o["ia_fx"] = key
    coll.objects.link(o)
    mod = o.modifiers.new(f"{TAG} {kind}", 'NODES')
    mod.node_group = ng
    o.hide_select = True
    if kind not in ("leaves",):
        for attr in ("visible_shadow",):
            if hasattr(o, attr):
                setattr(o, attr, False)
    return o, dict(mode=mode, box=_r(size, 2), centre=_r(centre, 2), particles=n, splashes=splash_n,
                   ground_z=round(gz, 3), intensity=inten, wind=wind, seed=seed,
                   frames=[start, end] if (start is not None or end is not None) else "all")


def _fog_bank(key, args, coll):
    sc = bpy.context.scene
    inten = max(0.0, min(2.0, float(args.get("intensity", 1.0))))
    wind = _vec(args.get("wind"), 2, "wind", [0.4, 0.15])
    seed = int(args.get("seed", 1))
    lo, hi = _bounds()
    area = args.get("area")
    if area is not None:
        if not isinstance(area, dict):
            raise ValueError("area must be {center: [x, y, z], size: [sx, sy, sz] | number}")
        ext = max(hi.x - lo.x, hi.y - lo.y, 10.0)
        size = Vector(_vec(area.get("size"), 3, "area.size", [ext, ext, max(2.0, 0.06 * ext)]))
        c = Vector(_vec(area.get("center"), 3, "area.center", list((lo + hi) / 2)))
        gz = float(args.get("ground", c.z if area.get("center") is not None and len(area["center"]) == 3
                            else _ground_at(Vector((c.x, c.y, hi.z + 1)), lo.z)))
    else:
        ext = max(hi.x - lo.x, hi.y - lo.y, 10.0)
        pad = 0.25 * ext
        size = Vector((hi.x - lo.x + 2 * pad, hi.y - lo.y + 2 * pad, min(25.0, max(1.8, 0.07 * ext))))
        c = (lo + hi) / 2
        gz = float(args.get("ground", _ground_at(Vector((c.x, c.y, hi.z + 1)), lo.z)))
    ext = max(size.x, size.y)
    # visibility inside the bank ~ 3 / density: ~25 m in a 30 m set, more open in a 1 km city
    dens = 0.3 * inten * max(0.08, min(1.5, 30.0 / ext)) * float(args.get("density_scale", 1.0))
    v = [(-0.5, -0.5, 0), (0.5, -0.5, 0), (0.5, 0.5, 0), (-0.5, 0.5, 0),
         (-0.5, -0.5, 1), (0.5, -0.5, 1), (0.5, 0.5, 1), (-0.5, 0.5, 1)]
    v = [(x * size.x, y * size.y, z * size.z) for x, y, z in v]
    f = [(0, 3, 2, 1), (4, 5, 6, 7), (0, 1, 5, 4), (1, 2, 6, 5), (2, 3, 7, 6), (3, 0, 4, 7)]
    me = bpy.data.meshes.new(f"{TAG} {key}")
    me.from_pydata(v, [], f)
    me.update()
    colour = (0.78, 0.8, 0.83)
    lf = bpy.data.materials.get("IA Look Fog")
    if lf is not None and lf.node_tree is not None:
        for n in lf.node_tree.nodes:
            if n.type == 'PRINCIPLED_VOLUME':
                colour = tuple(n.inputs["Color"].default_value[:3])
    mat, g, out = _shader_base(f"{TAG} {key}")
    tc = g.node("ShaderNodeTexCoord")
    mp = g.node("ShaderNodeMapping", {"Scale": 1.0 / max(2.0, 0.08 * ext)}, vector_type='POINT')
    mp.inputs["Location"].default_value = (seed * 17.13, seed * 5.71, 0.0)
    g.t.links.new(tc.outputs["Object"], mp.inputs["Vector"])
    noise = g.node("ShaderNodeTexNoise", {"Scale": 1.0, "Detail": 4.0, "Roughness": 0.55})
    g.t.links.new(mp.outputs[0], noise.inputs["Vector"])
    feat = max(2.0, 0.08 * ext)
    fps = _fps()
    for i, w in enumerate(wind[:2]):  # drift with the wind: a pure function of the frame (simple-expression driver)
        if abs(w) > 1e-6:
            fc = mp.inputs["Location"].driver_add("default_value", i)
            fc.driver.type = 'SCRIPTED'
            fc.driver.expression = f"{mp.inputs['Location'].default_value[i]:.4f} - frame*{w / fps / feat:.6f}"
    d = g.clamp01(g.m("MULTIPLY", g.m("SUBTRACT", g.out(noise, "Fac"), 0.36), 3.2))
    gx, gy, gzc = g.sep(tc.outputs["Generated"])
    height = g.m("POWER", g.clamp01(g.m("SUBTRACT", 1.0, gzc)), 1.2)
    edge = g.clamp01(g.m("MULTIPLY", g.m("MINIMUM", g.m("MINIMUM", gx, g.m("SUBTRACT", 1.0, gx)),
                                        g.m("MINIMUM", gy, g.m("SUBTRACT", 1.0, gy))), 6.0))
    dn = g.m("MULTIPLY", g.m("MULTIPLY", d, height), g.m("MULTIPLY", edge, dens))
    vol = g.node("ShaderNodeVolumePrincipled", {"Color": colour, "Anisotropy": 0.3})
    g.t.links.new(dn, vol.inputs["Density"])
    g.t.links.new(vol.outputs[0], out.inputs["Volume"])
    me.materials.append(mat)
    o = bpy.data.objects.new(f"{TAG} {key}", me)
    o["ia_fx"] = key
    o.location = (c.x, c.y, gz - 0.2)
    o.display_type = 'BOUNDS'
    o.hide_select = True
    if hasattr(o, "visible_shadow"):
        o.visible_shadow = False
    coll.objects.link(o)
    notes = []
    eev = getattr(sc, "eevee", None)
    if eev is not None and hasattr(eev, "volumetric_end"):
        need = ext * 1.2
        if sc.camera is not None:
            cp = sc.camera.matrix_world.translation
            need = max(need, (cp - Vector((c.x, c.y, gz))).length + 0.75 * ext)
        if eev.volumetric_end < need:
            eev.volumetric_end = need
            notes.append(f"EEVEE volumetric_end raised to {round(need)} m so the bank renders to its far edge")
    return o, dict(mode="area" if area is not None else "scene", box=_r(size, 2), centre=_r((c.x, c.y, gz), 2),
                   density=round(dens, 4), visibility_m=round(3.0 / max(dens, 1e-6), 1), colour=_r(colour),
                   wind=wind, ground_z=round(gz, 3), notes=notes)


def weather(args):
    kind = args.get("kind")
    if kind not in KINDS:
        near = difflib.get_close_matches(str(kind), KINDS, n=2)
        raise ValueError(f"unknown kind {kind!r}" + (f" (did you mean {near}?)" if near else "") +
                         f"; kinds: {list(KINDS)}")
    if kind == "none":
        gone = _remove_fx()
        return {"kind": "none", "removed": len(gone)}
    label = str(args.get("label") or "").strip()
    key = f"{kind} {label}" if label else kind
    t0 = time.time()
    removed = _remove_fx(key)
    coll = _collection(COLL)
    if kind == "fog_bank":
        o, info = _fog_bank(key, args, coll)
    else:
        o, info = _system(kind, key, args, coll)
    res = {"kind": kind, "object": o.name, "replaced": bool(removed)}
    res.update(info)
    res["seconds"] = round(time.time() - t0, 2)
    return res


# ---------------- physics ----------------
def _channelbag(o):
    ad = o.animation_data or o.animation_data_create()
    act = ad.action
    if act is None:
        act = bpy.data.actions.new(f"{o.name} physics")
        ad.action = act
    if ad.action_slot is None:
        slot = next((s for s in act.slots if s.target_id_type == 'OBJECT'), None) or \
            act.slots.new(id_type='OBJECT', name=o.name)
        ad.action_slot = slot
    if _anim is not None and hasattr(_anim, "action_ensure_channelbag_for_slot"):
        return _anim.action_ensure_channelbag_for_slot(act, ad.action_slot)
    return act


def _clear_keys(o, paths):
    ad = o.animation_data
    if not ad or not ad.action:
        return
    cb = _channelbag(o)
    for fc in [fc for fc in cb.fcurves if fc.data_path in paths or fc.data_path.startswith("rigid_body.")]:
        cb.fcurves.remove(fc)


def _keys(o, path, index, frames, values, interp='LINEAR'):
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
        k.interpolation = interp
    fc.update()
    return fc


def _ctx(o):
    return bpy.context.temp_override(object=o, active_object=o, selected_objects=[o],
                                     selected_editable_objects=[o])


def _rest_restore(o):
    """Put an object back the way it was before physics touched it (idempotent re-runs)."""
    st = o.get(PREST)
    if o.rigid_body is not None:
        with _ctx(o):
            bpy.ops.rigidbody.object_remove()
    for m in [m for m in o.modifiers if m.name.startswith(PTAG)]:
        o.modifiers.remove(m)
    vg = o.vertex_groups.get(f"{PTAG} Pin")
    if vg is not None:
        o.vertex_groups.remove(vg)
    if st:
        if st.get("keyed", True):  # scenes saved by older versions have no flag
            act = st.get("action")
            if act is None:
                _clear_keys(o, ("location", "rotation_euler", "rotation_quaternion"))
            else:  # physics keyed a copy: hand the object its own animation back
                work = o.animation_data.action if o.animation_data else None
                ad = o.animation_data_create()
                ad.action = act
                if st.get("slot") in act.slots:
                    ad.action_slot = act.slots[st["slot"]]
                if work is not None and work != act and work.users == 0:
                    bpy.data.actions.remove(work)
        if st.get("parent") is not None:
            o.parent = st["parent"]
            o.parent_type = st["parent_type"]
            o.parent_bone = st["parent_bone"]
            v = st["parent_inverse"]
            o.matrix_parent_inverse = Matrix([v[0:4], v[4:8], v[8:12], v[12:16]])
        o.rotation_mode = st["mode"]
        o.matrix_basis = Matrix([st["m"][0:4], st["m"][4:8], st["m"][8:12], st["m"][12:16]])
        o.hide_render = bool(st.get("hide_render", False))
        o.hide_viewport = bool(st.get("hide_viewport", False))
        del o[PREST]


def _rest_save(o):
    if o.get(PREST):
        return
    st = {"m": [x for row in o.matrix_basis for x in row], "mode": o.rotation_mode,
          "hide_render": o.hide_render, "hide_viewport": o.hide_viewport, "keyed": False}
    if o.parent is not None:
        st.update(parent=o.parent, parent_type=o.parent_type, parent_bone=o.parent_bone,
                  parent_inverse=[x for row in o.matrix_parent_inverse for x in row])
    o[PREST] = st


def _own_keys(o):
    """Before physics writes keys: work on a copy, so the object's own animation survives for _rest_restore."""
    st = o.get(PREST)
    if st is None or st["keyed"]:
        return
    ad = o.animation_data
    if ad and ad.action:
        st["action"] = ad.action
        slot = ad.action_slot.identifier if ad.action_slot else None
        if slot:
            st["slot"] = slot
        ad.action = ad.action.copy()
        if slot:
            ad.action_slot = ad.action.slots[slot]
    st["keyed"] = True


def _remove_chunks(src_names=None):
    gone = 0
    for o in list(bpy.data.objects):
        if o.name.startswith(f"{PTAG} ") and o.get("ia_phys_chunk") and \
                (src_names is None or o.get("ia_phys_chunk") in src_names):
            if o.rigid_body is not None:
                with _ctx(o):
                    bpy.ops.rigidbody.object_remove()
            me = o.data
            bpy.data.objects.remove(o, do_unlink=True)
            if me is not None and me.users == 0:
                bpy.data.meshes.remove(me)
            gone += 1
    for o in list(bpy.data.objects):
        if o.name == f"{PTAG} Wind" and (src_names is None):
            bpy.data.objects.remove(o, do_unlink=True)
    return gone


def _unparent(o):
    if o.parent is not None:
        mw = o.matrix_world.copy()
        o.parent = None
        o.matrix_world = mw


def _fracture(o, n, seed):
    """Split a mesh into up to n convex-ish voronoi cells (bisect + fill). Returns the new chunk objects."""
    rng = random.Random(seed)
    src = bmesh.new()
    src.from_mesh(o.data)
    if not src.verts:
        src.free()
        return []
    lo = Vector((min(v.co.x for v in src.verts), min(v.co.y for v in src.verts), min(v.co.z for v in src.verts)))
    hi = Vector((max(v.co.x for v in src.verts), max(v.co.y for v in src.verts), max(v.co.z for v in src.verts)))
    seeds = [Vector((rng.uniform(lo.x, hi.x), rng.uniform(lo.y, hi.y), rng.uniform(lo.z, hi.z)))
             for _ in range(n)]
    coll = _collection(PTAG)
    out = []
    for i, si in enumerate(seeds):
        bm = src.copy()
        for j, sj in enumerate(seeds):
            if i == j or not bm.verts:
                continue
            nrm = (sj - si)
            if nrm.length < 1e-6:
                continue
            res = bmesh.ops.bisect_plane(bm, geom=list(bm.verts) + list(bm.edges) + list(bm.faces),
                                         plane_co=(si + sj) / 2, plane_no=nrm.normalized(), clear_outer=True)
            cut = [e for e in res["geom_cut"] if isinstance(e, bmesh.types.BMEdge) and e.is_valid and e.is_boundary]
            if cut:
                try:
                    bmesh.ops.holes_fill(bm, edges=cut, sides=0)
                except Exception:
                    pass
        if len(bm.verts) < 4:
            bm.free()
            continue
        cen = sum((v.co for v in bm.verts), Vector()) / len(bm.verts)
        for v in bm.verts:
            v.co -= cen
        me = bpy.data.meshes.new(f"{PTAG} {o.name} chunk {i + 1:02d}")
        bm.to_mesh(me)
        bm.free()
        for mat in o.data.materials:
            me.materials.append(mat)
        ch = bpy.data.objects.new(me.name, me)
        ch["ia_phys_chunk"] = o.name
        ch.matrix_world = o.matrix_world @ Matrix.Translation(cen)
        coll.objects.link(ch)
        out.append(ch)
    src.free()
    return out


def _rb_world(sc, start, end):
    made = False
    if sc.rigidbody_world is None:
        with bpy.context.temp_override(scene=sc):
            bpy.ops.rigidbody.world_add()
        made = True
        sc["ia_phys_world"] = True
    rbw = sc.rigidbody_world
    rbw.enabled = True
    if rbw.collection is None:
        rbw.collection = bpy.data.collections.new("RigidBodyWorld")
    rbw.point_cache.frame_start = int(start)
    rbw.point_cache.frame_end = int(end)
    rbw.substeps_per_frame = max(rbw.substeps_per_frame, 10)
    rbw.solver_iterations = max(rbw.solver_iterations, 10)
    return rbw, made


def _collider_shape(o):
    """A flat ground keeps its exact mesh; a solid (plinth, table, rock) collides as its convex hull, which
    Bullet handles far more robustly than a triangle mesh (no tunnelling, no bounce-off on landing)."""
    d = sorted(o.dimensions)
    if d[0] < 0.02 * max(d[2], 1e-6) or len(o.data.vertices) > 200000:
        return 'MESH'
    return 'CONVEX_HULL'


def _rb_add(o, kind, shape, mass=None):
    if o.type != 'MESH':
        raise ValueError(f"{o.name!r} is a {o.type.lower()}, not a mesh: pass the mesh object(s)")
    if o.rigid_body is None:
        with _ctx(o):
            bpy.ops.rigidbody.object_add(type=kind)
    rb = o.rigid_body
    rb.type = kind
    rb.collision_shape = shape
    rb.friction = 0.7
    rb.restitution = 0.1
    rb.use_margin = True
    rb.collision_margin = 0.002
    if mass is not None:
        rb.mass = float(mass)
    return rb


def _lowest_z(o):
    dg = bpy.context.evaluated_depsgraph_get()
    ev = o.evaluated_get(dg)
    me = ev.to_mesh()
    try:
        mw = ev.matrix_world
        return min((mw @ v.co).z for v in me.vertices) if len(me.vertices) else mw.translation.z
    finally:
        ev.to_mesh_clear()


def _physics_rigid(sc, objs, cols, args, start, end, fracture):
    t0 = time.time()
    seed = int(args.get("seed", 1))
    drop = args.get("drop")
    h = float(drop.get("height", 2.0)) if isinstance(drop, dict) else (float(drop) if isinstance(drop, (int, float))
                                                                       and not isinstance(drop, bool) else 0.0)
    imp = _vec(args.get("impulse"), 3, "impulse", None)
    bodies = []
    notes = []
    for o in objs:
        _rest_save(o)
        _unparent(o)
        if o.rotation_mode != 'XYZ':
            o.rotation_mode = 'XYZ'  # converts quaternion (glTF) rotations
        if h:
            o.location.z += h
    bpy.context.view_layer.update()
    if fracture:
        n = max(2, min(40, int(args.get("chunks", 10))))
        for o in objs:
            ch = _fracture(o, n, seed)
            if len(ch) < 2:
                notes.append(f"{o.name}: could not split into chunks; it falls whole")
                bodies.append(o)
                for c in ch:
                    bpy.data.objects.remove(c, do_unlink=True)
                continue
            o.hide_render = True
            o.hide_viewport = True
            bodies += ch
    else:
        bodies = list(objs)
    rbw, made = _rb_world(sc, start, end)
    cshape = str(args.get("collider_shape", "auto")).upper()
    for c in cols:
        _rest_save(c)
        _rb_add(c, 'PASSIVE', _collider_shape(c) if cshape == "AUTO" else cshape)
    mass = args.get("mass")
    for b in bodies:
        if b.rotation_mode != 'XYZ':
            b.rotation_mode = 'XYZ'
        m = None
        if mass is not None:
            m = float(mass) / (len(bodies) / max(1, len(objs))) if fracture else float(mass)
        _rb_add(b, 'ACTIVE', 'CONVEX_HULL', m)
    fps = _fps()
    bake = args.get("bake", True)
    if bake or imp is not None:
        for b in bodies:
            _own_keys(b)
    if imp is not None:  # an initial velocity: animated (kinematic) for one frame along the impulse, then released
        # (Bullet takes the body's velocity at release only after two animated frames)
        fr = [start, start + 1, start + 2]
        for b in bodies:
            p0 = b.location.copy()
            ps = [p0 + Vector(imp) * (k / fps) for k in range(3)]
            for i in range(3):
                _keys(b, "location", i, fr, [p[i] for p in ps])
            b.rigid_body.kinematic = True
            _keys(b, "rigid_body.kinematic", 0, fr + [start + 3], [1, 1, 1, 0], 'CONSTANT')
    rbw.point_cache.frame_start = int(start)
    rbw.point_cache.frame_end = int(end)
    frames = list(range(int(start), int(end) + 1))
    track = {}
    sc.frame_set(int(start))
    for f in frames:
        sc.frame_set(f)
        for b in bodies:
            track.setdefault(b.name, []).append(b.matrix_world.copy())
    res_objs = []
    if bake:
        for b in bodies:
            _clear_keys(b, ("location", "rotation_euler"))
        for c in cols + bodies:
            if c.rigid_body is not None:
                with _ctx(c):
                    bpy.ops.rigidbody.object_remove()
        for b in bodies:
            ms = track[b.name]
            locs, eul = [], []
            prev = None
            for mw in ms:
                loc, q, _s = mw.decompose()
                e = q.to_euler('XYZ', prev) if prev is not None else q.to_euler('XYZ')
                prev = e
                locs.append(loc)
                eul.append(e)
            for i in range(3):
                _keys(b, "location", i, frames, [p[i] for p in locs])
                _keys(b, "rotation_euler", i, frames, [e[i] for e in eul])
        for c in cols:
            c.pop(PREST, None)
        if made:
            with bpy.context.temp_override(scene=sc):
                bpy.ops.rigidbody.world_remove()
            sc.pop("ia_phys_world", None)
        sc.frame_set(int(end))
    for b in bodies[:24]:
        ms = track[b.name]
        last, prev = ms[-1].translation, ms[max(0, len(ms) - 4)].translation
        res_objs.append({"name": b.name, "start": _r(ms[0].translation), "end": _r(last),
                         "settled": (last - prev).length * fps / 3 < 0.05})
    if len(bodies) > 24:
        notes.append(f"{len(bodies) - 24} more bodies not listed")
    if not bake:
        notes.append("not baked: the simulation re-runs live (cache in memory); bake: true for a final render")
    return {"bodies": len(bodies), "objects": res_objs, "frames_baked": len(frames) if bake else 0,
            "frames": [int(start), int(end)], "baked": bool(bake), "notes": notes,
            "seconds": round(time.time() - t0, 2)}


def _pin_group(o, pin):
    if pin in (None, False, ""):
        return None
    if isinstance(pin, str) and pin in o.vertex_groups:
        return pin
    sides = {"top": (2, 1), "bottom": (2, -1), "left": (0, -1), "right": (0, 1), "front": (1, -1), "back": (1, 1)}
    if pin not in sides:
        raise ValueError(f"pin must be one of {list(sides)} or a vertex group of {o.name!r}")
    ax, sg = sides[pin]
    mw = o.matrix_world
    vals = [(mw @ v.co)[ax] * sg for v in o.data.vertices]
    top = max(vals)
    span = top - min(vals)
    idx = [i for i, x in enumerate(vals) if x >= top - max(1e-4, 0.02 * span)]
    vg = o.vertex_groups.new(name=f"{PTAG} Pin")
    vg.add(idx, 1.0, 'REPLACE')
    return vg.name


def _physics_cloth(sc, objs, cols, args, start, end):
    t0 = time.time()
    drop = args.get("drop")
    h = float(drop.get("height", 0.0)) if isinstance(drop, dict) else (float(drop) if isinstance(drop, (int, float))
                                                                       and not isinstance(drop, bool) else 0.0)
    notes = []
    for c in cols:
        _rest_save(c)
        if c.type != 'MESH':
            raise ValueError(f"collider {c.name!r} is not a mesh")
        m = c.modifiers.new(f"{PTAG} Collision", 'COLLISION')
        c.collision.thickness_outer = 0.015
        c.collision.cloth_friction = 5.0
    wind = _vec(args.get("wind"), 2, "wind", None)
    if wind and (abs(wind[0]) + abs(wind[1])) > 0:
        w = bpy.data.objects.new(f"{PTAG} Wind", None)
        _collection(PTAG).objects.link(w)
        d = Vector((wind[0], wind[1], 0.0))
        w.rotation_euler = d.normalized().to_track_quat('Z', 'Y').to_euler()
        if w.field is not None:
            w.field.type = 'WIND'
            w.field.strength = d.length * 2.0
            w.field.noise = 0.6
            w.field.flow = 0.0
    caches = []
    for o in objs:
        if o.type != 'MESH':
            raise ValueError(f"{o.name!r} is a {o.type.lower()}, not a mesh: cloth needs a mesh (a plane, a sheet)")
        _rest_save(o)
        if h:
            o.location.z += h
        nv = len(o.data.vertices)
        if nv < 900:
            lv = max(1, min(6, math.ceil(math.log(900.0 / max(nv, 4), 4))))
            sub = o.modifiers.new(f"{PTAG} Subdiv", 'SUBSURF')
            sub.subdivision_type = 'SIMPLE'
            sub.levels = sub.render_levels = lv
            notes.append(f"{o.name}: {nv} vertices; a simple subdivision (level {lv}) gives the cloth room to fold")
        pin = _pin_group(o, args.get("pin"))
        cl = o.modifiers.new(f"{PTAG} Cloth", 'CLOTH')
        s = cl.settings
        s.quality = 6
        s.mass = float(args.get("mass", 0.3))
        s.tension_stiffness = s.compression_stiffness = 15.0
        s.shear_stiffness = 5.0
        s.bending_stiffness = float(args.get("stiffness", 0.5))
        s.air_damping = 1.0
        if pin:
            s.vertex_group_mass = pin
        cs = cl.collision_settings
        cs.use_collision = True
        cs.distance_min = 0.008
        cs.use_self_collision = bool(args.get("self_collision", False))
        pc = cl.point_cache
        pc.frame_start, pc.frame_end = int(start), int(end)
        caches.append((o, pc))
    bake = args.get("bake", True)
    baked = 0
    sc.frame_set(int(start))
    if bake:
        for o, pc in caches:
            try:
                with bpy.context.temp_override(scene=sc, point_cache=pc, object=o, active_object=o):
                    bpy.ops.ptcache.bake(bake=True)
            except Exception as e:  # fall back: fill the cache frame by frame
                notes.append(f"bake operator failed ({e}); cache filled by stepping frames")
                for f in range(int(start), int(end) + 1):
                    sc.frame_set(f)
            baked = max(baked, int(end) - int(start) + 1)
    else:
        for f in range(int(start), int(end) + 1):
            sc.frame_set(f)
        notes.append("not baked: the cloth re-simulates live; bake: true for a final render")
    sc.frame_set(int(end))
    res = []
    for o, pc in caches:
        res.append({"name": o.name, "lowest_z_end": round(_lowest_z(o), 3), "baked": bool(pc.is_baked)})
    return {"bodies": len(objs), "objects": res, "frames_baked": baked if bake else 0, "frames": [int(start), int(end)],
            "baked": bool(bake) and all(pc.is_baked for _o, pc in caches), "notes": notes,
            "seconds": round(time.time() - t0, 2)}


def physics(args):
    kind = args.get("kind")
    if kind not in PKINDS:
        near = difflib.get_close_matches(str(kind), PKINDS, n=2)
        raise ValueError(f"unknown kind {kind!r}" + (f" (did you mean {near}?)" if near else "") +
                         f"; kinds: {list(PKINDS)}")
    sc = bpy.context.scene
    objs = _names(args.get("objects"), "objects")
    cols = _names(args.get("collider"), "collider")
    if kind != "clear" and not objs:
        raise ValueError("objects: name the mesh object(s) to simulate")
    for c in cols:
        if c in objs:
            raise ValueError(f"{c.name!r} is in both objects and collider")
    # undo what an earlier run did to these objects (and colliders)
    src = [o.name for o in objs]
    _remove_chunks(src)
    for o in objs + cols:
        _rest_restore(o)
    bpy.context.view_layer.update()  # a re-run reads world positions right after the parents come back
    w = bpy.data.objects.get(f"{PTAG} Wind")
    if w is not None:
        bpy.data.objects.remove(w, do_unlink=True)
    if kind == "clear":
        if not objs:
            gone = _remove_chunks(None)
            for o in bpy.data.objects:
                if o.get(PREST):
                    _rest_restore(o)
            return {"kind": "clear", "chunks_removed": gone}
        return {"kind": "clear", "restored": src}
    start = int(args.get("start", sc.frame_start))
    end = int(args.get("end", sc.frame_end))
    if end <= start:
        raise ValueError("end must be after start")
    if end - start > 1500:
        raise ValueError("at most 1500 frames per run")
    if kind == "cloth":
        res = _physics_cloth(sc, objs, cols, args, start, end)
    else:
        res = _physics_rigid(sc, objs, cols, args, start, end, kind == "destruction")
    out = {"kind": kind}
    out.update(res)
    return out


COMMANDS = {"weather": (weather, "edit"), "physics": (physics, "edit")}
