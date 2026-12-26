# SPDX-License-Identifier: GPL-3.0-or-later
"""Working with generated 3D models (ImagineArt generate_3d: Meshy / Hi3D GLBs).

A generated model arrives as one textured mesh of unknown size, unknown facing and unknown kind. Users never know
which local axis is a car's front, so the agent must not either: every model goes through the same routine.

    model_inspect  -> what it is: size, up axis, long axis, tris, ground contact, kind guess, front guess (+ confidence)
    model_prep     -> make it usable: real-world size for its kind, standing on the ground, front facing a direction
                      (or the camera), named, smooth-shaded; vehicles also get rigged (motion.vehicle_rig)

Front detection, vehicles: three independent votes, combined into a confidence (high when 2+ agree, none against):
  1. white head lamps at lamp height at one end of the texture (via the UVs),
  2. saturated red tail lamps at the other end (a red car hides them: then this vote abstains),
  3. the shape (cars, SUVs, vans): the nose is lower than the tail, the roof's highest part sits behind the middle,
     and (weak) the longer overhang past the axles is at the front. Trucks and buses abstain (cab-over shapes vary).
Other kinds: models generated from a picture face the picture's camera, which after glTF import is local -Y.

Materials (model_prep, by kind): a generated texture is baked and matte. Vehicles get clear-coat paint, glass where the
texture is dark and grey on the upper cabin (a ColorRamp-like mask on the texture's value/saturation times a height
mask from the stored "ia_prep_h" attribute, so split wheels keep their own heights), and rough tyres in the lowest dark
band. Products get a little gloss. People, animals, plants and trees stay matte. Every node is named "IA Prep ..." and
the inputs it replaced are stored on the material, so re-running is idempotent and materials=false restores it.
"""
import json
import math
import re

import bpy
from mathutils import Matrix, Quaternion, Vector

# Real-world sizes (metres along the longest side) by kind, for when the user gave none.
SIZES = {"car": 4.6, "suv": 4.9, "truck": 7.5, "bus": 12.0, "van": 5.2, "motorbike": 2.1, "bicycle": 1.8,
         "person": 1.75, "animal": 1.2, "tree": 8.0, "plant": 0.8, "lamp_post": 6.0, "bench": 1.8, "chair": 0.9,
         "table": 1.6, "sofa": 2.2, "building": 30.0, "house": 12.0, "tower": 120.0, "rock": 2.0, "product": 0.25,
         "furniture": 1.5, "prop": 1.0}
VEHICLES = {"car", "suv", "truck", "bus", "van"}
TWO_WHEELS = {"motorbike", "bicycle"}
RIGGABLE = VEHICLES | TWO_WHEELS
SHAPE_VOTE = {"car", "suv", "van"}     # kinds whose silhouette says where the front is
GLOSSY_PRODUCTS = {"product"}
PREP = "IA Prep"                       # node name prefix for everything model_prep adds to a material
H_ATTR = "ia_prep_h"                   # per-vertex height 0 (ground) .. 1 (roof), in the vehicle body's space
# mask thresholds on the LINEAR texture colour (Map Range from -> to 0..1, clamped); mirrored in _mask_report
GLASS_V, GLASS_S, GLASS_H = (0.10, 0.04), (0.65, 0.40), (0.58, 0.66)
TYRE_V, TYRE_H = (0.07, 0.03), (0.32, 0.24)
PAINT = {"rough": 0.26, "coat": 1.0, "coat_rough": 0.04}
GLASS = {"rough": 0.03, "tint": (0.45, 0.47, 0.5)}
TYRE = {"rough": 0.85}
WORDS = {"car": ("car", "coupe", "sedan", "sports car", "hatchback", "roadster", "taxi", "cab"), "suv": ("suv", "jeep"),
         "truck": ("truck", "lorry", "pickup"), "bus": ("bus",), "van": ("van",), "motorbike": ("motorbike", "motorcycle", "scooter"),
         "bicycle": ("bicycle", "bike"), "person": ("person", "man", "woman", "character", "boy", "girl", "human"),
         "animal": ("dog", "cat", "horse", "animal", "bird"), "tree": ("tree", "palm", "oak", "pine"),
         "plant": ("plant", "flower", "bush", "shrub"), "lamp_post": ("street light", "lamp post", "streetlight"),
         "bench": ("bench",), "chair": ("chair",), "table": ("table", "desk"), "sofa": ("sofa", "couch"),
         "tower": ("skyscraper", "tower", "supertall"), "building": ("building", "apartment", "office block"),
         "house": ("house", "cottage", "cabin"), "rock": ("rock", "boulder", "stone"),
         "product": ("bottle", "perfume", "can", "shoe", "sneaker", "watch", "phone", "headphones", "cosmetic", "jar")}
AXIS_NAMES = {(0, 1): "+X", (0, -1): "-X", (1, 1): "+Y", (1, -1): "-Y"}


def _obj(name):
    o = bpy.data.objects.get(name or "")
    if o is None:
        import difflib
        near = difflib.get_close_matches(name or "", [x.name for x in bpy.data.objects], n=3)
        raise KeyError(f"no object named {name!r}" + (f" (did you mean {near}?)" if near else ""))
    if o.type != 'MESH':
        raise ValueError(f"{o.name} is a {o.type.lower()}, not a mesh")
    return o


def kind_from_text(text):
    words_in = re.findall(r"[\w'-]+", (text or "").lower())  # "a red car." names a car too
    t = f" {' '.join(words_in)} "
    for k, words in WORDS.items():
        if any(f" {w} " in t or f" {w}s " in t for w in words):
            return k
    return None


def _prompt_of(o):
    """The prompt the model was generated from, if the plugin made it (job history via the collection tag)."""
    try:
        from . import jobs
        for c in o.users_collection:
            tag = c.name.rsplit(" ", 1)[-1]
            for j in jobs.jobs.values():
                if j["id"].endswith(tag):
                    return j.get("prompt") or ""
    except Exception:
        pass
    return o.get("ia_prompt", "")


def _axes(o):
    """Local axis indices: up (most aligned with world Z), long (longest horizontal), lat (the other)."""
    R = o.matrix_world.to_3x3().normalized()
    up = max(range(3), key=lambda i: abs(R.col[i].z))
    co = [v.co for v in o.data.vertices]
    ext = [(min(c[i] for c in co), max(c[i] for c in co)) for i in range(3)]
    hor = [i for i in range(3) if i != up]
    long_ = max(hor, key=lambda i: ext[i][1] - ext[i][0])
    lat = hor[0] if hor[1] == long_ else hor[1]
    return up, (1.0 if R.col[up].z >= 0 else -1.0), long_, lat, ext, co


def _image_of(o):
    for m in o.data.materials:
        if m and m.node_tree:
            for n in m.node_tree.nodes:
                if n.type == 'TEX_IMAGE' and n.image and n.image.size[0] > 0:
                    return n.image
    return None


def _redness_by_end(o, up, up_s, long_, ext):
    """Saturated red (tail lights) at lamp height near each end of the long axis, from the texture via the UVs."""
    img = _image_of(o)
    me = o.data
    uv = me.uv_layers.active
    if img is None or uv is None:
        return None
    w, h = img.size
    px = img.pixels[:]  # flat RGBA
    lo, hi = ext[long_]
    L = hi - lo
    hs = [v.co[up] * up_s for v in me.vertices]
    b, H = min(hs), max(hs) - min(hs)
    score = {-1: [0.0, 0, 0.0], 1: [0.0, 0, 0.0]}
    step = max(1, len(me.loops) // 60000)
    for li in range(0, len(me.loops), step):
        v = me.vertices[me.loops[li].vertex_index].co
        z = v[up] * up_s
        if not (b + 0.3 * H <= z <= b + 0.75 * H):
            continue
        f = (v[long_] - lo) / L
        end = -1 if f < 0.1 else (1 if f > 0.9 else 0)
        if not end:
            continue
        u, vv = uv.data[li].uv
        x, y = int((u % 1.0) * (w - 1)), int((vv % 1.0) * (h - 1))
        i = 4 * (y * w + x)
        r, g, bl = px[i], px[i + 1], px[i + 2]
        red = max(0.0, r - max(g, bl)) if r > 0.25 else 0.0
        white = 1.0 if min(r, g, bl) > 0.72 and max(r, g, bl) - min(r, g, bl) < 0.18 else 0.0  # head lamps, chrome
        score[end][0] += red
        score[end][1] += 1
        score[end][2] += white
    n0, n1 = max(1, score[-1][1]), max(1, score[1][1])
    return (score[-1][0] / n0, score[1][0] / n1), (score[-1][2] / n0, score[1][2] / n1)


def _yaw(o, ang):
    """Turn an object about world Z by ang radians in whatever rotation_mode it uses (glTF imports are QUATERNION;
    a plain Euler .z edit would do nothing there, and is not a world yaw for non-XYZ Euler orders)."""
    axis = Vector((0.0, 0.0, 1.0))
    if o.parent is not None:  # rotation is in the parent's space
        axis = (o.parent.matrix_world.to_3x3().inverted_safe() @ axis).normalized()
    q = Quaternion(axis, ang)
    m = o.rotation_mode
    if m == 'QUATERNION':
        o.rotation_quaternion = q @ o.rotation_quaternion
    elif m == 'AXIS_ANGLE':
        a = o.rotation_axis_angle
        cur = Quaternion(Vector((a[1], a[2], a[3])), a[0]) if Vector((a[1], a[2], a[3])).length > 1e-9 else Quaternion()
        ax, an = (q @ cur).to_axis_angle()
        o.rotation_axis_angle = (an, ax.x, ax.y, ax.z)
    else:
        o.rotation_euler = (q.to_matrix() @ o.rotation_euler.to_matrix()).to_euler(m, o.rotation_euler)


def _shape_front(co, up, up_s, long_, ext, groups=None):
    """The geometry vote for a car/SUV/van front: -1 / +1 along the long axis, or None, and why. The nose is lower
    than the tail (bonnet slopes down to the bumper; the boot or tailgate stands taller), the roof's high part sits
    behind the middle (long bonnet, windscreen raked back), and, weakly, the overhang past the axles is longer in front."""
    lo, hi = ext[long_]
    L = hi - lo
    hs = [c[up] * up_s for c in co]
    b = min(hs)
    H = max(hs) - b
    if L <= 1e-9 or H <= 1e-9:
        return None, "no shape", {}
    n = 24
    top = [None] * n
    for c, h in zip(co, hs):
        i = min(n - 1, int((c[long_] - lo) / L * n))
        if top[i] is None or h > top[i]:
            top[i] = h
    top = [((t - b) / H) if t is not None else 0.0 for t in top]
    score, why, d = 0.0, [], {}
    e0, e1 = (top[0] + top[1]) / 2, (top[-1] + top[-2]) / 2
    d["end_heights"] = [round(e0, 2), round(e1, 2)]
    if abs(e1 - e0) > 0.08:
        s = -1 if e0 < e1 else 1
        score += s
        why.append(f"nose lower than tail ({'-' if s < 0 else '+'} end)")
    cab = [i for i, t in enumerate(top) if t >= 0.9]
    if cab:
        off = (sum(cab) / len(cab) + 0.5) / n - 0.5
        d["roof_peak_offset"] = round(off, 3)
        if abs(off) > 0.035:
            s = -1 if off > 0 else 1
            score += s
            why.append(f"roof peak behind the middle ({'-' if s < 0 else '+'} end is the front)")
    if groups:
        axl = {}
        for (a, _), pts in groups.items():
            axl.setdefault(a, []).extend(c[long_] for c in pts)
        if len(axl) >= 2:
            first, last = axl[min(axl)], axl[max(axl)]
            o0, o1 = (sum(first) / len(first) - lo) / L, (hi - sum(last) / len(last)) / L
            d["overhangs"] = [round(o0, 3), round(o1, 3)]
            if abs(o0 - o1) > 0.05:
                s = -1 if o0 > o1 else 1
                score += 0.5 * s
                why.append(f"longer overhang at the {'-' if s < 0 else '+'} end")
    d["score"] = score
    if abs(score) >= 1:
        return (-1 if score < 0 else 1), ", ".join(why), d
    return None, ("shape is ambiguous" + (f" ({', '.join(why)})" if why else "")), d


def _mesh_health(o, img):
    """Texture size, open edges, islands, and warnings a user would want before building a scene on the model."""
    import bmesh
    me = o.data
    if len(me.vertices) > 400000:  # weld + islands would block Blender for many seconds: report the weight instead
        tris = sum(len(p.vertices) - 2 for p in me.polygons)
        warn = [f"{tris} triangles: heavy; prep will add a decimate modifier (mesh checks skipped until it is lighter)"]
        if img is None:
            warn.append("no texture: the model will render flat grey")
        return {"texture_px": list(img.size) if img else None, "non_manifold_edges": None, "watertight": None,
                "islands": None, "warnings": warn}
    bm = bmesh.new()
    bm.from_mesh(me)
    if me.vertices:  # glTF import splits vertices at UV seams: weld a throwaway copy so seams are not 'holes'
        span = max(max(v.co[k] for v in me.vertices) - min(v.co[k] for v in me.vertices) for k in range(3))
        bmesh.ops.remove_doubles(bm, verts=bm.verts, dist=1e-5 * max(span, 1e-6))
    bm.verts.index_update()
    nonman = sum(1 for e in bm.edges if len(e.link_faces) != 2)
    parent = list(range(len(bm.verts)))
    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    for e in bm.edges:
        a, b = find(e.verts[0].index), find(e.verts[1].index)
        if a != b:
            parent[a] = b
    isl = {}
    for v in bm.verts:
        r = find(v.index)
        box = isl.get(r)
        c = v.co
        if box is None:
            isl[r] = [1, list(c), list(c)]
        else:
            box[0] += 1
            for k in range(3):
                box[1][k] = min(box[1][k], c[k])
                box[2][k] = max(box[2][k], c[k])
    n_edges = len(bm.edges)
    bm.free()
    out = {"texture_px": list(img.size) if img else None, "non_manifold_edges": nonman,
           "watertight": nonman == 0, "islands": len(isl)}
    warn = []
    dims = [hi - lo for lo, hi in zip(*([min(v.co[k] for v in me.vertices) for k in range(3)],
                                        [max(v.co[k] for v in me.vertices) for k in range(3)]))] if me.vertices else [0, 0, 0]
    big = max(dims) or 1.0
    if isl:
        boxes = sorted(isl.values(), key=lambda x: -x[0])
        main = boxes[0]
        pad = 0.01 * big
        def touches(bx, m):
            return all(bx[1][k] <= m[2][k] + pad and bx[2][k] >= m[1][k] - pad for k in range(3))
        floating = [bx for bx in boxes[1:] if not touches(bx, main)]
        thin = [bx for bx in boxes if bx[0] >= 30 and min(bx[2][k] - bx[1][k] for k in range(3)) < 0.003 * big]
        out["floating_islands"] = len(floating)
        if floating:
            warn.append(f"{len(floating)} piece(s) float apart from the main body (debris or detached parts)")
        if len(isl) > 50:
            warn.append(f"{len(isl)} disconnected islands: the mesh is a shell of loose parts (decimate/solidify with care)")
        if thin:
            warn.append(f"{len(thin)} paper-thin part(s): may flicker or vanish when decimated")
    if min(dims) < 0.02 * big:
        warn.append("the whole model is nearly flat (a card or relief, not a solid)")
    if n_edges and nonman > 0.01 * n_edges:
        warn.append(f"{nonman} open/non-manifold edges: fine to render, not for booleans, solidify or 3D print")
    tris = sum(len(p.vertices) - 2 for p in me.polygons)
    if tris > 300000:
        warn.append(f"{tris} triangles: heavy; prep will add a decimate modifier")
    if img is None:
        warn.append("no texture: the model will render flat grey")
    elif max(img.size) < 1024:
        warn.append(f"low-res texture ({img.size[0]}x{img.size[1]}): soft in close-ups")
    out["warnings"] = warn
    return out


def _bsdf(mat):
    if not (mat and mat.use_nodes and mat.node_tree):
        return None
    for n in mat.node_tree.nodes:
        if n.type == 'OUTPUT_MATERIAL' and n.inputs[0].is_linked and n.inputs[0].links[0].from_node.type == 'BSDF_PRINCIPLED':
            return n.inputs[0].links[0].from_node
    return next((n for n in mat.node_tree.nodes if n.type == 'BSDF_PRINCIPLED'), None)


TOUCH = ("Base Color", "Roughness", "Metallic", "Coat Weight", "Coat Roughness")


def _mat_restore(mat):
    """Remove every IA Prep node and put back the inputs model_prep replaced. Returns True if it changed anything."""
    nt = mat.node_tree
    prep = [n for n in nt.nodes if n.name.startswith(PREP)]
    orig = mat.get("ia_prep_orig")
    for n in prep:
        nt.nodes.remove(n)
    b = _bsdf(mat)
    if orig and b:
        for k, v in json.loads(orig).items():
            sock = b.inputs.get(k)
            if sock is None:
                continue
            for l in list(sock.links):
                nt.links.remove(l)
            try:
                sock.default_value = v["value"]
            except (TypeError, ValueError):
                pass
            if v.get("link"):
                fn = nt.nodes.get(v["link"][0])
                fs = next((s for s in fn.outputs if s.identifier == v["link"][1]), None) if fn else None
                if fs is not None:
                    nt.links.new(fs, sock)
    if "ia_prep_orig" in mat:
        del mat["ia_prep_orig"]
    return bool(prep or orig)


def _mat_save(mat, b):
    d = {}
    for k in TOUCH:
        sock = b.inputs.get(k)
        if sock is None:
            continue
        val = sock.default_value
        val = list(val) if hasattr(val, "__len__") else float(val)
        lk = [sock.links[0].from_node.name, sock.links[0].from_socket.identifier] if sock.is_linked else None
        d[k] = {"value": val, "link": lk}
    mat["ia_prep_orig"] = json.dumps(d)


def _node(nt, kind, name, loc):
    n = nt.nodes.new(kind)
    n.name = n.label = f"{PREP} {name}"
    n.location = loc
    return n


def _sock(sockets, name, typ):
    return next(s for s in sockets if s.name == name and s.type == typ)


def _map(nt, name, src, frm, loc):
    """Clamped linear ramp: frm[0] -> 0, frm[1] -> 1 (frm[0] > frm[1] makes a falling ramp, like a ColorRamp)."""
    m = _node(nt, "ShaderNodeMapRange", name, loc)
    m.clamp = True
    nt.links.new(src, m.inputs["Value"])
    m.inputs["From Min"].default_value, m.inputs["From Max"].default_value = frm
    m.inputs["To Min"].default_value, m.inputs["To Max"].default_value = 0.0, 1.0
    return m.outputs["Result"]


def _mul(nt, name, a, b, loc):
    m = _node(nt, "ShaderNodeMath", name, loc)
    m.operation = 'MULTIPLY'
    m.use_clamp = True
    nt.links.new(a, m.inputs[0])
    if isinstance(b, float):
        m.inputs[1].default_value = b
    else:
        nt.links.new(b, m.inputs[1])
    return m.outputs[0]


def _mix_f(nt, name, a, b, fac, loc):
    m = _node(nt, "ShaderNodeMix", name, loc)
    m.data_type = 'FLOAT'
    if isinstance(fac, float):
        m.inputs["Factor"].default_value = fac
    else:
        nt.links.new(fac, m.inputs["Factor"])
    for nm, v in (("A", a), ("B", b)):
        s = _sock(m.inputs, nm, 'VALUE')
        if isinstance(v, float):
            s.default_value = v
        else:
            nt.links.new(v, s)
    return _sock(m.outputs, "Result", 'VALUE')


def _mat_apply(mat, style, glass=True):
    """Build the IA Prep nodes for style 'vehicle' or 'product' (after restoring the original). Returns a note."""
    _mat_restore(mat)
    b = _bsdf(mat)
    if b is None:
        return "no Principled BSDF: left as is"
    nt = mat.node_tree
    _mat_save(mat, b)
    x, y = b.location.x - 900, b.location.y
    if style == "product":
        r = b.inputs["Roughness"]
        if r.is_linked:
            _ = _mul(nt, "Rough Scale", r.links[0].from_socket, 0.6, (x + 600, y - 200))
            nt.links.new(_, r)
        else:
            r.default_value = min(r.default_value, 0.35)
        b.inputs["Coat Weight"].default_value = 0.25
        b.inputs["Coat Roughness"].default_value = 0.12
        return "product: roughness <= 0.35, thin clear coat"
    # vehicle
    base = b.inputs["Base Color"]
    src = base.links[0].from_socket if base.is_linked else None
    b.inputs["Metallic"].default_value = 0.0
    b.inputs["Coat Roughness"].default_value = PAINT["coat_rough"]
    if src is None:  # no texture: plain clear-coat paint
        b.inputs["Roughness"].default_value = PAINT["rough"]
        b.inputs["Coat Weight"].default_value = PAINT["coat"]
        return "vehicle: clear-coat paint (no texture, so no glass or tyre masks)"
    hsv = _node(nt, "ShaderNodeSeparateColor", "HSV", (x, y))
    hsv.mode = 'HSV'
    nt.links.new(src, hsv.inputs[0])
    hat = _node(nt, "ShaderNodeAttribute", "Height", (x, y - 300))
    hat.attribute_type, hat.attribute_name = 'GEOMETRY', H_ATTR
    V, S, Hh = hsv.outputs[2], hsv.outputs[1], hat.outputs["Fac"]
    tyre = _mul(nt, "Tyre Mask", _map(nt, "Tyre Dark", V, TYRE_V, (x + 200, y - 450)),
                _map(nt, "Tyre Low", Hh, TYRE_H, (x + 200, y - 600)), (x + 400, y - 500))
    tyre = _mul(nt, "Tyre Grey", tyre, _map(nt, "Tyre Unsat", S, GLASS_S, (x + 200, y - 750)), (x + 550, y - 550))
    rough = PAINT["rough"]
    if glass:
        g = _mul(nt, "Glass DarkGrey", _map(nt, "Glass Dark", V, GLASS_V, (x + 200, y + 300)),
                 _map(nt, "Glass Grey", S, GLASS_S, (x + 200, y + 150)), (x + 400, y + 250))
        g = _mul(nt, "Glass Mask", g, _map(nt, "Glass Upper", Hh, GLASS_H, (x + 200, y)), (x + 550, y + 200))
        rough = _mix_f(nt, "Rough Glass", PAINT["rough"], GLASS["rough"], g, (x + 700, y))
        tint = _node(nt, "ShaderNodeMix", "Glass Tint", (x + 700, y + 300))
        tint.data_type, tint.blend_type = 'RGBA', 'MULTIPLY'
        nt.links.new(g, tint.inputs["Factor"])
        nt.links.new(src, _sock(tint.inputs, "A", 'RGBA'))
        _sock(tint.inputs, "B", 'RGBA').default_value = (*GLASS["tint"], 1.0)
        nt.links.new(_sock(tint.outputs, "Result", 'RGBA'), base)
    rough = _mix_f(nt, "Rough Tyre", rough, TYRE["rough"], tyre, (x + 850, y - 200))
    nt.links.new(rough, b.inputs["Roughness"])
    coat = _mix_f(nt, "Coat", PAINT["coat"], 0.0, tyre, (x + 850, y - 400))
    nt.links.new(coat, b.inputs["Coat Weight"])
    return "vehicle: clear-coat paint" + (", dark glass on the upper cabin" if glass else "") + ", rough tyres"


def _write_height(o, up, up_s):
    """Store each vertex's height (0 ground .. 1 roof) in the body's space on the body and its split wheels."""
    parts = [o] + [c for c in o.children if c.type == 'MESH' and c.name.startswith(f"IA Wheel {o.name} ")]
    pts = []
    for p in parts:
        m = Matrix.Identity(4) if p is o else p.matrix_local
        pts.append([(m @ v.co)[up] * up_s for v in p.data.vertices])
    allh = [h for hs in pts for h in hs]
    if not allh:
        return
    b, H = min(allh), (max(allh) - min(allh)) or 1.0
    for p, hs in zip(parts, pts):
        a = p.data.attributes.get(H_ATTR) or p.data.attributes.new(H_ATTR, 'FLOAT', 'POINT')
        a.data.foreach_set("value", [(h - b) / H for h in hs])


def _lin(c):
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def _ramp(v, frm):
    a, b = frm
    t = (v - a) / (b - a) if b != a else 0.0
    return min(1.0, max(0.0, t))


def _mask_report(o, glass=True):
    """The same masks as the nodes, evaluated per face in Python (texture through the first loop's UV, linearised):
    share of faces read as glass and tyre, and the mean value/roughness of glass vs paint on the upper body."""
    import colorsys
    img = _image_of(o)
    me = o.data
    uv = me.uv_layers.active
    att = me.attributes.get(H_ATTR)
    if img is None or uv is None or att is None:
        return None
    w, h = img.size
    px = img.pixels[:]
    srgb = not img.is_float and img.colorspace_settings.name.lower().startswith("srgb")
    hv = [0.0] * len(me.vertices)
    att.data.foreach_get("value", hv)
    n = ng = nt_ = 0
    gv, pv, gr, pr = [], [], [], []
    for f in me.polygons:
        u, vv = uv.data[f.loop_start].uv
        i = 4 * (int((vv % 1.0) * (h - 1)) * w + int((u % 1.0) * (w - 1)))
        rgb = [px[i], px[i + 1], px[i + 2]]
        if srgb:
            rgb = [_lin(c) for c in rgb]
        _, S, V = colorsys.rgb_to_hsv(*rgb)
        hh = sum(hv[k] for k in f.vertices) / len(f.vertices)
        g = _ramp(V, GLASS_V) * _ramp(S, GLASS_S) * _ramp(hh, GLASS_H) if glass else 0.0
        t = _ramp(V, TYRE_V) * _ramp(hh, TYRE_H) * _ramp(S, GLASS_S)
        rough = PAINT["rough"] + (GLASS["rough"] - PAINT["rough"]) * g
        rough += (TYRE["rough"] - rough) * t
        n += 1
        ng += g > 0.5
        nt_ += t > 0.5
        if hh > GLASS_H[1]:
            (gv if g > 0.5 else pv).append(V * (1 - g * (1 - GLASS["tint"][0])))
            (gr if g > 0.5 else pr).append(rough)
    avg = lambda a: round(sum(a) / len(a), 4) if a else None
    return {"faces": n, "glass_pct": round(100 * ng / max(1, n), 1), "tyre_pct": round(100 * nt_ / max(1, n), 1),
            "upper_glass_value": avg(gv), "upper_paint_value": avg(pv),
            "upper_glass_rough": avg(gr), "upper_paint_rough": avg(pr)}


def model_inspect(args):
    """args: {object, kind?: a word (car, person, tree...) or the prompt}. Returns size, axes, tris, ground gap,
    kind (guessed from the prompt the plugin generated it with, else from the shape), the front as a local axis with
    a confidence, tyre patches for vehicles, and what model_prep would do."""
    o = _obj(args["object"])
    up, up_s, long_, lat, ext, co = _axes(o)
    bpy.context.view_layer.update()
    parts = [o] + [c for c in o.children if c.type == 'MESH']  # a rigged car stands on its split-out wheels
    wv = [p.matrix_world @ Vector(c) for p in parts for c in p.bound_box]
    wlo = Vector((min(v.x for v in wv), min(v.y for v in wv), min(v.z for v in wv)))
    whi = Vector((max(v.x for v in wv), max(v.y for v in wv), max(v.z for v in wv)))
    # the model's own length/width/height (its local axes in world units): a world box grows when it is turned 45 deg
    inv = o.matrix_world.inverted_safe()
    lv = [inv @ v for v in wv]
    sc = o.matrix_world.to_scale()
    own = [(max(v[i] for v in lv) - min(v[i] for v in lv)) * abs(sc[i]) for i in range(3)]
    dims = Vector((own[long_], own[lat], own[up]))  # length, width, height
    tris = sum(len(p.vertices) - 2 for p in o.data.polygons)
    prompt = args.get("kind") or _prompt_of(o)
    kind = kind_from_text(prompt) if prompt else None
    kind_src = "prompt" if kind else None
    tyres = groups = None
    if kind in RIGGABLE or kind is None:
        try:
            from .motion import _wheel_clusters
        except ImportError:
            _wheel_clusters = None
        if _wheel_clusters:
            hs = [c[up] * up_s for c in co]
            try:
                groups = _wheel_clusters(co, up, up_s, long_, lat, min(hs), max(hs) - min(hs))
                tyres = len(groups)
            except ValueError:
                tyres = 0
        h_, l_, w_ = dims.z, dims.x, dims.y
        car_like = l_ > 1.6 * h_ and l_ > 1.5 * w_  # longer than tall and wide: four feet alone is not a car
        if kind is None and tyres == 4 and car_like:
            kind, kind_src = "car", "shape (4 tyre patches, car proportions)"
    if kind is None:
        h, l = dims.z, dims.x
        kind, kind_src = ("tower" if h > 3 * l and h > 1 else "person" if h > 2.2 * l else "prop"), "shape (guess)"
    # front: independent votes (white head lamps, red tail lamps, the shape), then a confidence
    front, conf, why, votes = None, "low", "", []
    lax = long_ if long_ < 2 else 0
    if kind in RIGGABLE:
        got = _redness_by_end(o, up, up_s, long_, ext)
        if got:
            (r0, r1), (w0, w1) = got
            if max(w0, w1) > 0.01 and abs(w0 - w1) > 0.4 * max(w0, w1):
                votes.append((-1 if w0 > w1 else 1, f"white head lamps at the {'-' if w0 > w1 else '+'} end"))
            if max(r0, r1) > 0.02 and abs(r0 - r1) > 0.5 * max(r0, r1):
                votes.append((1 if r0 > r1 else -1, f"red tail lamps at the {'-' if r0 > r1 else '+'} end"))
        if kind in SHAPE_VOTE:
            sv, swhy, _ = _shape_front(co, up, up_s, long_, ext, groups)
            if sv:
                votes.append((sv, "shape: " + swhy))
        n_m, n_p = sum(1 for v, _ in votes if v < 0), sum(1 for v, _ in votes if v > 0)
        if n_m or n_p:
            f = -1 if n_m > n_p else 1 if n_p > n_m else votes[0][0]  # a tie: lamps first (most reliable)
            agree, against = max(n_m, n_p), min(n_m, n_p)
            conf = "high" if agree >= 2 and not against else "medium" if agree > against else "low"
            front = AXIS_NAMES.get((lax, f))
            why = "; ".join(w for _, w in votes) + (f" ({against} vote(s) against: check a render)" if against else "")
        else:
            front = AXIS_NAMES.get((lax, -1))
            why = "no lamps or shape cue decided it: a guess; check a render and pass forward_axis"
    else:
        front, conf, why = "-Y", "medium", "generated from a picture: faces the picture's camera (local -Y)"
    size = SIZES.get(kind)
    out = {"object": o.name, "kind": kind, "kind_from": kind_src, "prompt": (prompt or "")[:120],
           "size_m": [round(x, 3) for x in whi - wlo], "lwh_m": [round(x, 3) for x in dims],
           "longest_m": round(max(dims), 3), "tris": tris,
           "up_axis": "XYZ"[up], "long_axis": "XYZ"[long_], "front": front, "front_confidence": conf, "front_why": why,
           "ground_gap_m": round(wlo.z, 3)}
    if votes:
        out["front_votes"] = [f"{AXIS_NAMES.get((lax, v))}: {w}" for v, w in votes]
    if tyres is not None:
        out["tyre_patches"] = tyres
    out.update(_mesh_health(o, _image_of(o)))
    plan = []
    if size and abs(max(dims) - size) / size > 0.25:
        plan.append(f"scale to {size} m (typical {kind}) unless the user gave a size")
    if abs(wlo.z) > 0.02:
        plan.append("stand it on the ground")
    if tris > 300000:
        plan.append(f"decimate ({tris} triangles is heavy for a scene)")
    rigged = any(c.name.startswith("IA Wheel ") for c in o.children)
    if rigged:
        out["rigged"] = True
        out["front"], out["front_confidence"], out["front_why"] = o.get("ia_vehicle_forward", front), "given", "set when rigged"
    elif kind in RIGGABLE:
        plan.append("vehicle_rig: split the wheels, add head and tail lights")
    if kind in VEHICLES | TWO_WHEELS:
        plan.append("materials: clear-coat paint, glass, rough tyres")
    elif kind in GLOSSY_PRODUCTS:
        plan.append("materials: a little gloss")
    out["prep_would"] = plan or ["nothing: it is ready"]
    return out


def _surface_under(o, bottom):
    """(z, what) of the surface under the model, ignoring itself, its parts, cards and look helpers; with nothing
    below (an empty scene, a kit laid out off to the side) the world floor z = 0 (2026-12-18: kit pieces kept their
    import height: a bin floated 0.4 m, a lamp sank 1.8 m)."""
    sc = bpy.context.scene
    dg = bpy.context.evaluated_depsgraph_get()
    skip = {o.name} | {c.name for c in o.children_recursive}
    t = o.matrix_world.translation
    origin = Vector((t.x, t.y, max(bottom, t.z) + 50.0))
    for _ in range(12):
        hit, p, _n, _i, ob, _m = sc.ray_cast(dg, origin, Vector((0, 0, -1)), distance=1000.0)
        if not hit:
            break
        if ob.name not in skip and not ob.name.startswith(("ImagineArt cutout", "IA Look", "IA FX", "IA Crowd")) \
                and not ob.hide_render:
            return p.z, f"{ob.name}"
        origin = p + Vector((0, 0, -0.001))
    return 0.0, "the ground (z 0)"


def model_prep(args):
    """args: {object, kind?, size?: metres along the longest side (default: typical for its kind), name?,
    face?: [x, y, z] point or "camera" (turn its front toward it), location?: [x, y, z] (default: where it is),
    ground?: true, max_tris?: 300000, rig?: true (vehicles: wheels + lights), forward_axis?: override,
    materials?: true (by kind: vehicles clear-coat paint + glass + tyres, products a little gloss, the rest left
    matte; false puts the generated material back)}. One call
    from a raw generated model to a scene-ready one. Returns what it did and the inspect report."""
    o = _obj(args["object"])
    rep = model_inspect({"object": o.name, "kind": args.get("kind")})
    did = []
    fwd = args.get("forward_axis") or rep["front"]
    # 1. size
    size = args.get("size") or SIZES.get(rep["kind"])
    if size and rep["longest_m"] > 1e-6 and abs(rep["longest_m"] - float(size)) / float(size) > 0.02:
        k = float(size) / rep["longest_m"]
        o.scale = o.scale * k
        did.append(f"scaled x{k:.3f} to {size} m")
    # 2. facing
    face = args.get("face")
    if face is not None and fwd:
        target = (bpy.context.scene.camera.matrix_world.translation if face == "camera" and bpy.context.scene.camera
                  else Vector(face))
        bpy.context.view_layer.update()
        ax = {"+X": Vector((1, 0, 0)), "-X": Vector((-1, 0, 0)), "+Y": Vector((0, 1, 0)), "-Y": Vector((0, -1, 0))}[fwd]
        cur = (o.matrix_world.to_3x3() @ ax)
        cur.z = 0
        want = target - o.matrix_world.translation
        want.z = 0
        if cur.length > 1e-6 and want.length > 1e-6:
            ang = math.atan2(cur.x * want.y - cur.y * want.x, cur.dot(want))
            _yaw(o, ang)  # in the object's own rotation_mode (glTF imports are QUATERNION)
            did.append(f"turned {math.degrees(ang):.0f} deg so its front faces {'the camera' if face == 'camera' else face}")
    # 3. place + ground
    if args.get("location") is not None:
        o.location = Vector(args["location"])
        did.append("moved")
    bpy.context.view_layer.update()
    if args.get("ground", True):
        mw = o.matrix_world
        vs = o.data.vertices
        step = max(1, len(vs) // 20000)
        bottom = min((mw @ vs[i].co).z for i in range(0, len(vs), step))  # vertices: a turned box overshoots
        gz, on = _surface_under(o, bottom)
        if abs(gz - bottom) > 0.005:
            o.location.z += gz - bottom
            did.append(f"stood on {on} ({gz - bottom:+.2f} m)")
    # 4. weight
    tris = rep["tris"]
    cap = int(args.get("max_tris", 300000))
    if tris > cap:
        m = o.modifiers.new("IA Decimate", 'DECIMATE')
        m.ratio = cap / tris
        did.append(f"decimate modifier to ~{cap} triangles")
    # 5. shading + name
    for p in o.data.polygons:
        p.use_smooth = True
    if args.get("name"):
        o.name = args["name"]
        did.append(f"named {o.name}")
    o["ia_kind"] = rep["kind"]
    if fwd:
        o["ia_front"] = fwd
    # 6. rig by kind
    rig = None
    if args.get("rig", True) and rep["kind"] in RIGGABLE and fwd and not rep.get("rigged"):
        from .motion import vehicle_rig
        rig = vehicle_rig({"object": o.name, "forward_axis": fwd})
        did.append(f"vehicle rig: {len(rig['wheels'])} wheels, {len(rig['lights'])} lights")
    # 7. materials by kind (idempotent: IA Prep nodes are rebuilt from the stored original; materials=false restores)
    mats = [m for m in o.data.materials if m]
    mnote = None
    if args.get("materials", True) is False:
        if any(_mat_restore(m) for m in mats):
            did.append("materials restored to the generated ones")
    elif rep["kind"] in RIGGABLE or rep["kind"] in GLOSSY_PRODUCTS:
        style = "product" if rep["kind"] in GLOSSY_PRODUCTS else "vehicle"
        if style == "vehicle":
            up, up_s = _axes(o)[:2]
            _write_height(o, up, up_s)
        for m in mats:
            mnote = _mat_apply(m, style, glass=rep["kind"] in VEHICLES)
        if mnote:
            did.append("materials: " + mnote)
    out = {"object": o.name, "did": did, "kind": rep["kind"], "front": fwd, "front_confidence": rep["front_confidence"]
           if not args.get("forward_axis") else "given"}
    if rig:
        out["wheels"], out["lights"], out["wheel_count"] = rig["wheels"], rig["lights"], rig.get("wheel_count")
    if rep.get("warnings"):
        out["warnings"] = rep["warnings"]
    if out["front_confidence"] == "low":
        out["check"] = "front is a guess: render a frame (blender_live_review) and pass forward_axis if it drives backwards"
    return out


COMMANDS = {"model_inspect": (model_inspect, "read"), "model_prep": (model_prep, "edit")}
