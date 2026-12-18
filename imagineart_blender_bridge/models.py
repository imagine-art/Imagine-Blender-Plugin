# SPDX-License-Identifier: GPL-3.0-or-later
"""Working with generated 3D models (ImagineArt generate_3d: Meshy / Hi3D GLBs).

A generated model arrives as one textured mesh of unknown size, unknown facing and unknown kind. Users never know
which local axis is a car's front, so the agent must not either: every model goes through the same routine.

    model_inspect  -> what it is: size, up axis, long axis, tris, ground contact, kind guess, front guess (+ confidence)
    model_prep     -> make it usable: real-world size for its kind, standing on the ground, front facing a direction
                      (or the camera), named, smooth-shaded; vehicles also get rigged (motion.vehicle_rig)

Front detection, vehicles: tail lights are red and head lights are white/yellow in the texture, so the end of the car
with more saturated red at lamp height is the back. Fallback: the end with the longer bonnet overhang (front wheels sit
nearer the front bumper on most cars is not reliable), so low confidence is reported and the agent checks a render.
Other kinds: models generated from a picture face the picture's camera, which after glTF import is local -Y.
"""
import math

import bpy
from mathutils import Matrix, Vector

# Real-world sizes (metres along the longest side) by kind, for when the user gave none.
SIZES = {"car": 4.6, "suv": 4.9, "truck": 7.5, "bus": 12.0, "van": 5.2, "motorbike": 2.1, "bicycle": 1.8,
         "person": 1.75, "animal": 1.2, "tree": 8.0, "plant": 0.8, "lamp_post": 6.0, "bench": 1.8, "chair": 0.9,
         "table": 1.6, "sofa": 2.2, "building": 30.0, "house": 12.0, "tower": 120.0, "rock": 2.0, "product": 0.25,
         "furniture": 1.5, "prop": 1.0}
VEHICLES = {"car", "suv", "truck", "bus", "van"}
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
    t = f" {(text or '').lower()} "
    for k, words in WORDS.items():
        if any(f" {w} " in t or f" {w}s " in t or f" {w}," in t for w in words):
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
    dims = whi - wlo
    tris = sum(len(p.vertices) - 2 for p in o.data.polygons)
    prompt = args.get("kind") or _prompt_of(o)
    kind = kind_from_text(prompt) if prompt else None
    kind_src = "prompt" if kind else None
    tyres = None
    if kind in VEHICLES or kind is None:
        try:
            from .motion import _wheel_clusters
        except ImportError:
            _wheel_clusters = None
        if _wheel_clusters:
            hs = [c[up] * up_s for c in co]
            try:
                g = _wheel_clusters(co, up, up_s, long_, lat, min(hs), max(hs) - min(hs))
                tyres = len(g)
            except ValueError:
                tyres = 0
        h_, l_, w_ = dims.z, max(dims.x, dims.y), min(dims.x, dims.y)
        car_like = l_ > 1.6 * h_ and l_ > 1.5 * w_  # longer than tall and wide: four feet alone is not a car
        if kind is None and tyres == 4 and car_like:
            kind, kind_src = "car", "shape (4 tyre patches, car proportions)"
    if kind is None:
        h, l = dims.z, max(dims.x, dims.y)
        kind, kind_src = ("tower" if h > 3 * l and h > 1 else "person" if h > 2.2 * l else "prop"), "shape (guess)"
    # front
    front, conf, why = None, "low", ""
    if kind in VEHICLES:
        got = _redness_by_end(o, up, up_s, long_, ext)
        votes = []
        if got:
            (r0, r1), (w0, w1) = got
            if max(w0, w1) > 0.01 and abs(w0 - w1) > 0.4 * max(w0, w1):
                votes.append((-1 if w0 > w1 else 1, f"white head lamps at the {'-' if w0 > w1 else '+'} end"))
            if max(r0, r1) > 0.02 and abs(r0 - r1) > 0.5 * max(r0, r1):
                votes.append((1 if r0 > r1 else -1, f"red tail lamps at the {'-' if r0 > r1 else '+'} end"))
        fronts = {v for v, _ in votes}
        if len(fronts) == 1:
            f = fronts.pop()
            front = AXIS_NAMES.get((long_ if long_ < 2 else 0, f))
            conf, why = ("high" if len(votes) == 2 else "medium"), "; ".join(w for _, w in votes)
        else:
            front = AXIS_NAMES.get((long_ if long_ < 2 else 0, -1))
            why = "no clear tail lights in the texture: check a render and pass forward_axis"
    else:
        front, conf, why = "-Y", "medium", "generated from a picture: faces the picture's camera (local -Y)"
    size = SIZES.get(kind)
    out = {"object": o.name, "kind": kind, "kind_from": kind_src, "prompt": (prompt or "")[:120],
           "size_m": [round(x, 3) for x in dims], "longest_m": round(max(dims), 3), "tris": tris,
           "up_axis": "XYZ"[up], "long_axis": "XYZ"[long_], "front": front, "front_confidence": conf, "front_why": why,
           "ground_gap_m": round(wlo.z, 3)}
    if tyres is not None:
        out["tyre_patches"] = tyres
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
    elif kind in VEHICLES:
        plan.append("vehicle_rig: split the wheels, add head and tail lights")
    out["prep_would"] = plan or ["nothing: it is ready"]
    return out


def model_prep(args):
    """args: {object, kind?, size?: metres along the longest side (default: typical for its kind), name?,
    face?: [x, y, z] point or "camera" (turn its front toward it), location?: [x, y, z] (default: where it is),
    ground?: true, max_tris?: 300000, rig?: true (vehicles: wheels + lights), forward_axis?: override}. One call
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
            if o.rotation_mode in {'QUATERNION', 'AXIS_ANGLE'}:  # glTF imports use quaternions: Euler edits do nothing
                o.rotation_mode = 'XYZ'
            o.rotation_euler.z += ang
            did.append(f"turned {math.degrees(ang):.0f} deg so its front faces {'the camera' if face == 'camera' else face}")
    # 3. place + ground
    if args.get("location") is not None:
        o.location = Vector(args["location"])
        did.append("moved")
    bpy.context.view_layer.update()
    if args.get("ground", True):
        from .gallery import _ground_point  # the surface under it, ignoring itself
        mw = o.matrix_world
        wv = [mw @ Vector(c) for c in o.bound_box]
        bottom = min(v.z for v in wv)
        p = _ground_point(Vector((o.matrix_world.translation.x, o.matrix_world.translation.y, bottom)), [o.name])
        if abs(p.z - bottom) > 0.005:
            o.location.z += p.z - bottom
            did.append(f"stood on the ground ({p.z - bottom:+.2f} m)")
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
    if args.get("rig", True) and rep["kind"] in VEHICLES and fwd and not rep.get("rigged"):
        from .motion import vehicle_rig
        rig = vehicle_rig({"object": o.name, "forward_axis": fwd})
        did.append(f"vehicle rig: {len(rig['wheels'])} wheels, {len(rig['lights'])} lights")
    out = {"object": o.name, "did": did, "kind": rep["kind"], "front": fwd, "front_confidence": rep["front_confidence"]
           if not args.get("forward_axis") else "given"}
    if rig:
        out["wheels"], out["lights"] = rig["wheels"], rig["lights"]
    if out["front_confidence"] == "low":
        out["check"] = "front is a guess: render a frame (blender_live_review) and pass forward_axis if it drives backwards"
    return out


COMMANDS = {"model_inspect": (model_inspect, "read"), "model_prep": (model_prep, "edit")}
