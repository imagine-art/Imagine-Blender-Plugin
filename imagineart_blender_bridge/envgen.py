# SPDX-License-Identifier: GPL-3.0-or-later
"""Environments as kits: a procedural LAYOUT filled by instancing ImagineArt-generated pieces (plan items 11 + 12).

    env_build   -> city | street | interior | landscape | studio. Code lays out the ground, roads with lane markings,
                   pavements, block lots with setbacks, a plaza, a room shell with window and door openings, a terrain
                   with a path, a studio cyc. Kit pieces already in the scene (generated models or cutout cards) are
                   instanced into it; every slot with no kit piece gets a clean "IA Blocking ..." box and a line in
                   `needs` (what to generate). Named anchors ("IA Anchor <name>" empties) tell other tools where the
                   hero, the camera, the vista and the pavements are. Everything lives in collection "IA Env <kind>";
                   a re-run of the same kind replaces it.
    scatter     -> instance sources over a surface or along a line: grounded by ray-cast, no overlaps, avoid list,
                   optional camera frustum over the shot's frames. Reports what it placed and why it rejected the rest.
    env_anchors -> the anchors in the scene.

Instancing: a mesh source moves into its own collection "IA Kit <name>" under "IA Kit" (excluded from the view layer,
so the original no longer shows) with its bottom centre as the instance offset; each copy is a collection-instance
empty. A cutout card (an upright quad, usually tracking the camera) is copied as a linked duplicate that keeps facing
the camera. Procedural geometry here is layout and blocking only: everything visible should be replaced by
ImagineArt generations (ia.model3d, ia.cutout, ia.texture, ia.sky).
"""
import difflib
import json
import math
import random

import bmesh
import bpy
from mathutils import Matrix, Quaternion, Vector, noise

KINDS = ("city", "street", "interior", "landscape", "studio")
KIT_ROOT = "IA Kit"
TRACKERS = {'LOCKED_TRACK', 'TRACK_TO', 'DAMPED_TRACK'}
KERB = 0.15  # pavement height

# Blocking materials: neutral, so the layout reads at a glance and generated textures replace them.
MATS = {
    "asphalt": ((0.030, 0.031, 0.034), 0.86, 0.0),
    "pavement": ((0.30, 0.295, 0.28), 0.92, 0.0),
    "plaza": ((0.42, 0.40, 0.37), 0.85, 0.0),
    "marking": ((0.78, 0.78, 0.74), 0.55, 0.0),
    "blocking": ((0.52, 0.52, 0.53), 0.82, 0.0),
    "blocking green": ((0.10, 0.16, 0.07), 0.9, 0.0),
    "blocking bark": ((0.10, 0.07, 0.05), 0.9, 0.0),
    "metal": ((0.05, 0.05, 0.055), 0.4, 1.0),
    "plaster": ((0.78, 0.76, 0.72), 0.9, 0.0),
    "ceiling": ((0.85, 0.85, 0.84), 0.95, 0.0),
    "floor": ((0.34, 0.22, 0.13), 0.45, 0.0),
    "trim": ((0.88, 0.87, 0.85), 0.5, 0.0),
    "frame": ((0.04, 0.04, 0.045), 0.45, 0.6),
    "glass": ((0.9, 0.95, 1.0), 0.02, 0.0),
    "terrain": ((0.085, 0.11, 0.045), 0.95, 0.0),
    "path": ((0.30, 0.25, 0.18), 0.95, 0.0),
    "cyc": ((0.72, 0.72, 0.72), 0.7, 0.0),
    "plinth": ((0.86, 0.85, 0.83), 0.55, 0.0),
    "facade": ((0.52, 0.52, 0.53), 0.82, 0.0),
    "roof": ((0.16, 0.16, 0.165), 0.9, 0.0),
}

# Textures (env_build textures): metres one repeat covers, by surface, and what to generate when one is missing.
TILE = {"road": 4.0, "ground": 4.0, "pavement": 2.0, "plaza": 2.5, "roof": 4.0, "walls": 2.5, "floor": 2.0,
        "ceiling": 2.5, "terrain": 6.0, "path": 2.0}
STOREY_M = 3.4  # one storey of a generated facade
KIT_SCALE_MAX = 8.0  # a kit model blown up more than this has lost its texel density: use facade blocks instead
HERO_LOTS = 2  # lots that keep the kit model when the rest are facade blocks (plus the landmark)
NEED = {
    "road": "ia.texture: wet dark asphalt road surface, seamless, top-down, tile 4 m",
    "ground": "ia.texture: asphalt or ground surface, seamless, top-down, tile 4 m",
    "pavement": "ia.texture: concrete paving slabs pavement, seamless, top-down, tile 2 m",
    "plaza": "ia.texture: stone plaza paving, seamless, top-down, tile 2.5 m",
    "facade": "ia.texture (facade): 2-3 seamless front-on building facades in one city style, 4-8 storeys x 6-8 "
              "bays per image (low brick, mid concrete, tall glass), tile ~12-30 m",
    "roof": "ia.texture: flat roof gravel / tar membrane, seamless, top-down, tile 4 m",
    "walls": "ia.texture: interior wall finish (plaster or paint), seamless, tile 2.5 m",
    "floor": "ia.texture: floor (e.g. oak boards), seamless, top-down, tile 2 m",
    "terrain": "ia.texture: grass and earth ground, seamless, top-down, tile 6 m",
    "path": "ia.texture: dirt path / gravel, seamless, top-down, tile 2 m",
}


# ---------------- small helpers ----------------
def _near(name, pool):
    near = difflib.get_close_matches(name or "", pool, n=3)
    return f" (did you mean {near}?)" if near else ""


def _object(name):
    o = bpy.data.objects.get(name or "")
    if o is None:
        raise KeyError(f"no object named {name!r}" + _near(name, [x.name for x in bpy.data.objects]))
    return o


def _material(key, override=None):
    if override:
        m = bpy.data.materials.get(override)
        if m is None:
            raise KeyError(f"no material named {override!r}" + _near(override, [x.name for x in bpy.data.materials]))
        return m
    name = f"IA Env {key}"
    m = bpy.data.materials.get(name)
    if m is None:
        col, rough, metal = MATS[key]
        m = bpy.data.materials.new(name)
        m.use_nodes = True
        b = next((n for n in m.node_tree.nodes if n.type == 'BSDF_PRINCIPLED'), None)
        m.diffuse_color = (*col, 1.0)
        if b:
            b.inputs["Base Color"].default_value = (*col, 1.0)
            b.inputs["Roughness"].default_value = rough
            b.inputs["Metallic"].default_value = metal
            if key == "glass":
                b.inputs["Transmission Weight"].default_value = 1.0
                b.inputs["IOR"].default_value = 1.45
            if key == "blocking":  # a little value variation per building, so a block of boxes reads as many buildings
                nt = m.node_tree
                info = nt.nodes.new("ShaderNodeObjectInfo")
                ramp = nt.nodes.new("ShaderNodeMapRange")
                ramp.inputs["To Min"].default_value, ramp.inputs["To Max"].default_value = 0.7, 1.25
                mix = nt.nodes.new("ShaderNodeMix")
                mix.data_type, mix.blend_type = 'RGBA', 'MULTIPLY'
                mix.inputs["Factor"].default_value = 1.0
                nt.links.new(info.outputs["Random"], ramp.inputs["Value"])
                a = next(s for s in mix.inputs if s.identifier == "A_Color")
                bb = next(s for s in mix.inputs if s.identifier == "B_Color")
                a.default_value = (*col, 1.0)
                nt.links.new(ramp.outputs["Result"], bb)
                nt.links.new(next(s for s in mix.outputs if s.identifier == "Result_Color"), b.inputs["Base Color"])
    return m


def _collection(name, parent=None):
    c = bpy.data.collections.get(name)
    if c is None:
        c = bpy.data.collections.new(name)
    par = parent or bpy.context.scene.collection
    if c.name not in par.children:
        par.children.link(c)
    return c


def _layer_coll(lc, name):
    if lc.collection.name == name:
        return lc
    for ch in lc.children:
        r = _layer_coll(ch, name)
        if r:
            return r
    return None


def _clear(coll):
    """Delete every object in the collection (and child collections), then orphaned meshes they used."""
    meshes = set()
    for c in [coll] + list(coll.children_recursive):
        for o in list(c.objects):
            if o.type == 'MESH' and o.data:
                meshes.add(o.data.name)
            bpy.data.objects.remove(o, do_unlink=True)
    for c in list(coll.children_recursive):
        bpy.data.collections.remove(c)
    for n in meshes:
        me = bpy.data.meshes.get(n)
        if me and me.users == 0:
            bpy.data.meshes.remove(me)


def _r(v, n=2):
    return [round(float(x), n) for x in v]


def _smooth(a, b, x):
    t = max(0.0, min(1.0, (x - a) / (b - a)))
    return t * t * (3 - 2 * t)


class MB:
    """Accumulate boxes and faces into one mesh; material slots by key."""
    def __init__(self):
        self.bm = bmesh.new()
        self.mats = []

    def _mi(self, key):
        if key not in self.mats:
            self.mats.append(key)
        return self.mats.index(key)

    def box(self, x0, y0, z0, x1, y1, z1, mat="blocking", bottom=False, top=None):
        if x1 - x0 < 1e-4 or y1 - y0 < 1e-4 or z1 - z0 < 1e-4:
            return
        v = [self.bm.verts.new(p) for p in ((x0, y0, z0), (x1, y0, z0), (x1, y1, z0), (x0, y1, z0),
                                            (x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1))]
        idx = [(4, 5, 6, 7), (0, 1, 5, 4), (1, 2, 6, 5), (2, 3, 7, 6), (3, 0, 4, 7)]
        if bottom:
            idx.append((0, 3, 2, 1))
        mi = self._mi(mat)
        ti = self._mi(top) if top else mi  # the roof can wear another material than the walls
        for k, f in enumerate(idx):
            self.bm.faces.new([v[i] for i in f]).material_index = ti if k == 0 else mi

    def face(self, pts, mat):
        f = self.bm.faces.new([self.bm.verts.new(p) for p in pts])
        f.material_index = self._mi(mat)
        return f

    def grid(self, xs, ys, zf, mat):
        """A height-field grid: xs, ys sample positions, zf(x, y) -> z."""
        rows = [[self.bm.verts.new((x, y, zf(x, y))) for x in xs] for y in ys]
        mi = self._mi(mat)
        for j in range(len(ys) - 1):
            for i in range(len(xs) - 1):
                self.bm.faces.new((rows[j][i], rows[j][i + 1], rows[j + 1][i + 1], rows[j + 1][i])).material_index = mi

    def empty(self):
        return len(self.bm.faces) == 0

    def build(self, name, coll, mats=None, smooth=False, surface=False):
        me = bpy.data.meshes.new(name)
        self.bm.normal_update()
        self.bm.to_mesh(me)
        self.bm.free()
        uv = me.uv_layers.new(name="UVMap")
        for p in me.polygons:  # box projection in metres, so any tiling texture has a sane scale
            n = p.normal
            ax = max(range(3), key=lambda i: abs(n[i]))
            u_i, v_i = [(1, 2), (0, 2), (0, 1)][ax]
            for li in p.loop_indices:
                co = me.vertices[me.loops[li].vertex_index].co
                uv.data[li].uv = (co[u_i] * 0.25, co[v_i] * 0.25)
        if smooth:
            for p in me.polygons:
                p.use_smooth = True
        for k in self.mats:
            me.materials.append(_material(k, (mats or {}).get(k)))
        o = bpy.data.objects.new(name, me)
        coll.objects.link(o)
        if surface:
            o["ia_surface"] = True
        return o


# ---------------- kit pieces and instancing ----------------
def _world_pts(o):
    pts = []
    for x in [o] + list(o.children_recursive):
        if x.type == 'MESH' and x.data and len(x.data.vertices):
            mw = x.matrix_world
            vs = x.data.vertices
            step = max(1, len(vs) // 4000)
            pts += [mw @ vs[i].co for i in range(0, len(vs), step)]
        elif x.instance_type == 'COLLECTION' and x.instance_collection:
            c = x.instance_collection
            m = x.matrix_world @ Matrix.Translation(-c.instance_offset)
            for y in c.all_objects:
                if y.type == 'MESH':
                    pts += [m @ y.matrix_world @ Vector(b) for b in y.bound_box]
    return pts


def _bbox(o):
    pts = _world_pts(o)
    if not pts:
        return None
    lo = Vector((min(p.x for p in pts), min(p.y for p in pts), min(p.z for p in pts)))
    hi = Vector((max(p.x for p in pts), max(p.y for p in pts), max(p.z for p in pts)))
    return lo, hi


def _is_card(o):
    if o.type != 'MESH' or len(o.data.polygons) > 4:
        return False
    return any(c.type in TRACKERS for c in o.constraints) or o.name.startswith("ImagineArt cutout")


def _kit(name):
    """Register a scene object as a kit piece. Returns its info: size (w, d, h), card or not, and the collection."""
    o = _object(name)
    if o.type not in {'MESH', 'EMPTY'}:
        raise ValueError(f"{o.name} is a {o.type.lower()}: a kit piece is a mesh, a model's root empty or a card")
    kc_name = f"{KIT_ROOT} {o.name}"[:63]
    kc = bpy.data.collections.get(kc_name)
    bpy.context.view_layer.update()
    if kc is not None and o.name in kc.objects:
        w, d, h = kc.get("ia_size", (1, 1, 1))
        return {"name": o.name, "obj": o, "coll": kc, "card": bool(kc.get("ia_card")), "w": w, "d": d, "h": h,
                "bc": Vector(kc.instance_offset), "native": float(kc.get("ia_native", max(w, d, h))),
                "tex_px": int(kc.get("ia_tex_px", 0))}
    bb = _bbox(o)
    if bb is None:
        raise ValueError(f"{o.name} has no geometry to instance")
    lo, hi = bb
    w, d, h = hi.x - lo.x, hi.y - lo.y, hi.z - lo.z
    bc = Vector(((lo.x + hi.x) / 2, (lo.y + hi.y) / 2, lo.z))
    card = _is_card(o)
    root = _collection(KIT_ROOT)
    lc = _layer_coll(bpy.context.view_layer.layer_collection, root.name)
    if lc:
        lc.exclude = True
    kc = bpy.data.collections.new(kc_name)
    root.children.link(kc)
    for x in [o] + list(o.children_recursive):
        for c in list(x.users_collection):
            c.objects.unlink(x)
        kc.objects.link(x)
    kc.instance_offset = bc
    kc["ia_size"] = [w, d, h]
    kc["ia_card"] = card
    native, px = _native(o)
    kc["ia_native"] = native or max(w, d, h)
    kc["ia_tex_px"] = px
    return {"name": o.name, "obj": o, "coll": kc, "card": card, "w": w, "d": d, "h": h, "bc": bc,
            "native": float(kc["ia_native"]), "tex_px": px}


def _native(o):
    """The model's size as generated (its meshes' own bounds, before any object scale) and its largest texture's
    pixel size: together they say how far the model has been blown up and how many texels a metre still gets."""
    lo, hi, px = None, None, 0
    for x in [o] + list(o.children_recursive):
        if x.type != 'MESH' or not x.data or not len(x.data.vertices):
            continue
        b = [Vector(c) for c in x.bound_box]
        l2 = Vector((min(p.x for p in b), min(p.y for p in b), min(p.z for p in b)))
        h2 = Vector((max(p.x for p in b), max(p.y for p in b), max(p.z for p in b)))
        lo = l2 if lo is None else Vector(map(min, lo, l2))
        hi = h2 if hi is None else Vector(map(max, hi, h2))
        for sl in x.material_slots:
            m = sl.material
            if m and m.node_tree:
                for n in m.node_tree.nodes:
                    if n.type == 'TEX_IMAGE' and n.image is not None:
                        px = max(px, int(max(n.image.size[0], n.image.size[1])))
    return (max(hi - lo) if lo is not None else 0.0), px


def _place(info, loc, yaw, s, coll, name, cam=None, normal=None):
    """One instance of a kit piece, its bottom centre at loc, turned yaw radians, uniformly scaled s."""
    loc = Vector(loc)
    if info["card"]:
        src = info["obj"]
        c = src.copy()
        c.name = name
        c.parent = None
        c.matrix_world = src.matrix_world.copy()
        coll.objects.link(c)
        c.scale = src.matrix_world.to_scale() * s
        c.location = loc + (src.matrix_world.translation - info["bc"]) * s
        cam = cam or bpy.context.scene.camera
        tr = [k for k in c.constraints if k.type in TRACKERS]
        if cam:
            for k in tr:
                k.target = cam
            if not tr:
                k = c.constraints.new('LOCKED_TRACK')
                k.target, k.track_axis, k.lock_axis = cam, 'TRACK_NEGATIVE_Y', 'LOCK_Z'
        else:
            c.rotation_mode = 'XYZ'
            c.rotation_euler.z += yaw
        c["ia_instance_of"] = info["name"]
        return c
    e = bpy.data.objects.new(name, None)
    e.instance_type = 'COLLECTION'
    e.instance_collection = info["coll"]
    e.empty_display_size = max(0.2, 0.25 * max(info["w"], info["d"]) * s)
    e.location = loc
    q = Quaternion((0, 0, 1), yaw)
    if normal is not None:
        q = Vector((0, 0, 1)).rotation_difference(Vector(normal)) @ q
    e.rotation_euler = q.to_euler()
    e.scale = (s, s, s)
    e["ia_instance_of"] = info["name"]
    coll.objects.link(e)
    return e


def _fit(info, w, d, h=None, yaw=0.0):
    """Uniform scale that fits the piece into a w x d (x h) slot at yaw (quarter turns swap w and d)."""
    pw, pd = (info["d"], info["w"]) if abs(math.sin(yaw)) > 0.7 else (info["w"], info["d"])
    r = [w / max(pw, 1e-3), d / max(pd, 1e-3)]
    if info["card"]:
        r = [w / max(info["w"], 1e-3)]
    if h:
        r.append(h / max(info["h"], 1e-3))
    return min(r)


def _size_for(info, role):
    """Scale so a piece reads at a believable size for its role (generated GLBs arrive ~2 m whatever they are)."""
    h, L = info["h"], max(info["w"], info["d"], info["h"])
    if role == "tree":
        return 1.0 if 3.0 <= h <= 25 else 7.5 / max(h, 1e-3)
    from . import models
    kind = models.kind_from_text(info["name"].replace("_", " ").replace(".", " "))
    if kind in models.SIZES:
        return models.SIZES[kind] / max(L, 1e-3)
    if role == "lamp":
        return 1.0 if 3.5 <= h <= 9 else 5.5 / max(h, 1e-3)
    return 1.0 if 0.3 <= L <= 4.0 else 1.0 / max(L, 1e-3)


def _kits(kit):
    out = {}
    for role in ("buildings", "props", "trees", "furniture"):
        names = (kit or {}).get(role) or []
        if isinstance(names, str):
            names = [names]
        out[role] = [_kit(n) for n in names]
    extra = set(kit or {}) - {"buildings", "props", "trees", "furniture"}
    if extra:
        raise ValueError(f"unknown kit roles {sorted(extra)}: use buildings, props, trees, furniture")
    return out


# ---------------- textures (generated ImagineArt images -> materials) ----------------
SURFACES = ("road", "ground", "pavement", "plaza", "facade", "roof", "walls", "floor", "ceiling", "terrain", "path")


def _tex_entries(v):
    """A textures value -> list of {path | material, tile?, storeys?, bays?}."""
    if v in (None, "", []):
        return []
    items = v if isinstance(v, (list, tuple)) else [v]
    out = []
    for it in items:
        if isinstance(it, dict):
            e = dict(it)
            if not (e.get("path") or e.get("material")):
                raise ValueError(f"texture entry {it} needs path (a generated image) or material (a name)")
        elif isinstance(it, str):
            e = {"material": it} if bpy.data.materials.get(it) is not None else {"path": it}
        else:
            raise ValueError(f"texture entry {it!r}: give an image path, a material name or {{path, tile}}")
        if e.get("path"):
            import os
            p = bpy.path.abspath(e["path"])
            if not os.path.isfile(p):
                raise FileNotFoundError(f"texture image not found: {e['path']}")
            e["path"] = p
        elif bpy.data.materials.get(e["material"]) is None:
            raise KeyError(f"no material named {e['material']!r}" + _near(e["material"], [m.name for m in bpy.data.materials]))
        out.append(e)
    return out


def _with_tmp(fn):
    """scene_kit's builders assign to meshes: build on a throwaway mesh, keep only the material."""
    me = bpy.data.meshes.new("IA tmp texture target")
    ob = bpy.data.objects.new("IA tmp texture target", me)
    try:
        return fn(ob.name)
    finally:
        bpy.data.objects.remove(ob, do_unlink=True)
        if me.users == 0:
            bpy.data.meshes.remove(me)


def _surface_mat(key, e):
    """A generated tileable image -> a seamless material at the surface's real tile size (scene_kit.make_material:
    box projection in metres, per-object offset, no visible repeat, roughness and bump from the albedo)."""
    import os
    from . import scene_kit
    if e.get("material"):
        m = bpy.data.materials[e["material"]]
        return m, {"material": m.name, "source": "material"}
    tile = float(e.get("tile") or TILE.get(key, 2.0))
    label = f"Env {key} {os.path.splitext(os.path.basename(e['path']))[0]}"
    r = _with_tmp(lambda n: scene_kit.make_material(e["path"], [n], tile, label))
    m = bpy.data.materials[r["material"]]
    img = next((n.image for n in m.node_tree.nodes if n.type == 'TEX_IMAGE' and n.image is not None
                and n.image.size[0] > 64), None)
    px = img.size[0] if img else 0
    return m, {"material": m.name, "tile_m": tile, "px_per_m": round(px / tile, 1) if px else None}


def _facade_mat(e):
    """A generated facade image -> an IA Facade material whose repeat is sized from the image's own rhythm (bays and
    storeys read from its pixels, STOREY_M a storey), with piers on the corners and floor lines on the ground."""
    import os
    from . import scene_kit
    if e.get("material"):
        m = bpy.data.materials[e["material"]]
        bay = float(m.get("ia_bay_m", 3.0))
        return m, {"material": m.name, "bay_m": bay, "storey_m": float(m.get("ia_storey_m", STOREY_M)),
                   "source": "material"}
    g = scene_kit.facade_grid(e["path"]) or {"bays": 4, "storeys": 4, "phase": [0.0, 0.0], "aspect": 1.0}
    bays = int(e.get("bays") or g["bays"])
    storeys = int(e.get("storeys") or g["storeys"])
    tile_v = storeys * float(e.get("storey_m") or STOREY_M)
    tile = float(e.get("tile") or tile_v * g.get("aspect", 1.0))
    tile_v = tile / g.get("aspect", 1.0)  # make_facade's repeat height follows the image's aspect
    # sanity: a bay is 1.2-4.5 m wide; a misread rhythm (half or double) is corrected
    while tile / bays > 4.5 and bays < 64:
        bays *= 2
    while tile / bays < 1.2 and bays % 2 == 0 and bays > 2:
        bays //= 2
    ph = e.get("phase") or g["phase"]
    align = {"bays": bays, "storeys": storeys, "phase": ph}
    label = f"Env {os.path.splitext(os.path.basename(e['path']))[0]}"
    r = _with_tmp(lambda n: scene_kit.make_facade(e["path"], [n], tile, label, windows=[bays, storeys], align=align))
    m = bpy.data.materials[r["material"]]
    img = scene_kit._image(e["path"])
    return m, {"material": m.name, "tile_m": round(tile, 2), "bays": bays, "storeys": storeys,
               "bay_m": round(tile / bays, 3), "storey_m": round(tile_v / storeys, 3),
               "px_per_m": round(img.size[0] / tile, 1)}


def _textures(kind, tex):
    """Build every textured surface's material. Returns (mats: {key: material name}, facades: [info], report)."""
    tex = dict(tex or {})
    alias = {"terrain": "ground", "path": "road"} if kind == "landscape" else {}
    bad = set(tex) - set(SURFACES)
    if bad:
        raise ValueError(f"unknown texture surfaces {sorted(bad)}: use {list(SURFACES)}")
    mats, facades, rep = {}, [], {}
    for key, v in tex.items():
        es = _tex_entries(v)
        if not es:
            continue
        if key == "facade":
            for e in es:
                m, info = _facade_mat(e)
                facades.append(info)
            rep["facade"] = facades
            continue
        m, info = _surface_mat(key, es[0])
        mats[alias.get(key, key)] = m.name
        rep[key] = info
    return mats, facades, rep


# ---------------- anchors ----------------
def _anchor(coll, kind, name, at, points=None, look_at=None):
    full = f"IA Anchor {name}"
    old = bpy.data.objects.get(full)
    if old:
        bpy.data.objects.remove(old, do_unlink=True)
    e = bpy.data.objects.new(full, None)
    e.empty_display_type = 'SINGLE_ARROW' if look_at else ('CIRCLE' if points else 'PLAIN_AXES')
    e.empty_display_size = 1.0
    e.location = Vector(at)
    e["ia_env"], e["ia_anchor"] = kind, name
    if points:
        e["ia_points"] = json.dumps([_r(p) for p in points])
    if look_at:
        e["ia_look_at"] = _r(look_at)
        e.rotation_euler = (Vector(look_at) - Vector(at)).to_track_quat('-Z', 'Y').to_euler()
    coll.objects.link(e)
    return e


def _anchor_info(e):
    d = {"kind": e.get("ia_env"), "at": _r(e.matrix_world.translation)}
    if e.get("ia_points"):
        d["points"] = json.loads(e["ia_points"])
    if e.get("ia_look_at"):
        d["look_at"] = list(e["ia_look_at"])
    return d


def _transform_all(coll, M):
    """Move/turn the whole layout (built at the origin) into place, anchors' stored points and look-ats too."""
    for o in coll.all_objects:
        if o.parent is None:
            o.matrix_world = M @ o.matrix_world
        if o.get("ia_points"):
            o["ia_points"] = json.dumps([_r(M @ Vector(p)) for p in json.loads(o["ia_points"])])
        if o.get("ia_look_at"):
            o["ia_look_at"] = _r(M @ Vector(o["ia_look_at"]))


# ---------------- urban (city, street) ----------------
def _lots(rect, rng, maxs, mins, out, depth=0):
    x0, y0, x1, y1 = rect
    w, d = x1 - x0, y1 - y0
    big = depth >= 1 and rng.random() < 0.10 and w * d < 2.2 * maxs * maxs  # now and then one big footprint
    if (w <= maxs and d <= maxs) or big or depth > 9 or (w < 2 * mins and d < 2 * mins):
        out.append(rect)
        return
    if (w >= d and w >= 2 * mins) or d < 2 * mins:
        t = x0 + w * rng.uniform(0.35, 0.65)
        _lots((x0, y0, t, y1), rng, maxs, mins, out, depth + 1)
        _lots((t, y0, x1, y1), rng, maxs, mins, out, depth + 1)
    else:
        t = y0 + d * rng.uniform(0.35, 0.65)
        _lots((x0, y0, x1, t), rng, maxs, mins, out, depth + 1)
        _lots((x0, t, x1, y1), rng, maxs, mins, out, depth + 1)


def _block_building(mb, fp, h, rng):
    """A placeholder building with real massing: podium, setback tower, second setback, cornice, roof plant."""
    x0, y0, x1, y1 = fp
    z = KERB
    w, d = x1 - x0, y1 - y0
    if h > 34 and min(w, d) > 12:
        pod = min(h * 0.4, rng.uniform(10, 20))
        mb.box(x0, y0, z, x1, y1, z + pod)
        mb.box(x0 - 0.3, y0 - 0.3, z + pod, x1 + 0.3, y1 + 0.3, z + pod + 0.5)  # cornice
        i = min(w, d) * rng.uniform(0.12, 0.24)
        x0, y0, x1, y1 = x0 + i, y0 + i, x1 - i, y1 - i
        z += pod + 0.5
        if h > 90 and min(x1 - x0, y1 - y0) > 10:
            mid = KERB + h * rng.uniform(0.6, 0.75)
            mb.box(x0, y0, z, x1, y1, mid)
            i = min(x1 - x0, y1 - y0) * rng.uniform(0.12, 0.2)
            x0, y0, x1, y1, z = x0 + i, y0 + i, x1 - i, y1 - i, mid
        mb.box(x0, y0, z, x1, y1, KERB + h)
    else:
        mb.box(x0, y0, z, x1, y1, z + h)
        if h < 30 and rng.random() < 0.7:  # parapet line on low buildings
            mb.box(x0 - 0.15, y0 - 0.15, z + h - 0.6, x1 + 0.15, y1 + 0.15, z + h)
    if rng.random() < 0.6:  # roof plant
        cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
        a, b = (x1 - x0) * rng.uniform(0.15, 0.3), (y1 - y0) * rng.uniform(0.15, 0.3)
        mb.box(cx - a, cy - b, KERB + h, cx + a, cy + b, KERB + h + rng.uniform(2, 4.5))


def _facade_block(coll, name, fp, h, rng, fac, mats):
    """A building mass wearing a generated facade: walls in whole bays (so every corner lands on a pier), height in
    whole storeys from the ground (floor lines level all round), setback tiers also in whole bays, roofs and roof
    plant in the roof material. Its own object with its origin on the footprint's corner, so the facade material's
    per-building offset and tint differ from its neighbours'."""
    bay, storey = float(fac["bay_m"]), float(fac["storey_m"])
    x0, y0, x1, y1 = fp
    nx, ny = max(2, int((x1 - x0) / bay + 1e-6)), max(2, int((y1 - y0) / bay + 1e-6))
    W, D = nx * bay, ny * bay
    ox, oy = (x0 + x1) / 2 - W / 2, (y0 + y1) / 2 - D / 2
    floors = max(2, int(round((h - KERB) / storey)))
    top = floors * storey
    mb = MB()
    i0, j0, i1, j1, z = 0, 0, nx, ny, 0.0
    if top > 34 and min(W, D) > 12 and min(nx, ny) >= 5:
        pf = max(2, min(int(floors * 0.4), rng.randint(3, 6)))  # podium storeys
        mb.box(0, 0, 0, W, D, pf * storey, "facade", top="roof")
        k = max(1, int(min(nx, ny) * rng.uniform(0.12, 0.24)))
        i0, j0, i1, j1, z = k, k, nx - k, ny - k, pf * storey
        if top > 90 and min(i1 - i0, j1 - j0) >= 5:
            mf = max(pf + 2, int(floors * rng.uniform(0.6, 0.75)))
            mb.box(i0 * bay, j0 * bay, z, i1 * bay, j1 * bay, mf * storey, "facade", top="roof")
            k = max(1, int(min(i1 - i0, j1 - j0) * rng.uniform(0.12, 0.2)))
            i0, j0, i1, j1, z = i0 + k, j0 + k, i1 - k, j1 - k, mf * storey
    mb.box(i0 * bay, j0 * bay, z, i1 * bay, j1 * bay, top, "facade", top="roof")
    if rng.random() < 0.6:  # roof plant
        cx, cy = (i0 + i1) * bay / 2, (j0 + j1) * bay / 2
        a, b = (i1 - i0) * bay * rng.uniform(0.12, 0.25), (j1 - j0) * bay * rng.uniform(0.12, 0.25)
        mb.box(cx - a, cy - b, top, cx + a, cy + b, top + rng.uniform(2, 4.5), "roof")
    o = mb.build(name, coll, {"facade": fac["material"], "roof": mats.get("roof")})
    o.location = (ox, oy, 0.0)
    o["ia_facade_block"] = fac["material"]
    return o


def _markings(mb, seg):
    """Lane markings on one road segment: edge lines, centre line (double solid or dashed), lane dashes, zebras."""
    ax, c, w, a, b, lanes = seg["axis"], seg["c"], seg["w"], seg["a"], seg["b"], seg["lanes"]
    z = 0.006

    def strip(u, v0, v1, width):  # u across the road, v along it
        if v1 - v0 < 0.1:
            return
        if ax == "y":
            mb.face([(u - width / 2, v0, z), (u + width / 2, v0, z), (u + width / 2, v1, z), (u - width / 2, v1, z)], "marking")
        else:
            mb.face([(v0, u - width / 2, z), (v1, u - width / 2, z), (v1, u + width / 2, z), (v0, u + width / 2, z)], "marking")

    zebra = 3.2
    s0, s1 = a + 1.0 + zebra + 1.2, b - 1.0 - zebra - 1.2
    if s1 <= s0:
        return
    for side in (-1, 1):
        strip(c + side * (w / 2 - 0.35), s0, s1, 0.12)
    if lanes >= 4:
        strip(c - 0.15, s0, s1, 0.12)
        strip(c + 0.15, s0, s1, 0.12)
        for side in (-1, 1):
            u = c + side * w / 4
            v = s0
            while v < s1:
                strip(u, v, min(v + 3.0, s1), 0.12)
                v += 9.0
    else:
        v = s0
        while v < s1:
            strip(c, v, min(v + 3.0, s1), 0.12)
            v += 7.0
    for v0 in (a + 1.0, b - 1.0 - zebra):  # zebra crossings
        u = c - w / 2 + 0.6
        while u + 0.5 < c + w / 2 - 0.4:
            if ax == "y":
                mb.face([(u, v0, z), (u + 0.5, v0, z), (u + 0.5, v0 + zebra, z), (u, v0 + zebra, z)], "marking")
            else:
                mb.face([(v0, u, z), (v0 + zebra, u, z), (v0 + zebra, u + 0.5, z), (v0, u + 0.5, z)], "marking")
            u += 1.0


def _tree_box(mb, x, y, z, rng, h=None):
    h = h or rng.uniform(6.5, 9.0)
    t = 0.18
    mb.box(x - t, y - t, z, x + t, y + t, z + h * 0.45, "blocking bark")
    r = h * rng.uniform(0.22, 0.3)
    mb.box(x - r, y - r, z + h * 0.35, x + r, y + r, z + h, "blocking green")


def _lamp_box(mb, x, y, z, toward):
    mb.box(x - 0.09, y - 0.09, z, x + 0.09, y + 0.09, z + 6.0, "metal")
    ax, ay = toward
    ex, ey = x + ax * 1.6, y + ay * 1.6
    mb.box(min(x, ex) - 0.06, min(y, ey) - 0.06, z + 5.85, max(x, ex) + 0.06, max(y, ey) + 0.06, z + 6.0, "metal")
    mb.box(ex - 0.3, ey - 0.15, z + 5.7, ex + 0.3, ey + 0.15, z + 5.85, "metal")


def _block_width(city, avenue, block, pavement):
    """The width of the blocks beside the avenue: `block`, or what fits in a small city."""
    room = (city - avenue) / 2
    if block * 0.5 < room:
        return block
    if room < 2 * pavement + 9.0:  # the pavements, and a lot between them
        raise ValueError(f"a city must be at least {avenue + 4 * pavement + 18:.0f} m wide (got {city:g}): make it larger, "
                         "or use kind street")
    return room


def _urban(kind, coll, size, rng, style, kits, mats, density, facades=()):
    """Shared by city and street: blocks (pavement slab, BSP lots, buildings), roads, markings, street furniture.
    Buildings: kit models when they keep their texel density; facade blocks (generated facades on box masses) when
    the kit would be blown up past KIT_SCALE_MAX (the kit then stays on the hero lots and the landmark)."""
    city = kind == "city"
    W, D = size
    hw, hd = W / 2, D / 2
    pave = float(style.get("pavement", 3.5 if city else 4.0))
    out = {"needs": [], "placeholders": 0, "instances": 0, "anchors": {}, "texel_density": {}}
    if city:
        aw = float(style.get("avenue_width", 18.0))
        sw = float(style.get("street_width", 10.0))
        bx, by = style.get("block", [60.0, 45.0]) if isinstance(style.get("block"), (list, tuple)) \
            else (float(style.get("block", 60.0)), float(style.get("block", 60.0)) * 0.75)
        hmin, hmax = style.get("heights", [12.0, 150.0])
        profile = style.get("height_profile", "tall_centre")
        # blocks along x: outward from the avenue at x = 0
        bx = _block_width(W, aw, bx, pave)
        xs = []
        x = aw / 2
        while x + bx * 0.5 < hw:
            xs.append((x, min(x + bx, hw + bx * 0.25)))
            x += bx + sw
        xs = [(-b, -a) for a, b in reversed(xs)] + xs
        ny = max(1, int(round((D + sw) / (by + sw))))
        y_start = -(ny * by + (ny - 1) * sw) / 2
        ys = [(y_start + i * (by + sw), y_start + i * (by + sw) + by) for i in range(ny)]
    else:
        aw = float(style.get("street_width", 11.0))
        sw = 12.0
        depth = float(style.get("lot_depth", 20.0))
        hmin, hmax = style.get("heights", [12.0, 38.0])
        profile = style.get("height_profile", "even")
        xs = [(-aw / 2 - pave - depth, -aw / 2), (aw / 2, aw / 2 + pave + depth)]
        cut = -hd + D * 0.62
        ys = [(-hd, cut - sw / 2), (cut + sw / 2, hd)]
    # plaza: east of the avenue, the block nearest the middle
    plaza_i = (len(xs) // 2, min(range(len(ys)), key=lambda j: abs((ys[j][0] + ys[j][1]) / 2))) if city else None
    ground = MB()
    G = max(W, D) * (3.0 if city else 4.0)
    ground.face([(-G, -G, 0), (G, -G, 0), (G, G, 0), (-G, G, 0)], "asphalt")
    gobj = ground.build("IA Env ground", coll, {"asphalt": mats.get("road") or mats.get("ground")}, surface=True)
    gobj["ia_surface_kind"] = "road"
    pav, mk, blk, props = MB(), MB(), MB(), MB()
    lots = []
    for i, (x0, x1) in enumerate(xs):
        for j, (y0, y1) in enumerate(ys):
            is_plaza = (i, j) == plaza_i
            pav.box(x0, y0, 0, x1, y1, KERB, "plaza" if is_plaza else "pavement")
            if is_plaza:
                continue
            inner = (x0 + pave, y0 + pave, x1 - pave, y1 - pave)
            rs = []
            _lots(inner, rng, float(style.get("lot_max", 28.0 if city else 22.0)) / max(0.6, density) ** 0.5, 9.0, rs)
            for r in rs:
                touches = r[0] <= inner[0] + 1e-3 or r[2] >= inner[2] - 1e-3 or r[1] <= inner[1] + 1e-3 or r[3] >= inner[3] - 1e-3
                if not touches:  # a courtyard
                    continue
                sb = [rng.uniform(0.0, 1.4) if abs(r[k] - inner[k]) < 1e-3 else 0.6 for k in range(4)]
                fp = (r[0] + sb[0], r[1] + sb[1], r[2] - sb[2], r[3] - sb[3])
                if fp[2] - fp[0] < 5 or fp[3] - fp[1] < 5:
                    continue
                cx, cy = (fp[0] + fp[2]) / 2, (fp[1] + fp[3]) / 2
                if profile == "tall_centre":
                    dn = min(1.0, math.hypot(cx / hw, cy / hd) / 1.2)
                    base = hmin + (hmax - hmin) * (1 - dn) ** 1.7
                    h = base * rng.uniform(0.45, 1.15) * (1.5 if rng.random() < 0.08 * (1 - dn) else 1.0)
                elif profile == "random":
                    h = rng.uniform(hmin, hmax)
                else:  # even
                    h = rng.uniform(hmin, hmax)
                h = max(hmin * 0.8, round(h / 3.6) * 3.6)
                # quarter turn that puts the building's local -Y toward the nearest street
                dists = [fp[0] - x0, fp[1] - y0, x1 - fp[2], y1 - fp[3]]
                side = dists.index(min(dists))
                yaw = [-math.pi / 2, 0.0, math.pi / 2, math.pi][side]
                lots.append({"fp": fp, "h": h, "c": (cx, cy), "yaw": yaw})
    # roads and markings
    segs = []
    for j, (y0, y1) in enumerate(ys):
        for k in range(len(xs) - 1):
            g0, g1 = xs[k][1], xs[k + 1][0]
            segs.append({"axis": "y", "c": (g0 + g1) / 2, "w": g1 - g0, "a": y0, "b": y1,
                         "lanes": 4 if g1 - g0 > 14 else 2})
    for j in range(len(ys) - 1):
        g0, g1 = ys[j][1], ys[j + 1][0]
        for k, (x0, x1) in enumerate(xs):
            segs.append({"axis": "x", "c": (g0 + g1) / 2, "w": g1 - g0, "a": x0, "b": x1, "lanes": 2})
    for s in segs:
        _markings(mk, s)
    # buildings
    bk = kits["buildings"]
    td = out["texel_density"]
    mode = str(style.get("buildings", "auto")).lower()
    if mode not in ("auto", "kit", "blocks"):
        raise ValueError(f"style.buildings must be auto, kit or blocks (got {mode!r})")
    ranked = sorted(lots, key=lambda L: L["h"])

    def kit_scale(info, L, yaw):
        fp = L["fp"]
        s_fp = _fit(info, fp[2] - fp[0], fp[3] - fp[1], yaw=yaw)
        s = max(min(s_fp, 1.3 * L["h"] / max(info["h"], 1e-3)), 0.45 * s_fp)
        return min(s, 320.0 / max(info["h"], 1e-3))

    def blown(info, s):  # how far past its generated size, and texels per metre along its longest side
        world = max(info["w"], info["d"], info["h"]) * s
        return world / max(info.get("native") or world, 1e-6), (info.get("tex_px") or 0) / max(world, 1e-6)
    factor = 0.0
    if bk and lots:
        med = sorted(lots, key=lambda L: (L["fp"][2] - L["fp"][0]) * (L["fp"][3] - L["fp"][1]))[len(lots) // 2]
        factor = max(blown(i, kit_scale(i, med, med["yaw"]))[0] for i in bk)
    use_blocks = bool(facades) and (mode == "blocks" or (mode == "auto" and (not bk or factor > KIT_SCALE_MAX)))
    hero = set()
    if use_blocks and bk:
        n_hero = max(0, int(style.get("hero_lots", HERO_LOTS)))
        hero = {id(L) for L in ranked[len(ranked) - n_hero:]} if n_hero else set()
    kit_lots = [L for L in ranked if id(L) in hero] if use_blocks else (ranked if bk else [])
    kit_stats = {}
    if kit_lots:
        order = sorted(range(len(bk)), key=lambda i: bk[i]["h"] / max(bk[i]["w"], bk[i]["d"], 1e-3))
        for n, L in enumerate(kit_lots):
            f = n / max(1, len(kit_lots) - 1)
            pick = order[min(len(order) - 1, max(0, int(f * len(order) + rng.uniform(-0.6, 0.6))))]
            info = bk[pick]
            fp = L["fp"]
            yaw = L["yaw"] + (math.pi if rng.random() < 0.15 else 0.0)
            s = kit_scale(info, L, yaw)
            _place(info, (L["c"][0], L["c"][1], KERB), yaw, s, coll, f"IA Env building {ranked.index(L) + 1:03d}")
            out["instances"] += 1
            fx, px = blown(info, s)
            kit_stats.setdefault(info["name"], []).append((fx, px))
    for name, v in kit_stats.items():
        td[f"kit {name}"] = {"buildings": len(v), "scale_x": round(sum(a for a, _ in v) / len(v), 1),
                             "px_per_m": round(sum(b for _, b in v) / len(v), 1),
                             "role": "hero lots" if use_blocks else "every lot"}
    if use_blocks:
        fstats = {}
        rest = [L for L in ranked if id(L) not in hero]
        for n, L in enumerate(rest):
            f = n / max(1, len(rest) - 1)  # facades are listed low-rise first: taller lots take later ones
            fac = facades[min(len(facades) - 1, max(0, int(f * len(facades) + rng.uniform(-0.45, 0.45))))]
            _facade_block(coll, f"IA Env facade building {ranked.index(L) + 1:03d}", L["fp"], L["h"], rng, fac, mats)
            fstats[fac["material"]] = fstats.get(fac["material"], 0) + 1
        for fac in facades:
            if fac["material"] in fstats:
                td[f"facade {fac['material']}"] = {"buildings": fstats[fac["material"]], "px_per_m": fac.get("px_per_m"),
                                                   "bay_m": fac["bay_m"], "storey_m": fac["storey_m"]}
        out["facade_blocks"] = len(rest)
        out["building_mode"] = "facade blocks" + (f" + kit on {len(kit_lots)} hero lots" if kit_lots else "")
    elif bk:
        out["building_mode"] = "kit"
        if factor > KIT_SCALE_MAX:
            out["needs"].append(f"{NEED['facade']} — the kit is blown up x{factor:.0f} on a typical lot, so its "
                                f"texture smears; with facades the lots become facade blocks (kit on hero lots)")
    else:
        out["building_mode"] = "blocking"
        for n, L in enumerate(lots):
            mb = MB()
            _block_building(mb, L["fp"], L["h"], rng)
            mb.build(f"IA Blocking building {n + 1:03d}", coll, {"blocking": mats.get("walls")})
            out["placeholders"] += 1
        out["needs"].append(f"{min(6, max(3, len(lots) // 30))} building models in one style (ia.model3d: "
                            f"varied heights, mid-rise to tower; they fill {len(lots)} lots) or facade textures")
        out["needs"].append(NEED["facade"])
    out["kit_scale_x"] = round(factor, 1) if bk else None
    # street furniture along the main road's pavements
    main = [s for s in segs if s["axis"] == "y" and abs(s["c"]) < 1e-3] or [s for s in segs if s["axis"] == "y"]
    lamp_spots, tree_spots = [], []
    step = 22.0 / max(0.4, density)
    for s in main:
        for side in (-1, 1):
            u = s["c"] + side * (s["w"] / 2 + 0.8)
            v = s["a"] + 5.0
            while v < s["b"] - 5.0:
                lamp_spots.append((u, v, -side))
                if v + step / 2 < s["b"] - 5.0:
                    tree_spots.append((u, v + step / 2))
                v += step
    pk, tk = kits["props"], kits["trees"]
    for n, (u, v, toward) in enumerate(lamp_spots):
        if pk:
            info = pk[n % len(pk)]
            _place(info, (u, v, KERB), (math.pi / 2 if toward > 0 else -math.pi / 2), _size_for(info, "lamp"),
                   coll, f"IA Env prop {n + 1:03d}")
            out["instances"] += 1
        else:
            _lamp_box(props, u, v, KERB, (toward, 0))
    if not pk and lamp_spots:
        props.build("IA Blocking street lamps", coll, {})
        out["placeholders"] += 1
        out["needs"].append(f"1 street lamp model (ia.model3d; {len(lamp_spots)} along the pavements)")
    trees = MB()
    for n, (u, v) in enumerate(tree_spots):
        if tk:
            info = tk[n % len(tk)]
            _place(info, (u, v, KERB), rng.uniform(-math.pi, math.pi), _size_for(info, "tree") * rng.uniform(0.85, 1.15),
                   coll, f"IA Env tree {n + 1:03d}")
            out["instances"] += 1
        else:
            _tree_box(trees, u, v, KERB, rng)
    # plaza: a ring of trees, benches, a clear centre for the hero moment
    anchors = out["anchors"]
    if plaza_i:
        (x0, x1), (y0, y1) = xs[plaza_i[0]], ys[plaza_i[1]]
        pc = ((x0 + x1) / 2, (y0 + y1) / 2)
        ring = []
        for t in range(int(10 * density) + 4):
            a = 2 * math.pi * t / (int(10 * density) + 4)
            ring.append((pc[0] + math.cos(a) * (x1 - x0) * 0.36, pc[1] + math.sin(a) * (y1 - y0) * 0.36))
        for n, (u, v) in enumerate(ring):
            if tk:
                info = tk[n % len(tk)]
                _place(info, (u, v, KERB), rng.uniform(-math.pi, math.pi), _size_for(info, "tree") * rng.uniform(0.8, 1.1),
                       coll, f"IA Env plaza tree {n + 1:02d}")
                out["instances"] += 1
            else:
                _tree_box(trees, u, v, KERB, rng, rng.uniform(5.5, 7.5))
        anchors["plaza"] = (pc[0], pc[1], KERB)
        anchors["hero_spot"] = (x0 + 1.8, pc[1], KERB)  # plaza pavement, at the avenue kerb
    if not trees.empty():
        trees.build("IA Blocking trees", coll, {})
        out["placeholders"] += 1
        out["needs"].append("1-3 street tree models or tree cutout cards (ia.model3d / ia.cutout, one species)")
    po = pav.build("IA Env pavements", coll, {"pavement": mats.get("pavement") or mats.get("floor"),
                                               "plaza": mats.get("plaza") or mats.get("pavement") or mats.get("floor")},
                   surface=True)
    po["ia_surface_kind"] = "pavement"
    if not mk.empty():
        mk.build("IA Env lane markings", coll, {})
    # landmark closing the vista at the end of the main road
    y_end = ys[-1][1]
    lm = (0.0, y_end + 30.0) if city else (0.0, hd + 26.0)
    lw = 34.0 if city else max(aw + 2 * pave + 8, 22.0)
    MBp = MB()
    MBp.box(lm[0] - lw / 2 - 4, lm[1] - lw / 2 - 4, 0, lm[0] + lw / 2 + 4, lm[1] + lw / 2 + 4, KERB, "pavement")
    MBp.build("IA Env landmark plinth", coll, {"pavement": mats.get("pavement") or mats.get("floor")}, surface=True)
    if bk:
        info = max(bk, key=lambda i: i["h"] / max(i["w"], i["d"], 1e-3))
        s = min(_fit(info, lw, lw), 360.0 / max(info["h"], 1e-3))
        _place(info, (lm[0], lm[1], KERB), math.pi, s, coll, "IA Env landmark")
        out["instances"] += 1
    elif facades:  # the tallest facade on a landmark-sized block stands in
        _facade_block(coll, "IA Env landmark", (lm[0] - lw / 2, lm[1] - lw / 2, lm[0] + lw / 2, lm[1] + lw / 2),
                      (170.0 if city else 48.0), random.Random(rng.random()), facades[-1], mats)
        out["needs"].append("optional: 1 landmark building model (ia.model3d) to close the vista at the end of the "
                            + ("avenue" if city else "street") + " (a facade block stands in)")
    else:
        mb = MB()
        _block_building(mb, (lm[0] - lw / 2, lm[1] - lw / 2, lm[0] + lw / 2, lm[1] + lw / 2),
                        (170.0 if city else 48.0), random.Random(rng.random()))
        mb.build("IA Blocking landmark", coll, {"blocking": mats.get("walls")})
        out["placeholders"] += 1
        out["needs"].append("1 landmark building model that closes the vista at the end of the "
                            + ("avenue" if city else "street"))
    y_begin = ys[0][0]
    edge = aw / 2 + pave / 2
    anchors.update({
        ("avenue_start" if city else "street_start"): (0.0, y_begin, 0.0),
        ("avenue_end" if city else "street_end"): (0.0, y_end, 0.0),
        "vista_end": (lm[0], lm[1], KERB),
        "pavement_left": {"points": [(-edge, y_begin + 2, KERB), (-edge, y_end - 2, KERB)]},
        "pavement_right": {"points": [(edge, y_begin + 2, KERB), (edge, y_end - 2, KERB)]},
    })
    if "hero_spot" not in anchors:
        anchors["hero_spot"] = (edge, ys[0][1] - 8.0, KERB)
        anchors["crossing"] = (0.0, (ys[0][1] + ys[1][0]) / 2, 0.0)
    hy = anchors["hero_spot"][1]
    cam = (-aw / 8, hy - (48.0 if city else 30.0), 1.6)
    anchors["camera_spot"] = {"at": cam, "look_at": (aw * 0.1, hy + 60.0, 9.0 if city else 5.0)}
    out["ground"] = gobj.name
    out["lots"] = len(lots)
    return out


# ---------------- interior ----------------
def _wall(mb, axis, f0, f1, u0, u1, H, openings, mat="plaster"):
    """A wall along axis ('x' or 'y') between u0..u1, thickness f0..f1, with (a, b, z0, z1) openings."""
    def bx(a, b, z0, z1):
        if axis == "x":
            mb.box(a, f0, z0, b, f1, z1, mat)
        else:
            mb.box(f0, a, z0, f1, b, z1, mat)
    u = u0
    for a, b, z0, z1 in sorted(openings):
        bx(u, a, 0, H)
        bx(a, b, 0, z0)
        bx(a, b, z1, H)
        u = b
    bx(u, u1, 0, H)


def _frame(fr, axis, f, a, b, z0, z1, depth=0.12, t=0.05, mullion=True, sill=True):
    """Window/door casing on the inside face f of a wall."""
    def bx(p0, p1, q0, q1, z_0, z_1):
        if axis == "x":
            fr.box(p0, q0, z_0, p1, q1, z_1, "frame")
        else:
            fr.box(q0, p0, z_0, q1, p1, z_1, "frame")
    q0, q1 = f - depth / 2, f + depth / 2
    bx(a - t, a, q0, q1, z0, z1)
    bx(b, b + t, q0, q1, z0, z1)
    bx(a - t, b + t, q0, q1, z1, z1 + t)
    if sill:
        bx(a - t, b + t, q0 - 0.04, q1, z0 - t, z0)
    if mullion:
        m = (a + b) / 2
        bx(m - t / 2, m + t / 2, q0, q1, z0, z1)


def _interior(coll, style, kits, mats, rng, size):
    W = float(style.get("w", size[0] if size else 6.0))
    D = float(style.get("d", size[1] if size else 5.0))
    H = float(style.get("h", 2.8))
    nwin = int(style.get("windows", 2))
    door = style.get("door", True)
    t = 0.18
    out = {"needs": [], "placeholders": 0, "instances": 0, "anchors": {}}
    shell, fr, glass = MB(), MB(), MB()
    shell.box(-W / 2 - t, -D / 2 - t, -0.12, W / 2 + t, D / 2 + t, 0, "floor", bottom=True)
    if style.get("ceiling", True):
        shell.box(-W / 2 - t, -D / 2 - t, H, W / 2 + t, D / 2 + t, H + 0.12, "ceiling", bottom=True)
    ww, wh = style.get("window_size", [min(1.5, W / (nwin + 1) * 0.9), 1.65])
    sill = float(style.get("sill", 0.75))
    wins = []
    for k in range(nwin):
        c = -W / 2 + W * (k + 1) / (nwin + 1)
        wins.append((c - ww / 2, c + ww / 2, sill, sill + wh))
    _wall(shell, "x", D / 2, D / 2 + t, -W / 2 - t, W / 2 + t, H, wins)      # window wall (back, +Y)
    _wall(shell, "x", -D / 2 - t, -D / 2, -W / 2 - t, W / 2 + t, H, [])       # front wall (behind the camera)
    dy = -D / 2 + 0.6
    dw = 0.95
    _wall(shell, "y", -W / 2 - t, -W / 2, -D / 2, D / 2, H, [(dy, dy + dw, 0.0, 2.1)] if door else [])
    _wall(shell, "y", W / 2, W / 2 + t, -D / 2, D / 2, H, [])
    for a, b, z0, z1 in wins:
        _frame(fr, "x", D / 2 + 0.03, a, b, z0, z1)
        glass.box(a, D / 2 + 0.08, z0, b, D / 2 + 0.09, z1, "glass")
    if door:
        _frame(fr, "y", -W / 2 + 0.01, dy, dy + dw, 0.0, 2.1, depth=t + 0.04, mullion=False, sill=False)
    sk = 0.1  # skirting boards
    trim = fr
    trim.box(-W / 2, D / 2 - 0.015, 0, W / 2, D / 2, sk, "trim")
    trim.box(-W / 2, -D / 2, 0, W / 2, -D / 2 + 0.015, sk, "trim")
    trim.box(W / 2 - 0.015, -D / 2, 0, W / 2, D / 2, sk, "trim")
    if door:
        trim.box(-W / 2, -D / 2, 0, -W / 2 + 0.015, dy - 0.05, sk, "trim")
        trim.box(-W / 2, dy + dw + 0.05, 0, -W / 2 + 0.015, D / 2, sk, "trim")
    else:
        trim.box(-W / 2, -D / 2, 0, -W / 2 + 0.015, D / 2, sk, "trim")
    shell.build("IA Env room shell", coll, {"plaster": mats.get("walls"), "floor": mats.get("floor"),
                                             "ceiling": mats.get("ceiling")}, surface=True)
    fr.build("IA Env window frames and trim", coll, {})
    glass.build("IA Env window glass", coll, {})
    # furniture slots: (spot, centre, size w d h, yaw); yaw 0 = front faces -Y (toward the camera side)
    yb = D / 2 - 0.5
    slots = [
        ("sofa", (0.0, yb, 0.0), (2.2, 0.95, 0.85), 0.0),
        ("table", (0.0, yb - 1.55, 0.0), (1.1, 0.6, 0.42), 0.0),
        ("armchair", (-W / 2 + 1.1, yb - 1.6, 0.0), (0.85, 0.85, 0.9), math.pi / 2 - 0.35),
        ("rug", (0.0, yb - 1.35, 0.0), (2.8, 2.0, 0.015), 0.0),
        ("plant", (-W / 2 + 0.45, D / 2 - 0.45, 0.0), (0.55, 0.55, 1.4), 0.0),
        ("lamp", (W / 2 - 0.4, D / 2 - 0.4, 0.0), (0.4, 0.4, 1.6), 0.0),
        ("shelf", (-W / 2 + 0.2, D / 2 - 1.55, 0.0), (1.6, 0.35, 1.9), math.pi / 2),
    ]
    words = {"sofa": ("sofa", "couch", "settee"), "table": ("table", "desk"), "armchair": ("chair", "armchair"),
             "rug": ("rug", "carpet"), "plant": ("plant", "tree", "fern", "palm"), "lamp": ("lamp", "light"),
             "shelf": ("shelf", "bookcase", "cabinet", "sideboard")}
    pieces = kits["furniture"] + kits["props"] + kits["trees"]
    free = [s[0] for s in slots]
    assign = {}
    for info in pieces:
        nm = info["name"].lower()
        spot = next((s for s in free if any(w in nm for w in words[s])), None)
        if spot:
            assign[spot] = info
            free.remove(spot)
    for info in pieces:
        if info not in assign.values() and free:
            assign[free.pop(0)] = info
    unused = [i["name"] for i in pieces if i not in assign.values()]
    ph = MB()
    missing = []
    for spot, c, (sw_, sd_, sh_), yaw in slots:
        info = assign.get(spot)
        if info:
            _place(info, c, yaw, _fit(info, sw_, sd_, sh_ if spot != "rug" else None, yaw=yaw), coll,
                   f"IA Env {spot}")
            out["instances"] += 1
            continue
        missing.append(spot)
        x, y, _ = c
        R = Matrix.Rotation(yaw, 4, 'Z')
        m = MB()
        if spot == "sofa":
            m.box(-sw_ / 2, -sd_ / 2, 0.08, sw_ / 2, sd_ / 2, 0.45)
            m.box(-sw_ / 2, sd_ / 2 - 0.22, 0.45, sw_ / 2, sd_ / 2, sh_)
            m.box(-sw_ / 2, -sd_ / 2, 0.45, -sw_ / 2 + 0.2, sd_ / 2, 0.65)
            m.box(sw_ / 2 - 0.2, -sd_ / 2, 0.45, sw_ / 2, sd_ / 2, 0.65)
        elif spot == "armchair":
            m.box(-sw_ / 2, -sd_ / 2, 0.08, sw_ / 2, sd_ / 2, 0.45)
            m.box(-sw_ / 2, sd_ / 2 - 0.18, 0.45, sw_ / 2, sd_ / 2, sh_)
        elif spot == "table":
            m.box(-sw_ / 2, -sd_ / 2, sh_ - 0.04, sw_ / 2, sd_ / 2, sh_)
            m.box(-sw_ / 2 + 0.1, -sd_ / 2 + 0.1, 0, sw_ / 2 - 0.1, sd_ / 2 - 0.1, sh_ - 0.04)
        elif spot == "plant":
            m.box(-0.18, -0.18, 0, 0.18, 0.18, 0.4)
            m.box(-sw_ / 2, -sd_ / 2, 0.4, sw_ / 2, sd_ / 2, sh_, "blocking green")
        elif spot == "lamp":
            m.box(-0.15, -0.15, 0, 0.15, 0.15, 0.03, "metal")
            m.box(-0.02, -0.02, 0, 0.02, 0.02, sh_ - 0.3, "metal")
            m.box(-0.2, -0.2, sh_ - 0.35, 0.2, 0.2, sh_)
        else:
            m.box(-sw_ / 2, -sd_ / 2, 0, sw_ / 2, sd_ / 2, sh_)
        o = m.build(f"IA Blocking {spot}", coll, {"blocking": mats.get("furniture")})
        o.matrix_world = Matrix.Translation((x, y, 0)) @ R
        out["placeholders"] += 1
    if missing:
        out["needs"].append(f"{len(missing)} furniture models in one interior style (ia.model3d): " + ", ".join(missing))
    out["needs"].append("a view for the windows (ia.backdrop or ia.sky)")
    a = out["anchors"]
    a["centre"] = (0.0, 0.0, 0.0)
    a["window_wall"] = (0.0, D / 2, sill + wh / 2)
    a["sofa_spot"] = (0.0, yb, 0.0)
    a["table_spot"] = (0.0, yb - 1.55, 0.42)
    a["door"] = (-W / 2, dy + dw / 2, 0.0)
    a["camera_spot"] = {"at": (W / 2 - 0.45, -D / 2 + 0.45, 1.45), "look_at": (-0.35, D / 2 - 0.9, 0.75)}
    out["unused"] = unused
    out["room"] = [W, D, H]
    return out


# ---------------- landscape ----------------
def _landscape(coll, style, kits, mats, rng, size, density, seed):
    S = max(size)
    half = S / 2
    relief = float(style.get("relief", 22.0))
    pw = float(style.get("path_width", 2.6))
    off = Vector((seed * 13.7, seed * 7.1, seed * 3.3))
    out = {"needs": [], "placeholders": 0, "instances": 0, "anchors": {}}

    def px(y):
        return 0.12 * S * math.sin(y / (0.14 * S)) + 0.05 * S * math.sin(y / (0.055 * S) + 1.3)

    def fbm(x, y, f, octs=5):
        v, amp, tot = 0.0, 1.0, 0.0
        for k in range(octs):
            v += amp * noise.noise(Vector((x * f, y * f, 0.0)) + off * (k + 1))
            tot += amp
            amp *= 0.5
            f *= 2.0
        return v / tot

    def hgt(x, y):
        dp = abs(x - px(y))
        mask = _smooth(pw * 1.5, pw * 14, dp)
        hills = relief * (0.55 + 0.9 * fbm(x, y, 1.0 / (0.25 * S)))
        rim = _smooth(0.5, 1.0, max(abs(x), abs(y)) / half) * relief * 2.6 * (0.7 + 0.6 * fbm(x, y, 1.0 / (0.2 * S), 3))
        return 3.0 * math.sin(y / (0.18 * S)) + mask * hills + rim

    N = int(style.get("resolution", 150))
    grid = [-half + S * i / N for i in range(N + 1)]
    ter = MB()
    ter.grid(grid, grid, hgt, "terrain")
    tobj = ter.build("IA Env terrain", coll, {"terrain": mats.get("ground")}, smooth=True, surface=True)
    # path strip
    pts = []
    y = -half * 0.96
    while y <= half * 0.9:
        pts.append(Vector((px(y), y, 0.0)))
        y += 2.0
    pmb = MB()
    prev = None
    for k, p in enumerate(pts):
        nxt = pts[min(k + 1, len(pts) - 1)] - pts[max(k - 1, 0)]
        n = Vector((nxt.y, -nxt.x, 0)).normalized()
        L = p - n * pw / 2
        R = p + n * pw / 2
        Lv = pmb.bm.verts.new((L.x, L.y, hgt(L.x, L.y) + 0.06))
        Rv = pmb.bm.verts.new((R.x, R.y, hgt(R.x, R.y) + 0.06))
        if prev:
            pmb.bm.faces.new((prev[0], prev[1], Rv, Lv)).material_index = pmb._mi("path")
        prev = (Lv, Rv)
    pmb._mi("path")
    pmb.build("IA Env path", coll, {"path": mats.get("road")}, smooth=True)

    def on_path(x, y, r):
        return abs(x - px(y)) < pw / 2 + r + 1.5

    # trees: clustered by low-frequency noise, kept off the path
    tk = kits["trees"]
    want = int((70 if tk else 30) * density)
    placed, tries, spots = 0, 0, []
    while placed < want and tries < want * 60:
        tries += 1
        x, y = rng.uniform(-half * 0.85, half * 0.85), rng.uniform(-half * 0.85, half * 0.85)
        if fbm(x, y, 1.0 / (0.12 * S), 2) < 0.05 or on_path(x, y, 4.0):
            continue
        if any((x - a) ** 2 + (y - b) ** 2 < 6.0 ** 2 for a, b in spots):
            continue
        spots.append((x, y))
        placed += 1
    tb = MB()
    for n, (x, y) in enumerate(spots):
        z = hgt(x, y)
        if tk:
            info = tk[n % len(tk)]
            _place(info, (x, y, z - 0.1), rng.uniform(-math.pi, math.pi), _size_for(info, "tree") * rng.uniform(0.75, 1.3),
                   coll, f"IA Env tree {n + 1:03d}")
            out["instances"] += 1
        else:
            _tree_box(tb, x, y, z - 0.1, rng, rng.uniform(6, 12))
    if not tb.empty():
        tb.build("IA Blocking trees", coll, {})
        out["placeholders"] += 1
        out["needs"].append("2-4 tree models or tree cutout cards of one species family (ia.model3d / ia.cutout)")
    # rocks along the path edges
    pk = kits["props"]
    rb = MB()
    for n in range(int(14 * density)):
        y = rng.uniform(-half * 0.8, half * 0.8)
        side = rng.choice((-1, 1))
        x = px(y) + side * (pw / 2 + rng.uniform(1.5, 6.0))
        z = hgt(x, y)
        if pk:
            info = pk[n % len(pk)]
            _place(info, (x, y, z - 0.15), rng.uniform(-math.pi, math.pi), _size_for(info, "rock") * rng.uniform(0.6, 1.4),
                   coll, f"IA Env rock {n + 1:02d}")
            out["instances"] += 1
        else:
            r = rng.uniform(0.4, 1.2)
            rb.box(x - r, y - r * 0.8, z - 0.2, x + r, y + r * 0.8, z + r * 0.9, "blocking")
    if not rb.empty():
        rb.build("IA Blocking rocks", coll, {})
        out["placeholders"] += 1
        out["needs"].append("1-3 rock models (ia.model3d)")
    bk = kits["buildings"]
    yb = half * 0.25
    bx = px(yb) + 14.0
    if bk:
        info = bk[0]
        _place(info, (bx, yb, hgt(bx, yb) - 0.2), math.pi / 2, _size_for(info, "house"), coll, "IA Env building")
        out["instances"] += 1
    if not mats.get("ground"):
        out["needs"].append("a sky (ia.sky)")
    a = out["anchors"]
    hy = -half * 0.15
    a["hero_spot"] = (px(hy), hy, hgt(px(hy), hy) + 0.06)
    a["path"] = {"points": [(p.x, p.y, hgt(p.x, p.y) + 0.06) for p in pts[::10]]}
    a["path_start"] = (pts[0].x, pts[0].y, hgt(pts[0].x, pts[0].y))
    a["path_end"] = (pts[-1].x, pts[-1].y, hgt(pts[-1].x, pts[-1].y))
    a["building_spot"] = (bx, yb, hgt(bx, yb))
    vy = half * 0.97
    a["vista"] = (px(vy), vy, hgt(px(vy), vy))
    cy = -half * 0.32
    a["camera_spot"] = {"at": (px(cy) + 1.2, cy, hgt(px(cy), cy) + 1.7), "look_at": a["hero_spot"]}
    out["ground"] = tobj.name
    return out


# ---------------- studio ----------------
def _studio(coll, style, kits, mats, size):
    W = float(style.get("w", size[0] if size else 10.0))
    D = float(style.get("d", size[1] if size else 8.0))
    H = float(style.get("h", 5.0))
    R = min(float(style.get("radius", 2.0)), D / 2, H)
    out = {"needs": [], "placeholders": 0, "instances": 0, "anchors": {}}
    yb = D / 2 - R
    prof = [(-D / 2, 0.0)] + [(yb + R * math.cos(t), R + R * math.sin(t))
                              for t in [-math.pi / 2 + (math.pi / 2) * k / 16 for k in range(17)]] + [(D / 2, H)]
    mb = MB()
    vs = [[mb.bm.verts.new((x, y, z)) for (y, z) in prof] for x in (-W / 2, W / 2)]
    mi = mb._mi("cyc")
    for k in range(len(prof) - 1):
        mb.bm.faces.new((vs[0][k], vs[1][k], vs[1][k + 1], vs[0][k + 1])).material_index = mi
    mb.build("IA Env cyc", coll, {"cyc": mats.get("ground") or mats.get("floor")}, smooth=True, surface=True)
    py = float(style.get("product_y", 0.6))
    ph = float(style.get("plinth_height", 0.75)) if style.get("plinth", True) else 0.0
    if ph:
        p = MB()
        p.box(-0.4, py - 0.4, 0, 0.4, py + 0.4, ph, "plinth")
        p.build("IA Blocking plinth", coll, {"plinth": mats.get("walls")}, surface=True)
        out["placeholders"] += 1
    pieces = kits["props"] + kits["furniture"] + kits["buildings"] + kits["trees"]
    if pieces:
        info = pieces[0]
        L = max(info["w"], info["d"], info["h"])
        s = float(style.get("product_size", 0)) / L if style.get("product_size") else (1.0 if 0.05 <= L <= 1.5 else 0.35 / L)
        _place(info, (0, py, ph), 0.0, s, coll, "IA Env product")
        out["instances"] += 1
        out["unused"] = [i["name"] for i in pieces[1:]]
    else:
        p = MB()
        p.box(-0.09, py - 0.09, ph, 0.09, py + 0.09, ph + 0.3, "blocking")
        p.build("IA Blocking product", coll, {})
        out["placeholders"] += 1
        out["needs"].append("the product model (ia.model3d), or pass it in kit.props")
    a = out["anchors"]
    a["product_spot"] = (0.0, py, ph)
    a["camera_spot"] = {"at": (0.0, py - 3.6, ph + 0.55), "look_at": (0.0, py, ph + 0.15)}
    a["key_light"] = (-2.6, py - 1.8, ph + 2.4)
    a["rim_light"] = (2.4, py + 2.2, ph + 2.0)
    a["backdrop_centre"] = (0.0, D / 2, H / 2)
    return out


# ---------------- commands ----------------
def env_build(args):
    """args: {kind: city|street|interior|landscape|studio, size?: metres or [w, d], seed?, density?: 0.3-2 (1),
    kit?: {buildings?, props?, trees?, furniture?: [object names already in the scene: generated models or cutout
    cards]}, style?: per kind (city: block [x, y], street_width, avenue_width, pavement, heights [min, max],
    height_profile tall_centre|even|random, avenue_axis x|y, lot_max; street: street_width, lot_depth, heights;
    interior: w, d, h, windows, window_size [w, h], sill, door, ceiling; landscape: relief, path_width, resolution;
    studio: w, d, h, radius, plinth, plinth_height, product_size; city/street also buildings auto|kit|blocks,
    hero_lots (2)), materials?: {ground?, road?, pavement?, plaza?, roof?, walls?, floor?, ceiling?, furniture?:
    material names}, textures?: {road?, ground?, pavement?, plaza?, roof?, facade?, walls?, floor?, ceiling?,
    terrain?, path?: generated ImagineArt image path(s), material name(s) or {path, tile?} ({path, storeys?, bays?,
    tile?} for a facade; list facades low-rise first)}, weathering?: true (default, subtle, city/street) | false |
    {dirt?, edges?, wet?, streaks?, kerb?, strength?}, origin?: [x, y, z], yaw?: degrees}.
    Lays out the kind, instances the kit, leaves "IA Blocking ..." boxes where no kit piece fits and lists them in
    `needs`. Texture images become seamless materials at real tile sizes (asphalt 4 m, paving 2 m, facades sized
    from their own storeys and bays); every surface left without one is `textured: false` with the generation to
    make in `needs`. Kit buildings blown up past KIT_SCALE_MAX become facade blocks when facades are given (the kit
    keeps the hero lots and the landmark); `texel_density` reports px per metre per building group and surface.
    Returns anchors (also "IA Anchor <name>" empties). A re-run of the same kind replaces it."""
    kind = (args.get("kind") or "").lower()
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {list(KINDS)}" + _near(kind, list(KINDS)))
    seed = int(args.get("seed", 7))
    rng = random.Random(seed)
    density = max(0.2, min(3.0, float(args.get("density", 1.0))))
    style = dict(args.get("style") or {})
    mats = dict(args.get("materials") or {})
    for k, v in mats.items():
        if v:
            _material(k if k in MATS else "blocking", v)  # validates the name early
    sz = args.get("size")
    size = None
    if sz is not None:
        size = (float(sz), float(sz)) if isinstance(sz, (int, float)) else (float(sz[0]), float(sz[1] if len(sz) > 1 else sz[0]))
    kits = _kits(args.get("kit"))
    tmats, facades, trep = _textures(kind, args.get("textures"))
    for k, v in tmats.items():
        mats.setdefault(k, v)
    if kind in ("city", "street") and not mats.get("roof") and (mats.get("road") or mats.get("ground")):
        mats["roof"] = mats.get("road") or mats.get("ground")  # tar-and-gravel roofs read like the road surface
        trep["roof"] = {"material": mats["roof"], "source": "the road texture (tar roof)"}
    coll = _collection(f"IA Env {kind}")
    _clear(coll)
    for o in [o for o in bpy.data.objects if o.get("ia_env") == kind and o.get("ia_anchor")]:
        bpy.data.objects.remove(o, do_unlink=True)
    if kind in ("city", "street"):
        out = _urban(kind, coll, size or ((320.0, 320.0) if kind == "city" else (170.0, 170.0)), rng, style, kits, mats,
                     density, facades)
        unused = kits["furniture"]
        out["unused"] = [i["name"] for i in unused]
    elif kind == "interior":
        out = _interior(coll, style, kits, mats, rng, size)
    elif kind == "landscape":
        out = _landscape(coll, style, kits, mats, rng, size or (400.0, 400.0), density, seed)
        out["unused"] = [i["name"] for i in kits["buildings"][1:] + kits["furniture"]]
    else:
        out = _studio(coll, style, kits, mats, size)
    for name, v in out["anchors"].items():
        if isinstance(v, dict) and "points" in v:
            _anchor(coll, kind, name, v["points"][0], points=v["points"])
        elif isinstance(v, dict):
            _anchor(coll, kind, name, v["at"], look_at=v["look_at"])
        else:
            _anchor(coll, kind, name, v)
    yaw = math.radians(float(args.get("yaw", 0.0)))
    if kind == "city" and str(style.get("avenue_axis", "y")).lower() == "x":
        yaw += math.pi / 2
    M = Matrix.Translation(Vector(args.get("origin") or (0, 0, 0))) @ Matrix.Rotation(yaw, 4, 'Z')
    if M != Matrix.Identity(4):
        bpy.context.view_layer.update()  # new objects' matrix_world is stale until an update
        _transform_all(coll, M)
    bpy.context.view_layer.update()
    anchors = {o["ia_anchor"]: _anchor_info(o) for o in coll.objects if o.get("ia_anchor")}
    res = {"kind": kind, "collection": coll.name, "objects": len(coll.all_objects),
           "instances": out["instances"], "placeholders": out["placeholders"], "anchors": anchors,
           "needs": out["needs"], "seed": seed}
    for k in ("lots", "room", "ground", "building_mode", "facade_blocks", "kit_scale_x"):
        if out.get(k) is not None:
            res[k] = out[k]
    # ---- what is textured by a generated image, and what still needs one ----
    want = {"city": ("road", "pavement", "plaza", "facade", "roof"), "street": ("road", "pavement", "facade", "roof"),
            "interior": ("walls", "floor"), "landscape": ("terrain", "path"), "studio": ()}[kind]
    have = {"road": bool(mats.get("road") or mats.get("ground")), "pavement": bool(mats.get("pavement") or mats.get("floor")),
            "plaza": bool(mats.get("plaza") or mats.get("pavement") or mats.get("floor")), "roof": bool(mats.get("roof")),
            "facade": out.get("building_mode", "").startswith(("facade", "kit")), "walls": bool(mats.get("walls")),
            "floor": bool(mats.get("floor")), "terrain": bool(mats.get("ground")), "path": bool(mats.get("road"))}
    if kind in ("city", "street") and not out.get("facade_blocks"):
        want = tuple(w for w in want if w != "roof")  # no facade blocks: no flat roofs of ours in view
    res["textured"] = {w: have[w] for w in want}
    for w in want:
        if not have[w] and w != "facade":  # the facade line comes from the building pass, with its reason
            res["needs"].append(NEED[w])
    if trep:
        res["textures"] = trep
    td = dict(out.get("texel_density") or {})
    for k, v in trep.items():
        if isinstance(v, dict) and v.get("px_per_m"):
            td[f"surface {k}"] = {"px_per_m": v["px_per_m"], "tile_m": v.get("tile_m")}
    if td:
        res["texel_density"] = td
    # ---- weathering: a subtle default on cities and streets ----
    wa = args.get("weathering", kind in ("city", "street"))
    if wa:
        from . import scene_kit
        wargs = dict(CITY_WEATHER) if wa is True else dict(wa)
        wargs.setdefault("ground", float((args.get("origin") or (0, 0, 0))[2]) if len(args.get("origin") or ()) > 2 else 0.0)
        objs = [o for o in coll.all_objects if o.type == 'MESH' and not o.get("ia_instance_of")]
        if objs:
            w = scene_kit.weathering(objs, wargs)
            res["weathering"] = {"materials": len(w.get("weathered", [])), "effects": w.get("effects")}
    if out.get("unused"):
        res["unused_kit"] = out["unused"]
    if any(kits.values()):
        res["kit_note"] = f"kit sources moved into the hidden '{KIT_ROOT}' collection; copies are instances"
    return res


CITY_WEATHER = {"dirt": 0.55, "edges": 0.4, "wet": 0.3, "streaks": 0.5, "kerb": 0.6, "strength": 0.6}


def weathering(args):
    """args: {objects? | materials?: names (default: every "IA Env ..." collection's meshes), dirt?, edges?, wet?,
    streaks?, kerb?: 0..1, strength?: 0..1, ground?: world z of the street (0), remove?: true}. A reversible layer on generated-texture materials (see
    scene_kit.weathering); nodes "IA Weather ..."; re-running replaces it, remove restores the material."""
    from . import scene_kit
    tgt = []
    for k in ("objects", "materials"):
        v = args.get(k)
        if v:
            tgt += [v] if isinstance(v, str) else list(v)
    if not tgt:
        tgt = [o for c in bpy.data.collections if c.name.startswith("IA Env ") for o in c.all_objects
               if o.type == 'MESH' and not o.get("ia_instance_of")]
        if not tgt:
            raise ValueError("weathering: give objects or materials (no IA Env collection to default to)")
    opts = {k: args[k] for k in ("dirt", "edges", "wet", "streaks", "kerb", "strength", "ground", "remove") if k in args}
    return scene_kit.weathering(tgt, opts)


def _surfaces(arg):
    sc = bpy.context.scene
    if arg in (None, "", "ground"):
        s = [o for o in sc.objects if o.get("ia_surface") and o.type == 'MESH' and o.visible_get()]
        if not s:
            s = [o for o in sc.objects if o.type == 'MESH' and o.name.lower().startswith(("ground", "plane", "floor", "terrain"))]
        return s
    names = [arg] if isinstance(arg, str) else list(arg)
    out = []
    for n in names:
        o = _object(n)
        if o.type != 'MESH':
            raise ValueError(f"{o.name} is a {o.type.lower()}, not a surface mesh")
        out.append(o)
    return out


def _caster(surfs):
    dg = bpy.context.evaluated_depsgraph_get()
    data = []
    for s in surfs:
        mw = s.matrix_world
        bb = [mw @ Vector(c) for c in s.bound_box]
        data.append((s, mw, mw.inverted(), min(p.x for p in bb), max(p.x for p in bb), min(p.y for p in bb),
                     max(p.y for p in bb), max(p.z for p in bb)))

    def hit(x, y):
        best = None
        for s, mw, inv, x0, x1, y0, y1, zt in data:
            if not (x0 - 1e-3 <= x <= x1 + 1e-3 and y0 - 1e-3 <= y <= y1 + 1e-3):
                continue
            o = inv @ Vector((x, y, zt + 10.0))
            d = (inv.to_3x3() @ Vector((0, 0, -1))).normalized()
            ok, loc, nor, _ = s.ray_cast(o, d, depsgraph=dg)
            if ok:
                w = mw @ loc
                if best is None or w.z > best[0].z:
                    best = (w, (inv.transposed().to_3x3() @ nor).normalized())
        return best
    return hit


def _avoiders(names, pad):
    """Each avoid entry -> a test f(x, y, r) True when a piece of radius r there would hit it."""
    tests = []
    for n in names or []:
        an = bpy.data.objects.get(f"IA Anchor {n}") or (bpy.data.objects.get(n) if n.startswith("IA Anchor") else None)
        if an is not None and an.get("ia_anchor"):
            if an.get("ia_points"):
                P = [Vector(p) for p in json.loads(an["ia_points"])]
                tests.append(lambda x, y, r, P=P: _dist_poly(x, y, P) < r + pad + 1.5)
            else:
                c = an.matrix_world.translation.copy()
                tests.append(lambda x, y, r, c=c: math.hypot(x - c.x, y - c.y) < r + pad + 2.0)
            continue
        col = bpy.data.collections.get(n)
        objs = list(col.all_objects) if col is not None and bpy.data.objects.get(n) is None else [_object(n)]
        for o in objs:
            if o.parent is not None and o.parent in objs:
                continue
            bb = _bbox(o)
            if bb is None:
                continue
            lo, hi = bb
            tests.append(lambda x, y, r, lo=lo, hi=hi: lo.x - r - pad < x < hi.x + r + pad and lo.y - r - pad < y < hi.y + r + pad)
    return tests


def _dist_poly(x, y, P):
    best = 1e18
    p = Vector((x, y))
    for a, b in zip(P, P[1:]):
        a2, b2 = a.to_2d(), b.to_2d()
        ab = b2 - a2
        t = 0.0 if ab.length_squared < 1e-9 else max(0.0, min(1.0, (p - a2).dot(ab) / ab.length_squared))
        best = min(best, (p - (a2 + ab * t)).length)
    return best


def scatter(args):
    """args: {sources: [object names], surface?: object name(s) or "ground" (default: the env's surfaces),
    area?: {center: [x, y], size: m or [w, d]} | along?: [[x, y, z], ...] with width? (m, default 4), count (50),
    seed?, scale?: [min, max] (1, 1), yaw?: true, min_spacing?: m, avoid?: [object, collection or anchor names],
    camera?: name, frustum?: true when a camera is given (only where it sees over the shot's frames), frames?:
    [start, end], margin?: 0.15 (frame fraction), align_normal?: false, max_slope?: degrees, name?}.
    Instances (collection instances; cards as linked duplicates facing the camera), grounded by ray-cast, no
    overlaps. Collection "IA Scatter <name>"; a re-run with the same name replaces it."""
    srcs = args.get("sources") or []
    if isinstance(srcs, str):
        srcs = [srcs]
    if not srcs:
        raise ValueError("sources: give one or more object names to scatter (generated models or cutout cards)")
    infos = [_kit(n) for n in srcs]
    sc = bpy.context.scene
    rng = random.Random(int(args.get("seed", 1)))
    count = max(1, min(5000, int(args.get("count", 50))))
    smin, smax = (args.get("scale") or [1.0, 1.0]) if not isinstance(args.get("scale"), (int, float)) \
        else (float(args["scale"]), float(args["scale"]))
    spacing = float(args.get("min_spacing", 0.0))
    surfs = _surfaces(args.get("surface"))
    if not surfs:
        raise ValueError("no surface to scatter on: pass surface (an object name), or build an env first")
    hit = _caster(surfs)
    cam = None
    if args.get("camera"):
        cam = _object(args["camera"]) if bpy.data.objects.get(args["camera"]) else None
        if cam is None or cam.type != 'CAMERA':
            raise ValueError(f"no camera named {args['camera']!r}" + _near(args["camera"], [o.name for o in bpy.data.objects if o.type == 'CAMERA']))
    use_frustum = bool(args.get("frustum", cam is not None))
    if use_frustum and cam is None:
        cam = sc.camera
        if cam is None:
            raise ValueError("frustum needs a camera: pass camera, or set the scene camera")
    max_slope = args.get("max_slope")
    # candidate sampler
    along = args.get("along")
    if along:
        P = [Vector(p if len(p) == 3 else (p[0], p[1], 0)) for p in along]
        if len(P) < 2:
            raise ValueError("along needs at least 2 points")
        width = float(args.get("width", 4.0))
        segs = [(a, b, (b - a).to_2d().length) for a, b in zip(P, P[1:])]
        total = sum(s[2] for s in segs) or 1.0

        def sample():
            t = rng.uniform(0, total)
            for a, b, L in segs:
                if t <= L or (a, b, L) == segs[-1]:
                    f = min(1.0, t / max(L, 1e-6))
                    p = a.to_2d().lerp(b.to_2d(), f)
                    d = (b - a).to_2d().normalized()
                    n = Vector((-d.y, d.x))
                    return p + n * rng.uniform(-width / 2, width / 2)
                t -= L
    else:
        area = args.get("area")
        if area:
            c = area.get("center", [0, 0])
            s = area.get("size", 20)
            w, d = (s, s) if isinstance(s, (int, float)) else (s[0], s[1] if len(s) > 1 else s[0])
            box = (c[0] - w / 2, c[1] - d / 2, c[0] + w / 2, c[1] + d / 2)
        else:
            pts = [Vector(p) for o in surfs for p in [o.matrix_world @ Vector(b) for b in o.bound_box]]
            box = (min(p.x for p in pts), min(p.y for p in pts), max(p.x for p in pts), max(p.y for p in pts))

        def sample():
            return Vector((rng.uniform(box[0], box[2]), rng.uniform(box[1], box[3])))
    avoid = _avoiders(args.get("avoid"), spacing / 2)
    pool = max(200, min(40000, count * 25))
    cands = []
    for _ in range(pool):
        p = sample()
        info = infos[rng.randrange(len(infos))]
        s = rng.uniform(float(smin), float(smax))
        yaw = rng.uniform(-math.pi, math.pi) if args.get("yaw", True) else 0.0
        r = 0.5 * math.hypot(info["w"], info["d"]) * s if not info["card"] else 0.5 * info["w"] * s
        cands.append({"p": p, "info": info, "s": s, "yaw": yaw, "r": r, "why": None})
    bpy.context.view_layer.update()
    for c in cands:
        if any(t(c["p"].x, c["p"].y, c["r"]) for t in avoid):
            c["why"] = "avoid"
            continue
        h = hit(c["p"].x, c["p"].y)
        if h is None:
            c["why"] = "off_surface"
            continue
        c["loc"], c["n"] = h
        if max_slope is not None and math.degrees(math.acos(max(-1.0, min(1.0, h[1].z)))) > float(max_slope):
            c["why"] = "too_steep"
    if use_frustum:
        from bpy_extras.object_utils import world_to_camera_view
        fr = args.get("frames") or [sc.frame_start, sc.frame_end]
        f0, f1 = int(fr[0]), int(fr[-1])
        n = min(9, f1 - f0 + 1)
        frames = sorted({int(round(f0 + (f1 - f0) * k / max(1, n - 1))) for k in range(n)})
        m = float(args.get("margin", 0.15))
        cur = sc.frame_current
        live = [c for c in cands if c["why"] is None]
        for c in live:
            c["seen"] = False
        cd = cam.data
        for f in frames:
            sc.frame_set(f)
            for c in live:
                if c["seen"]:
                    continue
                L = c["loc"]
                hh = c["info"]["h"] * c["s"]
                for z in (0.0, 0.5 * hh, hh):
                    v = world_to_camera_view(sc, cam, L + Vector((0, 0, z)))
                    if -m <= v.x <= 1 + m and -m <= v.y <= 1 + m and cd.clip_start < v.z < cd.clip_end:
                        c["seen"] = True
                        break
        sc.frame_set(cur)
        for c in live:
            if not c["seen"]:
                c["why"] = "outside_view"
    name = str(args.get("name") or infos[0]["name"])
    coll = _collection(f"IA Scatter {name}"[:63])
    _clear(coll)
    cell = max(1.0, 2 * max(c["r"] for c in cands) + spacing)
    grid = {}
    rejected = {}
    placed = []
    for c in cands:
        if len(placed) >= count:
            break
        if c["why"] is None:
            x, y = c["loc"].x, c["loc"].y
            gx, gy = int(math.floor(x / cell)), int(math.floor(y / cell))
            clash = False
            for i in (gx - 1, gx, gx + 1):
                for j in (gy - 1, gy, gy + 1):
                    for (a, b, r) in grid.get((i, j), ()):
                        if math.hypot(x - a, y - b) < max(r + c["r"], spacing):
                            clash = True
                            break
            if clash:
                c["why"] = "too_close"
            else:
                grid.setdefault((gx, gy), []).append((x, y, c["r"]))
                placed.append(c)
                continue
        rejected[c["why"]] = rejected.get(c["why"], 0) + 1
    align = bool(args.get("align_normal", False))
    for k, c in enumerate(placed):
        _place(c["info"], c["loc"], c["yaw"], c["s"], coll, f"IA Scatter {name} {k + 1:04d}"[:63], cam=cam,
               normal=c["n"] if align else None)
    res = {"collection": coll.name, "placed": len(placed), "asked": count, "rejected": rejected,
           "tried": len(placed) + sum(rejected.values()), "surfaces": [s.name for s in surfs],
           "sources": [i["name"] for i in infos]}
    if len(placed) < count:
        res["note"] = (f"only {len(placed)} of {count} fit: loosen min_spacing / avoid, widen the area, or lower count"
                       + (" (many were outside the camera's view)" if rejected.get("outside_view") else ""))
    if use_frustum:
        res["camera"] = cam.name
    return res


def env_anchors(args):
    """args: {kind?}. Every "IA Anchor <name>" in the scene: kind, location, points (lines), look_at (camera spots)."""
    kind = args.get("kind")
    out = {}
    for o in bpy.data.objects:
        if o.get("ia_anchor") and (not kind or o.get("ia_env") == kind):
            out[o["ia_anchor"]] = _anchor_info(o)
    return {"anchors": out, "count": len(out)}


COMMANDS = {"env_build": (env_build, "edit"), "scatter": (scatter, "edit"), "env_anchors": (env_anchors, "read"),
            "weathering": (weathering, "edit")}
