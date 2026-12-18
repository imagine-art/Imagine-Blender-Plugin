# SPDX-License-Identifier: GPL-3.0-or-later
"""Light and look presets (main thread only). Everything visible comes from ImagineArt generations; this module only
lights it and grades it, and never replaces a generated texture or sky.

look_apply builds, for one preset: sun / key / fill / rim lights (colour temperature, angle), the world (keeps an
ia.sky environment texture and tunes its strength, tint and rotation; else a procedural sky), fog scaled to the
scene's size (a bounded volume box, not a world volume: EEVEE Next treats a world volume as infinite, so it blacks out
the sky and the sun), AgX + a look + exposure, and optionally wet ground, lit windows and a few street practicals.

Idempotent: everything it makes is named "IA Look ...". Lights live in the "IA Look" collection; nodes it splices
into an existing material or world are tagged, and the links they replaced are recorded on the material / world, so
re-applying (or preset "none" parts) removes them and restores the original wiring exactly.
Needs only bpy and mathutils (no package imports), so it can be loaded by file path.
"""
import json
import math

import bpy
from mathutils import Vector

TAG = "IA Look"
COLL = "IA Look"
WORLD_NAME = "IA Look World"

# sun: (elevation deg, azimuth relative to camera deg: 0 = from behind the camera, 180 = facing it / backlight,
#       kelvin or rgb, strength W/m2, angle deg).  fill / rim: (kelvin or rgb, strength) shadowless suns.
# env: (strength multiplier on an ia.sky environment, tint rgb).  sky: procedural fallback.
# fog: (density per metre for a ~1 km scene, rgb, anisotropy); visibility ~ 3 / density.  windows: emission strength of lit windows.
PRESETS = {
    "golden_hour": dict(
        desc="Low warm sun (3300 K) raking from three-quarter back, cool sky fill, warm haze, long shadows.",
        sun=(7, 150, 3300, 4.5, 1.5), fill=(11000, 0.25), rim=None,
        env=(0.9, (1.0, 0.84, 0.66)), sky=dict(kind="sky", elevation=7, strength=0.35),
        fog=(0.0006, (1.0, 0.78, 0.55), 0.6), look="AgX - Medium High Contrast", exposure=0.0,
        windows=0.0, wet=False, god_rays=True),
    "sunny_day": dict(
        desc="Clean high sun (5600 K), crisp shadows, blue-sky fill, faint aerial haze.",
        sun=(55, 40, 5600, 5.0, 0.6), fill=(10000, 0.35), rim=None,
        env=(1.0, (1.0, 1.0, 1.0)), sky=dict(kind="sky", elevation=55, strength=0.3),
        fog=(0.0003, (0.75, 0.85, 1.0), 0.3), look="AgX - Medium High Contrast", exposure=0.0,
        windows=0.0, wet=False, god_rays=False),
    "overcast": dict(
        desc="Soft shadowless daylight (6800 K, 25 deg sun disc), grey even sky, light mist, gentle contrast.",
        sun=(50, 30, 6800, 1.3, 25), fill=(7000, 0.6), rim=None,
        env=(1.0, (0.9, 0.95, 1.0)), sky=dict(kind="gradient", horizon=(0.62, 0.64, 0.67), zenith=(0.42, 0.45, 0.5),
                                              strength=1.0),
        fog=(0.0008, (0.75, 0.78, 0.82), 0.1), look="AgX - Base Contrast", exposure=0.3,
        windows=0.0, wet=False, god_rays=False),
    "blue_hour": dict(
        desc="Just after sunset: deep blue ambient key, faint warm rim, glowing windows, damp ground, blue mist.",
        sun=(14, 200, 11000, 0.35, 4), fill=(14000, 0.12), rim=(3200, 0.25),
        env=(0.25, (0.55, 0.68, 1.0)), sky=dict(kind="gradient", horizon=(0.26, 0.2, 0.32), zenith=(0.02, 0.05, 0.16),
                                                strength=1.0),
        fog=(0.0008, (0.5, 0.6, 0.95), 0.4), look="AgX - Medium High Contrast", exposure=1.0,
        windows=4.0, wet=True, god_rays=False),
    "neon_night": dict(
        desc="Dark city night: dim cold moon key, magenta rim, bright windows, wet reflective streets, violet haze; "
             "add coloured street practicals with practicals: N.",
        sun=(35, 210, 12000, 0.3, 2), fill=None, rim=((0.9, 0.2, 0.85), 0.3),
        env=(0.035, (0.5, 0.45, 1.0)), sky=dict(kind="gradient", horizon=(0.07, 0.025, 0.11),
                                                zenith=(0.004, 0.005, 0.018), strength=1.0),
        fog=(0.0012, (0.45, 0.45, 0.75), 0.15), look="AgX - Punchy", exposure=1.0,
        windows=8.0, wet=True, god_rays=False),
    "noir": dict(
        desc="Black-and-white night: hard low side key, cold rim, inky sky, wet streets, smoky haze (AgX Greyscale).",
        sun=(22, 100, 7000, 1.6, 0.5), fill=None, rim=(6500, 0.6),
        env=(0.1, (0.85, 0.88, 1.0)), sky=dict(kind="gradient", horizon=(0.03, 0.03, 0.035),
                                               zenith=(0.004, 0.004, 0.005), strength=1.0),
        fog=(0.001, (0.8, 0.8, 0.8), 0.7), look="AgX - Greyscale", exposure=0.8,
        windows=5.0, wet=True, god_rays=True),
    "studio": dict(
        desc="Three-point studio light (key, fill, rim area lights) around the subject, neutral grey world, no fog.",
        sun=None, fill=None, rim=None, studio=True,
        env=(0.3, (1.0, 1.0, 1.0)), sky=dict(kind="gradient", horizon=(0.16, 0.16, 0.16), zenith=(0.06, 0.06, 0.06),
                                             strength=1.0),
        fog=(0.0, (1, 1, 1), 0.0), look="AgX - Base Contrast", exposure=0.0,
        windows=0.0, wet=False, god_rays=False),
    "storm": dict(
        desc="Heavy grey storm light: weak diffuse sun, slate sky, dense rain mist, soaked ground, a few lit windows.",
        sun=(25, 60, 7500, 0.7, 15), fill=(8000, 0.4), rim=None,
        env=(0.45, (0.7, 0.78, 0.86)), sky=dict(kind="gradient", horizon=(0.24, 0.26, 0.29),
                                                zenith=(0.07, 0.08, 0.1), strength=1.0),
        fog=(0.0025, (0.6, 0.65, 0.7), 0.2), look="AgX - High Contrast", exposure=0.5,
        windows=1.5, wet=True, god_rays=False),
}


# ---------------- helpers ----------------
def _kelvin_rgb(k):
    """Approximate blackbody colour (linear RGB, max 1) for 1000-40000 K."""
    t = max(1000.0, min(40000.0, float(k))) / 100.0
    r = 255.0 if t <= 66 else 329.698727446 * ((t - 60) ** -0.1332047592)
    g = 99.4708025861 * math.log(t) - 161.1195681661 if t <= 66 else 288.1221695283 * ((t - 60) ** -0.0755148492)
    b = 255.0 if t >= 66 else (0.0 if t <= 19 else 138.5177312231 * math.log(t - 10) - 305.0447927307)
    srgb = [max(0.0, min(255.0, x)) / 255.0 for x in (r, g, b)]
    return tuple(x / 12.92 if x <= 0.04045 else ((x + 0.055) / 1.055) ** 2.4 for x in srgb)


def _set_light_colour(d, c):
    if isinstance(c, (int, float)):
        if hasattr(d, "use_temperature"):  # Blender 5.x lights have a native temperature
            d.use_temperature = True
            d.temperature = float(c)
            d.color = (1, 1, 1)
        else:
            d.color = _kelvin_rgb(c)
    else:
        if hasattr(d, "use_temperature"):
            d.use_temperature = False
        d.color = tuple(float(x) for x in c[:3])


def _dir(az_deg, el_deg):
    a, e = math.radians(az_deg), math.radians(el_deg)
    return Vector((math.cos(e) * math.cos(a), math.cos(e) * math.sin(a), math.sin(e)))


def _aim_from(o, toward_light):
    """Point a light's -Z away from `toward_light` (the direction from the scene to the light)."""
    o.rotation_euler = (-toward_light).to_track_quat('-Z', 'Y').to_euler()


def _is_ours(o):
    return o.name.startswith(TAG)


def _sock(socks, ident):
    for s in socks:
        if s.identifier == ident:
            return s
    for s in socks:
        if s.name == ident and s.enabled:
            return s
    return None


def _collection():
    c = bpy.data.collections.get(COLL)
    if c is None:
        c = bpy.data.collections.new(COLL)
    if c.name not in bpy.context.scene.collection.children:
        bpy.context.scene.collection.children.link(c)
    return c


# ---------------- scene measurement ----------------
def _wbounds(o):
    pts = [o.matrix_world @ Vector(c) for c in o.bound_box]
    return (Vector((min(p.x for p in pts), min(p.y for p in pts), min(p.z for p in pts))),
            Vector((max(p.x for p in pts), max(p.y for p in pts), max(p.z for p in pts))))


def _measure():
    """Meshes in the shot, which of them are ground, and the size of the content."""
    sc = bpy.context.scene
    bpy.context.view_layer.update()  # bound boxes and matrices are stale in a script until this
    cam = sc.camera
    meshes = [o for o in sc.objects if o.type == 'MESH' and not _is_ours(o) and o.visible_get() and not o.hide_render
              and not (cam is not None and o.parent == cam)]  # skip camera-parented backdrop plates
    info = {o: _wbounds(o) for o in meshes}
    if not info:
        return dict(meshes=[], ground=[], facades=[], lo=Vector((-10, -10, 0)), hi=Vector((10, 10, 5)),
                    extent=20.0, ground_z=0.0)
    lo = Vector((min(b[0].x for b in info.values()), min(b[0].y for b in info.values()), min(b[0].z for b in info.values())))
    hi = Vector((max(b[1].x for b in info.values()), max(b[1].y for b in info.values()), max(b[1].z for b in info.values())))
    span_area = max(1e-6, (hi.x - lo.x) * (hi.y - lo.y))
    ground, rest = [], []
    for o, (a, b) in info.items():
        sx, sy, sz = b.x - a.x, b.y - a.y, b.z - a.z
        flat = sz < max(0.3, 0.03 * max(sx, sy))
        big = sx * sy >= max(25.0, 0.2 * span_area)
        low = a.z <= lo.z + 0.5 + 0.05 * (hi.z - lo.z)
        (ground if flat and big and low else rest).append(o)
    content = rest or meshes
    clo = Vector((min(info[o][0].x for o in content), min(info[o][0].y for o in content), min(info[o][0].z for o in content)))
    chi = Vector((max(info[o][1].x for o in content), max(info[o][1].y for o in content), max(info[o][1].z for o in content)))
    extent = max(10.0, chi.x - clo.x, chi.y - clo.y, chi.z - clo.z)
    facades = []
    for o in rest:
        a, b = info[o]
        if _not_facade(o):  # cutout cards, generated models (cars, props), crowd copies never get lit windows
            continue
        if b.z - a.z >= 2.5 or (b.z - a.z) >= 0.6 * max(b.x - a.x, b.y - a.y):
            facades.append(o)
    ground_z = min((info[o][1].z for o in ground), default=lo.z)
    return dict(meshes=meshes, ground=ground, facades=facades, lo=clo, hi=chi, extent=extent, ground_z=ground_z)


def _not_facade(o):
    """Cards (upright image planes that track the camera), generated 3D models and crowd copies are not buildings."""
    if o.name.startswith(("ImagineArt cutout", "IA Crowd", "IA Look")):
        return True
    if any(c.type in ('LOCKED_TRACK', 'TRACK_TO', 'DAMPED_TRACK') for c in o.constraints):
        return True
    if any(c.name.startswith(("ImagineArt scene pieces", "IA Crowd")) for c in o.users_collection):
        return True
    # a generated model is a building (lit windows) only when it is tall; cars and props are not
    return any(c.name.startswith("ImagineArt 3D model") for c in o.users_collection) and o.dimensions.z < 8.0


def _camera_yaw(target):
    cam = bpy.context.scene.camera
    if cam is None:
        return 90.0
    f = cam.matrix_world.to_3x3() @ Vector((0, 0, -1))
    if abs(f.x) + abs(f.y) < 1e-4:
        f = target - cam.matrix_world.translation
    return math.degrees(math.atan2(f.y, f.x))


# ---------------- node splicing (reversible) ----------------
def _key(kind):
    return f"ia_look_{kind}"


def _new(nt, kind, bl_type, loc, label=None):
    n = nt.nodes.new(bl_type)
    n.name = n.label = f"{TAG} {kind} {label or bl_type.replace('ShaderNode', '')}"
    n.location = loc
    return n


def _record(owner, kind, to_node, to_sock):
    """Remember what fed to_sock (once) so _unsplice can restore it."""
    rec = json.loads(owner.get(_key(kind), "[]"))
    src = to_sock.links[0] if to_sock.is_linked else None
    if src is not None and src.from_node.name.startswith(TAG):
        return  # already ours
    entry = [to_node.name, to_sock.identifier,
             src.from_node.name if src else None, src.from_socket.identifier if src else None]
    if not any(e[0] == entry[0] and e[1] == entry[1] for e in rec):
        rec.append(entry)
    owner[_key(kind)] = json.dumps(rec)


def _source(sock):
    return sock.links[0].from_socket if sock.is_linked else None


def _feed(nt, owner, kind, to_node, to_sock, from_sock):
    _record(owner, kind, to_node, to_sock)
    nt.links.new(from_sock, to_sock)


def _unsplice(owner, nt, kind):
    """Remove this kind's nodes and relink the original sources. Returns True if anything was there."""
    had = _key(kind) in owner.keys()
    gone = [n for n in nt.nodes if n.name.startswith(f"{TAG} {kind} ")]
    for n in gone:
        nt.nodes.remove(n)
    for to_n, to_s, fr_n, fr_s in json.loads(owner.get(_key(kind), "[]")):
        tn, fn = nt.nodes.get(to_n), nt.nodes.get(fr_n) if fr_n else None
        if tn is None:
            continue
        ts = _sock(tn.inputs, to_s)
        fs = _sock(fn.outputs, fr_s) if fn is not None else None
        if ts is not None and fs is not None and not ts.is_linked:
            nt.links.new(fs, ts)
    if had:
        del owner[_key(kind)]
    return had or bool(gone)


def _upstream_image(sock, depth=0):
    """The image-texture node feeding a socket (searching back through any nodes)."""
    if sock is None or not sock.is_linked or depth > 12:
        return None
    n = sock.links[0].from_node
    if n.type == 'TEX_IMAGE' and n.image is not None:
        return n
    for s in n.inputs:
        hit = _upstream_image(s, depth + 1)
        if hit is not None:
            return hit
    return None


def _principled(mat):
    if mat is None or mat.node_tree is None:
        return None
    return next((n for n in mat.node_tree.nodes if n.type == 'BSDF_PRINCIPLED'), None)


def _image_tex(mat):
    b = _principled(mat)
    t = _upstream_image(_sock(b.inputs, "Base Color")) if b else None
    if t is None and mat is not None and mat.node_tree is not None:
        t = next((n for n in mat.node_tree.nodes if n.type == 'TEX_IMAGE' and n.image is not None
                  and not n.name.startswith(TAG)), None)
    return t


def _mats_of(objs):
    out = []
    for o in objs:
        for s in o.material_slots:
            if s.material is not None and s.material not in out:
                out.append(s.material)
    return out


def _resolve_objects(val, auto):
    if val is True or val is None:
        return list(auto)
    objs, missing = [], []
    for n in val:
        o = bpy.data.objects.get(n)
        (objs.append(o) if o is not None and o.type == 'MESH' else missing.append(n))
    if missing:
        raise KeyError(f"no mesh named {missing}")
    return objs


# ---------------- wet ground ----------------
def _wet(mat, amount, extent):
    """Puddles (noise in world space), darker albedo, lower roughness and a thin clear coat. Keeps the texture."""
    nt, b = mat.node_tree, _principled(mat)
    if b is None:
        return False
    k = "wet"
    x, y = b.location.x - 700, b.location.y - 500
    geo = _new(nt, k, "ShaderNodeNewGeometry", (x - 600, y))
    noise = _new(nt, k, "ShaderNodeTexNoise", (x - 400, y))
    puddle_m = max(1.5, min(6.0, extent / 25.0))  # puddle scale in metres
    noise.inputs["Scale"].default_value = 1.0 / puddle_m
    noise.inputs["Detail"].default_value = 3.0
    noise.inputs["Roughness"].default_value = 0.55
    nt.links.new(geo.outputs["Position"], noise.inputs["Vector"])
    mask = _new(nt, k, "ShaderNodeMapRange", (x - 200, y), "puddles")
    thr = max(0.38, min(0.62, 0.6 - 0.1 * amount))
    mask.inputs["From Min"].default_value, mask.inputs["From Max"].default_value = thr, thr + 0.05
    nt.links.new(noise.outputs["Fac"], mask.inputs["Value"])
    m = mask.outputs["Result"]
    wetness = min(1.0, 0.55 * amount)

    # roughness: overall damp (x(1 - 0.5 wet)), near mirror in puddles
    rs = _sock(b.inputs, "Roughness")
    rm = _new(nt, k, "ShaderNodeMath", (x, y + 300), "damp")
    rm.operation = 'MULTIPLY'
    src = _source(rs)
    if src is not None:
        nt.links.new(src, rm.inputs[0])
    else:
        rm.inputs[0].default_value = rs.default_value
    rm.inputs[1].default_value = 1.0 - 0.5 * wetness
    rmix = _new(nt, k, "ShaderNodeMix", (x + 200, y + 300), "puddle roughness")
    rmix.data_type = 'FLOAT'
    nt.links.new(m, _sock(rmix.inputs, "Factor_Float"))
    nt.links.new(rm.outputs[0], _sock(rmix.inputs, "A_Float"))
    _sock(rmix.inputs, "B_Float").default_value = 0.04
    _feed(nt, mat, k, b, rs, _sock(rmix.outputs, "Result_Float"))

    # albedo: wet surfaces darken; puddles a bit more
    bc = _sock(b.inputs, "Base Color")
    src = _source(bc)
    d1 = _new(nt, k, "ShaderNodeMix", (x, y + 650), "damp albedo")
    d1.data_type, d1.blend_type = 'RGBA', 'MULTIPLY'
    _sock(d1.inputs, "Factor_Float").default_value = 0.7 * wetness
    if src is not None:
        nt.links.new(src, _sock(d1.inputs, "A_Color"))
    else:
        _sock(d1.inputs, "A_Color").default_value = bc.default_value
    _sock(d1.inputs, "B_Color").default_value = (0.6, 0.6, 0.6, 1)
    d2 = _new(nt, k, "ShaderNodeMix", (x + 200, y + 650), "puddle albedo")
    d2.data_type, d2.blend_type = 'RGBA', 'MULTIPLY'
    nt.links.new(m, _sock(d2.inputs, "Factor_Float"))
    nt.links.new(_sock(d1.outputs, "Result_Color"), _sock(d2.inputs, "A_Color"))
    _sock(d2.inputs, "B_Color").default_value = (0.72, 0.72, 0.75, 1)
    _feed(nt, mat, k, b, bc, _sock(d2.outputs, "Result_Color"))

    # a thin clear coat: a little reflection everywhere, a lot in puddles
    cw = _sock(b.inputs, "Coat Weight")
    if cw is not None and not cw.is_linked:
        c = _new(nt, k, "ShaderNodeMath", (x + 200, y), "coat")
        c.operation = 'MULTIPLY_ADD'
        nt.links.new(m, c.inputs[0])
        c.inputs[1].default_value = min(1.0, 0.9 * amount)
        c.inputs[2].default_value = 0.15 * wetness
        _feed(nt, mat, k, b, cw, c.outputs[0])

    # flatten an existing bump inside puddles (water fills the texture)
    ns = _sock(b.inputs, "Normal")
    if ns is not None and ns.is_linked and ns.links[0].from_node.type == 'BUMP':
        bump = ns.links[0].from_node
        st = _sock(bump.inputs, "Strength")
        if st is not None and not st.is_linked:
            f = _new(nt, k, "ShaderNodeMapRange", (x + 200, y - 250), "flat puddles")
            f.inputs["To Min"].default_value, f.inputs["To Max"].default_value = st.default_value, 0.0
            nt.links.new(m, f.inputs["Value"])
            _feed(nt, mat, k, bump, st, f.outputs["Result"])
    return True


# ---------------- lit windows ----------------
def _windows(mat, strength, threshold):
    """Emission from the texture's own bright, warm pixels (a generated facade's windows)."""
    nt, b = mat.node_tree, _principled(mat)
    tex = _image_tex(mat)
    if b is None or tex is None:
        return False
    k = "win"
    x, y = b.location.x - 700, b.location.y - 1100
    col = tex.outputs["Color"]
    bw = _new(nt, k, "ShaderNodeRGBToBW", (x - 400, y))
    nt.links.new(col, bw.inputs["Color"])
    mr = _new(nt, k, "ShaderNodeMapRange", (x - 200, y), "bright")
    mr.interpolation_type = 'SMOOTHSTEP'
    mr.inputs["From Min"].default_value, mr.inputs["From Max"].default_value = threshold, min(1.0, threshold + 0.2)
    nt.links.new(bw.outputs["Val"], mr.inputs["Value"])
    sep = _new(nt, k, "ShaderNodeSeparateColor", (x - 400, y - 250))
    nt.links.new(col, sep.inputs["Color"])
    warm = _new(nt, k, "ShaderNodeMath", (x - 200, y - 250), "warmth")
    warm.operation = 'SUBTRACT'
    nt.links.new(sep.outputs[0], warm.inputs[0])
    nt.links.new(sep.outputs[2], warm.inputs[1])
    wr = _new(nt, k, "ShaderNodeMapRange", (x, y - 250), "warm boost")
    wr.inputs["From Min"].default_value, wr.inputs["From Max"].default_value = -0.05, 0.25
    wr.inputs["To Min"].default_value, wr.inputs["To Max"].default_value = 0.35, 1.2
    nt.links.new(warm.outputs[0], wr.inputs["Value"])
    mul = _new(nt, k, "ShaderNodeMath", (x, y), "mask")
    mul.operation = 'MULTIPLY'
    nt.links.new(mr.outputs["Result"], mul.inputs[0])
    nt.links.new(wr.outputs["Result"], mul.inputs[1])
    st = _new(nt, k, "ShaderNodeMath", (x + 200, y), "strength")
    st.operation = 'MULTIPLY'
    nt.links.new(mul.outputs[0], st.inputs[0])
    st.inputs[1].default_value = strength
    tint = _new(nt, k, "ShaderNodeMix", (x + 200, y + 250), "warm light")
    tint.data_type = 'RGBA'
    _sock(tint.inputs, "Factor_Float").default_value = 0.35
    nt.links.new(col, _sock(tint.inputs, "A_Color"))
    _sock(tint.inputs, "B_Color").default_value = (*_kelvin_rgb(3000), 1)
    _feed(nt, mat, k, b, _sock(b.inputs, "Emission Color"), _sock(tint.outputs, "Result_Color"))
    _feed(nt, mat, k, b, _sock(b.inputs, "Emission Strength"), st.outputs[0])
    return True


# ---------------- world ----------------
def _env_node(w):
    if w is None or w.node_tree is None:
        return None
    return next((n for n in w.node_tree.nodes if n.type == 'TEX_ENVIRONMENT' and n.image is not None
                 and not n.name.startswith(TAG)), None)


def _background(nt):
    out = next((n for n in nt.nodes if n.type == 'OUTPUT_WORLD' and n.is_active_output), None) or \
        next((n for n in nt.nodes if n.type == 'OUTPUT_WORLD'), None)
    bg = None
    if out is not None and out.inputs["Surface"].is_linked:
        f = out.inputs["Surface"].links[0].from_node
        bg = f if f.type == 'BACKGROUND' else None
    bg = bg or next((n for n in nt.nodes if n.type == 'BACKGROUND'), None)
    return out, bg


def _find_sun_in_env(w, img):
    """Brightest compact blob in the upper half of an equirect image -> (image azimuth deg, elevation deg) or None.
    Blender maps u = 0.5 - azimuth / 360 (u = 0.5 looks along +X), v = 0.5 + elevation / 180."""
    cache = f"{img.name}|{img.size[0]}x{img.size[1]}"
    if w.get("ia_look_sun_cache") == cache:
        v = json.loads(w.get("ia_look_sun", "null"))
        return tuple(v) if v else None
    res = None
    try:
        import numpy as np
        if img.size[0] < 8 or img.size[1] < 4:
            raise ValueError("tiny")
        small = img.copy()
        try:
            small.scale(256, 128)
            a = np.empty(256 * 128 * 4, np.float32)
            small.pixels.foreach_get(a)
        finally:
            bpy.data.images.remove(small)
        a = a.reshape(128, 256, 4)
        lum = 0.2126 * a[..., 0] + 0.7152 * a[..., 1] + 0.0722 * a[..., 2]
        up = lum[64:]  # rows run bottom -> top: the upper half is the sky
        mx, med = float(up.max()), float(np.median(up))
        if mx > med * 1.25 and mx > 0.2:
            hot = up >= mx * 0.97
            if hot.mean() < 0.02:  # compact: a sun, not a bright overcast sky
                ys, xs = np.nonzero(hot)
                # circular mean for u (it wraps)
                ang = (xs + 0.5) / 256.0 * 2 * math.pi
                u = (math.atan2(float(np.sin(ang).mean()), float(np.cos(ang).mean())) / (2 * math.pi)) % 1.0
                v = 0.5 + (float(ys.mean()) + 0.5) / 128.0
                res = ((0.5 - u) * 360.0, (v - 0.5) * 180.0)
    except Exception:
        res = None
    w["ia_look_sun_cache"] = cache
    w["ia_look_sun"] = json.dumps(list(res) if res else None)
    return res


def _env_rotation(w, env, rotation_deg):
    """Return the env's current Z rotation (deg); set it when rotation_deg is given. Inserts a tagged mapping."""
    nt = w.node_tree
    vin = env.inputs["Vector"]
    mp = vin.links[0].from_node if vin.is_linked else None
    if mp is None:
        tc = _new(nt, "sky", "ShaderNodeTexCoord", (env.location.x - 450, env.location.y))
        mp = _new(nt, "sky", "ShaderNodeMapping", (env.location.x - 250, env.location.y))
        nt.links.new(tc.outputs["Generated"], mp.inputs["Vector"])
        _feed(nt, w, "sky", env, vin, mp.outputs["Vector"])
    if mp.type != 'MAPPING' or mp.inputs["Rotation"].is_linked:
        return 0.0, False
    if rotation_deg is not None:
        mp.inputs["Rotation"].default_value[2] = math.radians(rotation_deg)
    return math.degrees(mp.inputs["Rotation"].default_value[2]), True


def _world_keep(w, p, intensity, args):
    """Tune an existing world (an ia.sky environment): strength, tint, rotation. Returns info + sun azimuth hint."""
    nt = w.node_tree
    out, bg = _background(nt)
    env = _env_node(w)
    info = {"mode": "kept", "world": w.name}
    if bg is None:
        info["note"] = "no Background node: world left as is"
        return info, None
    s_in = bg.inputs["Strength"]
    if "ia_look_strength" not in w.keys():
        w["ia_look_strength"] = float(s_in.default_value)
    base = float(w["ia_look_strength"])
    mult, tint = p["env"]
    mult = mult ** max(0.0, intensity) if mult < 1 else mult
    if not s_in.is_linked:
        s_in.default_value = base * mult
    info["strength"] = round(base * mult, 4)
    sun = None
    if env is not None:
        info["environment"] = env.image.name
        cin = bg.inputs["Color"]
        if cin.is_linked:
            src = _source(cin)
            t = _new(nt, "sky", "ShaderNodeMix", (bg.location.x - 220, bg.location.y + 200), "tint")
            t.data_type, t.blend_type = 'RGBA', 'MULTIPLY'
            _sock(t.inputs, "Factor_Float").default_value = min(1.0, 1.0 * intensity)
            nt.links.new(src, _sock(t.inputs, "A_Color"))
            _sock(t.inputs, "B_Color").default_value = (*tint, 1)
            _feed(nt, w, "sky", bg, cin, _sock(t.outputs, "Result_Color"))
            info["tint"] = [round(c, 3) for c in tint]
        found = _find_sun_in_env(w, env.image)
        want_az = args.get("sun_azimuth")
        rot_arg = args.get("world_rotation")
        if found is not None and want_az is not None and rot_arg is None:
            rot_arg = found[0] - float(want_az)  # spin the sky so its sun sits where asked
        cur, ok = _env_rotation(w, env, rot_arg)
        info["rotation_deg"] = round(cur, 2)
        if found is not None:
            sun = ((found[0] - cur) % 360.0, found[1])
            info["sun_in_sky"] = {"azimuth_deg": round(sun[0], 1), "elevation_deg": round(sun[1], 1)}
    return info, sun


def _world_procedural(p, intensity, sun_az, sun_el):
    sc = bpy.context.scene
    w = bpy.data.worlds.get(WORLD_NAME)
    prev = sc.world
    if w is None:
        w = bpy.data.worlds.new(WORLD_NAME)
    if w.node_tree is None:
        w.use_nodes = True
    if prev is not None and prev != w:
        prev.use_fake_user = True  # never lose the user's world
        w["ia_look_prev_world"] = prev.name
    nt = w.node_tree
    for n in list(nt.nodes):
        nt.nodes.remove(n)
    out = nt.nodes.new("ShaderNodeOutputWorld")
    out.location = (400, 0)
    bg = nt.nodes.new("ShaderNodeBackground")
    bg.location = (200, 0)
    nt.links.new(bg.outputs[0], out.inputs["Surface"])
    s = p["sky"]
    info = {"mode": "procedural", "world": w.name, "previous_world": w.get("ia_look_prev_world")}
    if s["kind"] == "sky":
        sky = nt.nodes.new("ShaderNodeTexSky")
        sky.location = (0, 0)
        for t in ("MULTIPLE_SCATTERING", "NISHITA", "HOSEK_WILKIE"):
            try:
                sky.sky_type = t
                break
            except TypeError:
                continue
        if hasattr(sky, "sun_disc"):
            sky.sun_disc = False  # the sun lamp is the sun; a disc doubles it
        if hasattr(sky, "sun_elevation"):
            sky.sun_elevation = math.radians(max(0.5, sun_el))
            sky.sun_rotation = math.radians((90.0 - sun_az) % 360.0)  # Blender: rotation 0 = sun at +Y, clockwise
        if hasattr(sky, "air_density"):
            sky.air_density = 1.0 + 0.5 * max(0.0, intensity - 1)
        nt.links.new(sky.outputs["Color"], bg.inputs["Color"])
        bg.inputs["Strength"].default_value = s["strength"]
        info["sky"] = sky.sky_type
    else:
        tc = nt.nodes.new("ShaderNodeTexCoord")
        tc.location = (-800, 0)
        sep = nt.nodes.new("ShaderNodeSeparateXYZ")
        sep.location = (-600, 0)
        nt.links.new(tc.outputs["Generated"], sep.inputs[0])
        mr = nt.nodes.new("ShaderNodeMapRange")
        mr.location = (-400, 0)
        mr.inputs["From Min"].default_value, mr.inputs["From Max"].default_value = -0.05, 0.6
        nt.links.new(sep.outputs["Z"], mr.inputs["Value"])
        mix = nt.nodes.new("ShaderNodeMix")
        mix.data_type = 'RGBA'
        mix.location = (-200, 0)
        nt.links.new(mr.outputs["Result"], _sock(mix.inputs, "Factor_Float"))
        _sock(mix.inputs, "A_Color").default_value = (*s["horizon"], 1)
        _sock(mix.inputs, "B_Color").default_value = (*s["zenith"], 1)
        nt.links.new(_sock(mix.outputs, "Result_Color"), bg.inputs["Color"])
        bg.inputs["Strength"].default_value = s["strength"]
        info["sky"] = "gradient"
    sc.world = w
    return w, info


def _fog(w, density, colour, aniso, m, coll):
    """A volume box over the scene (and the camera). Also clears world-volume fog from older versions."""
    if w is not None and w.node_tree is not None:
        _unsplice(w, w.node_tree, "fog")
    if density <= 0:
        return None
    lo, hi = m["lo"].copy(), m["hi"].copy()
    pad = max(20.0, 0.6 * m["extent"])
    cam = bpy.context.scene.camera
    if cam is not None:
        c = cam.matrix_world.translation
        lo = Vector((min(lo.x, c.x), min(lo.y, c.y), min(lo.z, c.z)))
        hi = Vector((max(hi.x, c.x), max(hi.y, c.y), max(hi.z, c.z)))
    lo = Vector((lo.x - pad, lo.y - pad, min(lo.z, m["ground_z"]) - 1.0))
    hi = Vector((hi.x + pad, hi.y + pad, hi.z + 0.5 * pad))
    v = [(lo.x, lo.y, lo.z), (hi.x, lo.y, lo.z), (hi.x, hi.y, lo.z), (lo.x, hi.y, lo.z),
         (lo.x, lo.y, hi.z), (hi.x, lo.y, hi.z), (hi.x, hi.y, hi.z), (lo.x, hi.y, hi.z)]
    f = [(0, 3, 2, 1), (4, 5, 6, 7), (0, 1, 5, 4), (1, 2, 6, 5), (2, 3, 7, 6), (3, 0, 4, 7)]
    me = bpy.data.meshes.new(f"{TAG} Fog")
    me.from_pydata(v, [], f)
    me.update()
    mat = bpy.data.materials.new(f"{TAG} Fog")
    nt = mat.node_tree
    for n in list(nt.nodes):
        nt.nodes.remove(n)
    out = nt.nodes.new("ShaderNodeOutputMaterial")
    vol = nt.nodes.new("ShaderNodeVolumePrincipled")
    vol.location = (-250, 0)
    vol.inputs["Color"].default_value = (*colour, 1)
    vol.inputs["Density"].default_value = density
    vol.inputs["Anisotropy"].default_value = aniso
    nt.links.new(vol.outputs["Volume"], out.inputs["Volume"])
    me.materials.append(mat)
    o = bpy.data.objects.new(f"{TAG} Fog", me)
    o.display_type = 'BOUNDS'
    o.hide_select = True
    for attr in ("visible_shadow",):
        if hasattr(o, attr):
            setattr(o, attr, False)
    coll.objects.link(o)
    return o


# ---------------- lights ----------------
def _clear_made():
    """Remove every object this module made (lights, fog box) and their data."""
    c = bpy.data.collections.get(COLL)
    objs = [o for o in (list(c.objects) if c else []) if _is_ours(o)]
    objs += [o for o in bpy.data.objects if _is_ours(o) and o.type in ('LIGHT', 'MESH') and o not in objs]
    gone = 0
    for o in objs:
        d = o.data
        bpy.data.objects.remove(o, do_unlink=True)
        gone += 1
        if d is None or d.users:
            continue
        if isinstance(d, bpy.types.Light):
            bpy.data.lights.remove(d)
        elif isinstance(d, bpy.types.Mesh):
            mats = [mm for mm in d.materials if mm is not None and mm.name.startswith(TAG)]
            bpy.data.meshes.remove(d)
            for mm in mats:
                if mm.users == 0:
                    bpy.data.materials.remove(mm)
    return gone


def _light(name, kind, colour, energy, coll, shadow=True):
    d = bpy.data.lights.new(f"{TAG} {name}", kind)
    _set_light_colour(d, colour)
    d.energy = energy
    if hasattr(d, "use_shadow"):
        d.use_shadow = shadow
    o = bpy.data.objects.new(f"{TAG} {name}", d)
    coll.objects.link(o)
    return o


def _sun(name, colour, strength, az, el, angle, coll, shadow=True):
    o = _light(name, 'SUN', colour, strength, coll, shadow)
    o.data.angle = math.radians(angle)
    _aim_from(o, _dir(az, el))
    o.location = (0, 0, 50)
    return o


# ---------------- commands ----------------
def look_list(args):
    return {
        "presets": {k: v["desc"] for k, v in PRESETS.items()},
        "args": {
            "preset": "one of the presets",
            "intensity": "0..2 (default 1): strength of the look (tint, fog, wet, windows, rim)",
            "fog": "true | false | density per metre (default: the preset's haze, scaled to the scene's size)",
            "wet": "true | false | [object names] (default: large flat ground meshes on rainy/night presets)",
            "windows": "true | false | [object names] (default: tall textured meshes on night presets)",
            "windows_threshold": "0..1 brightness above which the texture glows (default 0.62)",
            "exposure": "stops (default per preset)",
            "keep_world": "keep the scene's ia.sky environment and tune it (default true when there is one)",
            "sun_azimuth / sun_elevation": "degrees, world space (default: from the sky image, else camera-relative)",
            "world_rotation": "degrees: spin the environment (the sun lamp follows a detected sun)",
            "practicals": "neon_night: number of coloured street-level lights (0-8, default 0)",
            "dof": "false turns camera depth of field off; true focuses on the subject at f/2.8",
        },
    }


def look_apply(args):
    name = args.get("preset")
    if name not in PRESETS:
        raise ValueError(f"preset must be one of {list(PRESETS)}")
    p = PRESETS[name]
    intensity = max(0.0, min(2.0, float(args.get("intensity", 1.0))))
    sc = bpy.context.scene
    m = _measure()
    centre = (m["lo"] + m["hi"]) / 2
    radius = max(3.0, (m["hi"] - m["lo"]).length / 2)
    yaw = _camera_yaw(centre)
    notes = []
    changed = {"preset": name, "intensity": intensity}

    # ---- undo what an earlier apply made (materials, then lights) ----
    for mat in bpy.data.materials:
        if mat.node_tree is None:
            continue
        for k in ("wet", "win"):
            if _key(k) in mat.keys() or any(n.name.startswith(f"{TAG} {k} ") for n in mat.node_tree.nodes):
                _unsplice(mat, mat.node_tree, k)
    removed = _clear_made()
    coll = _collection()

    # ---- world ----
    w = sc.world
    for ww in bpy.data.worlds:
        if ww.node_tree is not None and ww.name != WORLD_NAME:
            _unsplice(ww, ww.node_tree, "sky")
            if "ia_look_strength" in ww.keys():  # restore the strength an earlier apply changed
                _, bg0 = _background(ww.node_tree)
                if bg0 is not None and not bg0.inputs["Strength"].is_linked:
                    bg0.inputs["Strength"].default_value = float(ww["ia_look_strength"])
                del ww["ia_look_strength"]
    has_env = _env_node(w) is not None
    keep = args.get("keep_world")
    keep = has_env if keep is None else bool(keep)
    if keep and w is not None and w.name == WORLD_NAME:
        prev = bpy.data.worlds.get(w.get("ia_look_prev_world", ""))
        if prev is not None and _env_node(prev) is not None:
            w = sc.world = prev  # back to the user's ia.sky world
            has_env = True
    sun_hint = None
    sun = p["sun"]
    sun_el = float(args.get("sun_elevation", sun[0] if sun else 35))
    sun_az = args.get("sun_azimuth")
    if keep and w is not None:
        winfo, sun_hint = _world_keep(w, p, intensity, args)
        if sun_az is None and sun_hint is not None:
            sun_az = sun_hint[0]
            notes.append("sun lamp aligned to the sun in the sky image")
    if sun_az is None:
        sun_az = yaw + 180.0 + (sun[1] if sun else 30)
    sun_az = float(sun_az) % 360.0
    if not (keep and w is not None):
        w, winfo = _world_procedural(p, intensity, sun_az, sun_el)
    changed["world"] = winfo

    # ---- fog ----
    fog_arg = args.get("fog")
    base_d, fcol, aniso = p["fog"]
    scale = max(0.5, min(25.0, 1000.0 / m["extent"]))
    if fog_arg is False:
        dens = 0.0
    elif isinstance(fog_arg, (int, float)) and not isinstance(fog_arg, bool):
        dens = float(fog_arg)
    else:
        dens = (base_d or (0.0008 if fog_arg is True else 0.0)) * scale * intensity
    fog = _fog(w, dens, fcol, aniso, m, coll)
    changed["fog"] = {"object": fog.name, "density": round(dens, 5), "visibility_m": round(3.0 / dens, 1)} if fog else None
    eev = getattr(sc, "eevee", None)
    if fog and eev is not None:
        if hasattr(eev, "use_volumetric_shadows"):
            eev.use_volumetric_shadows = bool(p.get("god_rays"))
        if sc.camera is not None and sc.camera.data.clip_end < m["extent"] * 2:
            notes.append(f"camera clip_end {sc.camera.data.clip_end} m is shorter than the scene: fog stops there")

    # ---- lights ----
    made = []
    ik = 0.6 + 0.4 * intensity
    if p.get("studio"):
        target = centre
        for nm, az_rel, el, mult, E, k in (("Key", 40, 35, 1.6, 4.0, 5200), ("Fill", -65, 15, 1.9, 1.0, 6500),
                                           ("Rim", 165, 40, 1.6, 3.0 * ik, 7000)):
            d = radius * mult
            o = _light(nm, 'AREA', k, E * 4.0 * d * d, coll)
            o.data.shape = 'DISK'
            o.data.size = radius * 0.6
            v = _dir(yaw + 180 + az_rel, el)
            o.location = target + v * d
            _aim_from(o, v)
            made.append(o.name)
    if sun:
        s = _sun("Sun", sun[2], sun[3], sun_az, sun_el, sun[4], coll)
        made.append(s.name)
    if p.get("fill"):
        col, st = p["fill"]
        made.append(_sun("Fill", col, st, (sun_az + 180) % 360, 35, 30, coll, shadow=False).name)
    if p.get("rim"):
        col, st = p["rim"]
        made.append(_sun("Rim", col, st * ik, yaw + 10, 20, 3, coll, shadow=False).name)
    n_prac = int(args.get("practicals") or 0)
    if n_prac:
        if name != "neon_night":
            notes.append("practicals are a neon_night option: ignored")
        else:
            cam = sc.camera
            right = (cam.matrix_world.to_3x3() @ Vector((1, 0, 0))) if cam else Vector((1, 0, 0))
            right.z = 0
            right = right.normalized() if right.length > 1e-6 else Vector((1, 0, 0))
            fwd = Vector((math.cos(math.radians(yaw)), math.sin(math.radians(yaw)), 0))
            neon = [(1.0, 0.1, 0.6), (0.1, 0.7, 1.0), (1.0, 0.45, 0.08), (0.5, 0.15, 1.0)]
            step = max(3.0, radius * 0.35)
            for i in range(max(0, min(8, n_prac))):
                side = -1 if i % 2 == 0 else 1
                o = _light(f"Practical {i + 1}", 'POINT', neon[i % len(neon)], 600.0 * intensity, coll)
                o.data.shadow_soft_size = 0.3
                o.location = centre + right * side * step * 0.6 + fwd * (i // 2 - 0.5) * step
                o.location.z = m["ground_z"] + 3.0
                made.append(o.name)
    changed["lights"] = made
    changed["replaced"] = removed
    others = [o.name for o in sc.objects if o.type == 'LIGHT' and not _is_ours(o) and not o.hide_render]
    if others:
        changed["other_lights_kept"] = others[:20]

    # ---- wet ground ----
    wet_arg = args.get("wet")
    wet_on = p["wet"] if wet_arg is None else bool(wet_arg)
    wet_done = []
    if wet_on and intensity > 0:
        objs = _resolve_objects(wet_arg if isinstance(wet_arg, list) else True, m["ground"])
        for mat in _mats_of(objs):
            if _wet(mat, intensity, m["extent"]):
                wet_done.append(mat.name)
        if not objs:
            notes.append("wet: no large flat ground mesh found (pass wet: [names])")
        if wet_done and eev is not None and hasattr(eev, "use_raytracing"):
            eev.use_raytracing = True  # reflections in the puddles
    changed["wet"] = wet_done

    # ---- lit windows ----
    win_arg = args.get("windows")
    strength = p["windows"] * intensity
    win_on = (strength > 0) if win_arg is None else bool(win_arg)
    win_done = []
    if win_on:
        if strength <= 0:
            strength = 2.0 * max(intensity, 0.5)
            notes.append("windows on a day preset: low strength")
        objs = _resolve_objects(win_arg if isinstance(win_arg, list) else True, m["facades"])
        thr = float(args.get("windows_threshold", 0.62))
        ground_mats = set(_mats_of(m["ground"]))
        for mat in _mats_of(objs):
            if mat in ground_mats and not isinstance(win_arg, list):
                continue
            if _windows(mat, strength, thr):
                win_done.append(mat.name)
    changed["windows"] = win_done

    # ---- colour management ----
    vs = sc.view_settings
    vs.view_transform = 'AgX'
    try:
        vs.look = p["look"]
    except TypeError:
        vs.look = 'None'
        notes.append(f"look {p['look']!r} not available here")
    vs.exposure = float(args.get("exposure", p["exposure"]))
    vs.gamma = 1.0
    changed["colour"] = {"view": vs.view_transform, "look": vs.look, "exposure": vs.exposure}

    # ---- camera depth of field ----
    dof = args.get("dof")
    if dof is not None and sc.camera is not None:
        cd = sc.camera.data
        cd.dof.use_dof = bool(dof)
        if dof:
            cm = sc.camera.matrix_world
            dg, o0, dv = bpy.context.evaluated_depsgraph_get(), cm.translation.copy(), cm.to_3x3() @ Vector((0, 0, -1))
            hit, loc = False, None
            for _ in range(8):  # step through the fog box and other IA Look objects
                hit, loc, _n, _i, ob, _mx = sc.ray_cast(dg, o0, dv)
                if not hit or not _is_ours(ob):
                    break
                o0 = loc + dv * 1e-3
                hit = False
            cd.dof.focus_object = None
            cd.dof.focus_distance = (loc - cm.translation).length if hit else (centre - cm.translation).length
            cd.dof.aperture_fstop = 2.8
        changed["dof"] = bool(dof)
    if notes:
        changed["notes"] = notes
    return changed


COMMANDS = {"look_list": (look_list, "read"), "look_apply": (look_apply, "edit")}
