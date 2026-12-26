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

# Self-calibration per preset.
# mid: where the frame's mid-tones land (scene-linear log-average after exposure; 0.18 = a grey card in daylight).
#      Night presets sit lower (dark but readable). The metering render sets exposure to hit it.
# hero: (key colour, key irradiance W/m2, rim colour, rim irradiance) of the soft spots aimed at the hero.
# lamps: (colour, irradiance W/m2 on the ground under each lamp) of the practicals added under emissive lamp heads,
#        or None (day presets: no practicals).
CALIB = {
    "golden_hour": dict(mid=0.17, hero=(3600, 1.2, 9000, 1.5), lamps=None),
    "sunny_day": dict(mid=0.18, hero=(5600, 0.8, 7000, 1.0), lamps=None),
    "overcast": dict(mid=0.18, hero=(6500, 1.0, 7000, 0.8), lamps=None),
    "blue_hour": dict(mid=0.085, hero=(4300, 2.0, 9500, 3.0), lamps=(3000, 7.0)),
    "neon_night": dict(mid=0.07, hero=(6000, 1.6, (0.9, 0.3, 1.0), 3.0), lamps=(2900, 7.0)),
    "noir": dict(mid=0.09, hero=(5000, 2.5, 7000, 3.0), lamps=(3600, 7.0)),
    "studio": dict(mid=0.18, hero=None, lamps=None),  # studio's three-point rig already lights the subject
    "storm": dict(mid=0.13, hero=(6500, 1.0, 7500, 1.2), lamps=None),
}
LAMP_WORDS = ("lamp", "light", "lantern", "streetlight", "bulb", "sconce")
NOT_LAMP_WORDS = ("pole", "post", "stand", "base", "column", "bracket")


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
        # a ground covers its footprint; a joined mesh of scattered lamp heads or poles spans as wide but does not
        is_ground = flat and big and low and not _all_emissive(o) and _cover(o, sx * sy) >= 0.2
        (ground if is_ground else rest).append(o)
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


def _cover(o, footprint):
    """Upward-facing area of a mesh / its world footprint (1 = a solid floor; ~0 = scattered small parts)."""
    me = o.data
    n = len(me.polygons)
    if n == 0 or footprint <= 0:
        return 0.0
    if n > 400000:
        return 1.0  # too big to sum cheaply; assume a real surface
    import numpy as np
    area = np.empty(n, np.float32)
    nrm = np.empty(n * 3, np.float32)
    me.polygons.foreach_get("area", area)
    me.polygons.foreach_get("normal", nrm)
    s = o.matrix_world.to_scale()
    up = np.abs(nrm.reshape(-1, 3)[:, 2]) > 0.7
    return float(area[up].sum()) * abs(s.x * s.y) / footprint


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
    _unsplice_weather(owner, nt, kind, {n.name for n in gone})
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


def _unsplice_weather(owner, nt, kind, gone):
    """Weathering added after a look reads from the look's nodes: move it back to the original sources."""
    weather = json.loads(owner.get("ia_weather_src", "{}"))
    originals = {e[1]: e for e in json.loads(owner.get(_key(kind), "[]"))}
    for ch, ident in (("color", "Base Color"), ("roughness", "Roughness")):
        src = weather.get(ch)
        if not src or src[0] not in gone or ident not in originals:
            continue
        to_n, _, fr_n, fr_s = originals[ident]
        fn = nt.nodes.get(fr_n) if fr_n else None
        fs = _sock(fn.outputs, fr_s) if fn is not None else None
        for link in list(_sock(nt.nodes[src[0]].outputs, src[1]).links):
            ts = link.to_socket
            if link.to_node.name in gone:
                continue
            nt.links.remove(link)
            if fs is not None:
                nt.links.new(fs, ts)
            else:  # a plain colour or value: copy it from the Principled socket
                ts.default_value = _sock(nt.nodes[to_n].inputs, ident).default_value
        weather[ch] = [fr_n, fr_s] if fs is not None else None
    if weather:
        owner["ia_weather_src"] = json.dumps(weather)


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
    if mat.get("ia_facade"):  # an ia.facade material has its own lit windows: just turn them up (scene_kit)
        try:
            from . import scene_kit
        except ImportError:
            return False
        scene_kit.set_window_glow(mat, strength)
        return True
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
    rc = bpy.data.collections.get(f"{TAG} Hero Receivers")
    if rc is not None:
        bpy.data.collections.remove(rc)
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


# ---------------- practicals: real lights under the scene's own lamps ----------------
def _mat_emission(mat):
    """(strength, rgb) a material emits with, or None. Principled emission or an Emission shader."""
    if mat is None or mat.node_tree is None:
        return None
    for n in mat.node_tree.nodes:
        if n.name.startswith(TAG):
            continue
        if n.type == 'BSDF_PRINCIPLED':
            st, col = _sock(n.inputs, "Emission Strength"), _sock(n.inputs, "Emission Color")
        elif n.type == 'EMISSION':
            st, col = _sock(n.inputs, "Strength"), _sock(n.inputs, "Color")
        else:
            continue
        if st is None or col is None or (not st.is_linked and st.default_value <= 0):
            continue
        rgb = (1.0, 0.8, 0.55) if col.is_linked else tuple(col.default_value[:3])
        lum = 0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2]
        if col.is_linked or lum > 0.05:
            return (1.0 if st.is_linked else float(st.default_value), rgb)
    return None


def _all_emissive(o):
    mats = [s.material for s in o.material_slots if s.material is not None]
    return bool(mats) and all(_mat_emission(m) for m in mats)


def _lamp_like(name):
    n = name.lower()
    return any(w in n for w in LAMP_WORDS) and not any(w in n for w in NOT_LAMP_WORDS)


def _islands(o, face_mask):
    """World-space islands of the masked faces (connected through the mesh's edges).
    -> [(centre Vector, min z, size, n_faces)]."""
    import numpy as np
    me = o.data
    nv, ne = len(me.vertices), len(me.edges)
    lab = np.arange(nv)
    if ne:
        e = np.empty(ne * 2, np.int64)
        me.edges.foreach_get("vertices", e)
        e = e.reshape(-1, 2)
        for _ in range(200):  # label propagation + pointer jumping: converges in a few passes for small parts
            old = lab.copy()
            m = np.minimum(lab[e[:, 0]], lab[e[:, 1]])
            np.minimum.at(lab, e[:, 0], m)
            np.minimum.at(lab, e[:, 1], m)
            lab = lab[lab]
            if (lab == old).all():
                break
    nf = len(me.polygons)
    ls = np.empty(nf, np.int64)
    me.polygons.foreach_get("loop_start", ls)
    lt = np.empty(nf, np.int64)
    me.polygons.foreach_get("loop_total", lt)
    lv = np.empty(len(me.loops), np.int64)
    me.loops.foreach_get("vertex_index", lv)
    ctr = np.empty(nf * 3, np.float32)
    me.polygons.foreach_get("center", ctr)
    ctr = ctr.reshape(-1, 3)
    co = np.empty(nv * 3, np.float32)
    me.vertices.foreach_get("co", co)
    co = co.reshape(-1, 3)
    fl = lab[lv[ls]]  # island of each face (from its first vertex)
    out = []
    mw = o.matrix_world
    sel = np.nonzero(face_mask)[0]
    if not len(sel):
        return out
    keys, inv = np.unique(fl[sel], return_inverse=True)
    for k in range(len(keys)):
        fs = sel[inv == k]
        vs = np.unique(lv[np.concatenate([np.arange(ls[f], ls[f] + lt[f]) for f in fs[:64]])])
        pts = [mw @ Vector(p) for p in co[vs]]
        c = mw @ Vector(ctr[fs].mean(0))
        zmin = min(p.z for p in pts)
        size = max((p - c).length for p in pts) * 2
        out.append((c, zmin, size, len(fs)))
    return out


def _find_lamps(m, skip):
    """Every lamp head in the scene: emissive faces (or lamp-named objects), clustered into islands.
    Street-level only (a beacon on a roof is not a street practical). -> [(centre, zmin, size, rgb)]."""
    import numpy as np
    found = []
    top = m["ground_z"] + 20.0
    for o in m["meshes"]:
        if o in skip or o.name.startswith(("IA ", "ImagineArt cutout")):
            continue
        em = [_mat_emission(s.material) for s in o.material_slots]
        named = _lamp_like(o.name)
        if not any(em) and not named:
            continue
        me = o.data
        nf = len(me.polygons)
        if nf == 0 or nf > 300000 or len(me.vertices) > 400000:
            continue
        mi = np.zeros(nf, np.int64)
        me.polygons.foreach_get("material_index", mi)
        if any(em):
            hot = np.array([bool(x) for x in em] or [False])
            mask = hot[np.clip(mi, 0, len(hot) - 1)]
        else:
            mask = np.ones(nf, bool)  # a lamp-named mesh with no emission: the whole object is the lamp
        if mask.sum() > 50000:
            continue  # a glowing facade or sign wall, not lamp heads
        rgb_of = {i: e[1] for i, e in enumerate(em) if e}
        default_rgb = next(iter(rgb_of.values()), (1.0, 0.8, 0.55))
        for c, zmin, size, _n in _islands(o, mask):
            if zmin > top or size > 12.0 or zmin < m["ground_z"] + 0.8:
                continue
            found.append((c, zmin, size, default_rgb))
    return found


def _add_practicals(lamps, p_name, coll, m, hero_pts, cap, ik):
    """A spot pointing down under each lamp head (the nearest `cap` to the camera / hero)."""
    cal = CALIB[p_name]["lamps"]
    sc = bpy.context.scene
    cam = sc.camera
    cpos = cam.matrix_world.translation if cam else Vector((0, 0, 0))
    fwd = (cam.matrix_world.to_3x3() @ Vector((0, 0, -1))).normalized() if cam else Vector((0, 1, 0))
    anchors = [cpos] + list(hero_pts)

    def score(lp):
        c = lp[0]
        d = min((c - a).length for a in anchors)
        ahead = (c - cpos).dot(fwd) > -5.0  # in front of (or just behind) the camera: its pool can be in frame
        return d if ahead else d * 3.0

    chosen = sorted(lamps, key=score)[:max(0, cap)]
    colour, e_ground = cal
    made = []
    for i, (c, zmin, size, rgb) in enumerate(chosen):
        h = max(1.0, zmin - m["ground_z"])
        sat = max(rgb) - min(rgb)
        col = rgb if sat > 0.6 else colour  # neon heads keep their colour, white / warm heads get sodium-warm
        o = _light(f"Practical Lamp {i + 1:02d}", 'SPOT', col, e_ground * 4 * math.pi * h * h * ik, coll)
        o.data.spot_size = math.radians(105)
        o.data.spot_blend = 0.6
        o.data.shadow_soft_size = max(0.05, min(0.4, size * 0.3))
        if hasattr(o.data, "use_soft_falloff"):
            o.data.use_soft_falloff = True
        o.location = (c.x, c.y, zmin - 0.05)
        o.rotation_euler = (0, 0, 0)  # a spot points down -Z
        o["ia_look_ground"] = (c.x, c.y, m["ground_z"])
        made.append(o)
    return made


# ---------------- hero: the brightest read in the frame ----------------
def _hero_objects(args, notes):
    """Hero objects (args.hero, else the shot target cine.py stored on the camera) -> (objects, point or None)."""
    sc = bpy.context.scene
    val = args.get("hero")
    if val is False:
        return [], None
    if isinstance(val, str):
        val = [val]
    if val:
        objs = [bpy.data.objects.get(n) for n in val]
        miss = [n for n, o in zip(val, objs) if o is None]
        if miss:
            notes.append(f"hero: no object named {miss}")
        return [o for o in objs if o is not None], None
    cam = sc.camera
    if cam is None:
        return [], None
    try:
        t = json.loads(cam.get("ia_shot", "{}")).get("target")
    except (TypeError, ValueError):
        t = None
    if isinstance(t, list) and t and all(isinstance(x, str) for x in t):
        objs = [bpy.data.objects[n] for n in t if n in bpy.data.objects]
        if objs:
            return objs, None
    if isinstance(t, list) and len(t) == 3 and all(isinstance(x, (int, float)) for x in t):
        return [], Vector(t)
    aim = bpy.data.objects.get(cam.name + " Aim")
    if aim is not None:
        return [], aim.matrix_world.translation.copy()
    return [], None


def _hero_box(objs, point):
    pts = []

    def walk(o):
        if o.type == 'MESH' and not _is_ours(o):
            pts.extend(_wbounds(o))
        for ch in o.children:
            walk(ch)
    for o in objs:
        walk(o)
    if not pts:
        if point is None:
            return None
        return point - Vector((1, 1, 0.75)), point + Vector((1, 1, 0.75))
    return (Vector((min(p.x for p in pts), min(p.y for p in pts), min(p.z for p in pts))),
            Vector((max(p.x for p in pts), max(p.y for p in pts), max(p.z for p in pts))))


def _add_hero_lights(p_name, box, objs, coll, ik):
    """A soft warm key from the camera side and a rim from behind, both spots sized to the hero (they do not
    paint the road around it). Parented to the hero so they follow a driving car."""
    cal = CALIB[p_name]["hero"]
    if cal is None or box is None:
        return []
    kcol, ke, rcol, re = cal
    lo, hi = box
    c = (lo + hi) / 2
    r = max(0.5, (hi - lo).length / 2)
    cam = bpy.context.scene.camera
    if cam is not None:
        v = cam.matrix_world.translation - c
        cam_az = math.degrees(math.atan2(v.y, v.x))
    else:
        cam_az = 0.0
    # light linking: the hero lights light only the hero, so neither paints a pool on the road nor shows up
    # as a big reflected highlight in a wet street
    recv = None
    if objs:
        recv = bpy.data.collections.get(f"{TAG} Hero Receivers") or bpy.data.collections.new(f"{TAG} Hero Receivers")
        for o in list(recv.objects):
            recv.objects.unlink(o)
        for o in objs:
            for x in [o] + list(o.children_recursive):
                if x.type in ('MESH', 'CURVE', 'SURFACE', 'META', 'FONT') and x.name not in recv.objects:
                    recv.objects.link(x)
    made = []
    for nm, az, el, col, e in (("Hero Key", cam_az + 40, 32, kcol, ke), ("Hero Rim", cam_az + 165, 28, rcol, re)):
        d = max(4.0, 3.0 * r)
        dv = _dir(az, el)
        o = _light(nm, 'SPOT', col, e * 4 * math.pi * d * d * ik, coll)
        o.data.spot_size = min(math.radians(120), 2 * math.atan(1.3 * r / d))
        o.data.spot_blend = 0.6
        o.data.shadow_soft_size = max(0.3, 0.25 * d)
        o.location = c + dv * d
        _aim_from(o, dv)
        if recv is not None and hasattr(o, "light_linking"):
            o.light_linking.receiver_collection = recv
        if objs:
            bpy.context.view_layer.update()
            mw = o.matrix_world.copy()
            o.parent = objs[0]
            o.matrix_world = mw
        o["ia_look_base_energy"] = o.data.energy
        made.append(o)
    return made


# ---------------- metering: a tiny EEVEE render sets the exposure ----------------
def _meter_render(long_side=96, samples=4):
    """Render the camera view tiny to a float EXR and return its scene-linear luminance (rows bottom->top)."""
    import os
    import tempfile
    import numpy as np
    sc = bpy.context.scene
    r, ims, eev = sc.render, sc.render.image_settings, sc.eevee
    saved = dict(engine=r.engine, x=r.resolution_x, y=r.resolution_y, pct=r.resolution_percentage, fp=r.filepath,
                 fmt=ims.file_format, depth=ims.color_depth, mode=ims.color_mode, taa=eev.taa_render_samples,
                 mb=r.use_motion_blur, comp=r.use_compositing, seq=r.use_sequencer, border=r.use_border)
    rx, ry = r.resolution_x * r.pixel_aspect_x, r.resolution_y * r.pixel_aspect_y
    w = long_side if rx >= ry else max(8, round(long_side * rx / ry))
    h = max(8, round(long_side * ry / rx)) if rx >= ry else long_side
    fd, path = tempfile.mkstemp(prefix="ia_look_meter_", suffix=".exr")
    os.close(fd)
    img = None
    try:
        r.engine = 'BLENDER_EEVEE'
        r.resolution_x, r.resolution_y, r.resolution_percentage = w, h, 100
        r.use_motion_blur = r.use_compositing = r.use_sequencer = r.use_border = False
        ims.file_format = 'OPEN_EXR'
        ims.color_mode = 'RGB'
        ims.color_depth = '16'
        eev.taa_render_samples = samples
        r.filepath = path
        bpy.ops.render.render(write_still=True)
        img = bpy.data.images.load(path, check_existing=False)
        a = np.empty(img.size[0] * img.size[1] * 4, np.float32)
        img.pixels.foreach_get(a)
        a = a.reshape(img.size[1], img.size[0], 4)
        return 0.2126 * a[..., 0] + 0.7152 * a[..., 1] + 0.0722 * a[..., 2]
    finally:
        if img is not None:
            bpy.data.images.remove(img)
        try:
            os.remove(path)
        except OSError:
            pass
        r.engine = saved["engine"]
        r.resolution_x, r.resolution_y, r.resolution_percentage = saved["x"], saved["y"], saved["pct"]
        r.filepath = saved["fp"]
        ims.file_format = saved["fmt"]
        ims.color_mode = saved["mode"]
        try:
            ims.color_depth = saved["depth"]
        except TypeError:
            pass
        eev.taa_render_samples = saved["taa"]
        r.use_motion_blur, r.use_compositing, r.use_sequencer, r.use_border = \
            saved["mb"], saved["comp"], saved["seq"], saved["border"]


def _to_screen(p):
    from bpy_extras.object_utils import world_to_camera_view
    sc = bpy.context.scene
    v = world_to_camera_view(sc, sc.camera, Vector(p))
    return v.x, v.y, v.z


def _screen_box(box):
    lo, hi = box
    pts = [_to_screen((x, y, z)) for x in (lo.x, hi.x) for y in (lo.y, hi.y) for z in (lo.z, hi.z)]
    pts = [p for p in pts if p[2] > 0]
    if not pts:
        return None
    x0, x1 = max(0.0, min(p[0] for p in pts)), min(1.0, max(p[0] for p in pts))
    y0, y1 = max(0.0, min(p[1] for p in pts)), min(1.0, max(p[1] for p in pts))
    return (x0, y0, x1, y1) if x1 > x0 and y1 > y0 else None


def _analyse(lum, hero_sb):
    """Mid-tones (trimmed log-average), the hero's brightness and the brightest pool outside the hero."""
    import numpy as np
    h, w = lum.shape
    v = np.sort(lum.ravel())
    lo_v, hi_v = v[int(0.10 * (len(v) - 1))], v[int(0.97 * (len(v) - 1))]
    sel = v[(v >= lo_v) & (v <= hi_v)]
    mid = float(np.exp(np.log(np.maximum(sel, 1e-5)).mean())) if len(sel) else 1e-3
    clip = max(1e-4, float(v[int(0.90 * (len(v) - 1))]) * 3.0)  # a lamp head seen directly is an emitter, not a pool
    L = np.minimum(lum, clip)
    k = max(3, w // 12)
    pad = np.pad(L, k // 2, mode="edge")
    cs = pad.cumsum(0).cumsum(1)
    cs = np.pad(cs, ((1, 0), (1, 0)))
    blur = (cs[k:k + h, k:k + w] - cs[:h, k:k + w] - cs[k:k + h, :w] + cs[:h, :w]) / (k * k)
    out = dict(mid=mid, hero=None, pool=None, pool_xy=None, k=k, w=w)
    mask = np.ones_like(L, bool)
    if hero_sb is not None:
        x0, y0, x1, y1 = hero_sb
        ix0, ix1 = int(x0 * w), max(int(x0 * w) + 1, int(x1 * w))
        iy0, iy1 = int(y0 * h), max(int(y0 * h) + 1, int(y1 * h))
        cx0, cx1 = ix0 + (ix1 - ix0) // 5, ix1 - (ix1 - ix0) // 5  # inner 60%: the hero, not the road around it
        cy0, cy1 = iy0 + (iy1 - iy0) // 5, iy1 - (iy1 - iy0) // 5
        out["hero"] = float(L[cy0:max(cy1, cy0 + 1), cx0:max(cx1, cx0 + 1)].mean())
        mx, my = max(1, (ix1 - ix0) // 10), max(1, (iy1 - iy0) // 10)
        # the hero's own reflection in a wet street and its own lamps' pools sit just under it: not a rival pool
        mask[max(0, iy0 - (iy1 - iy0)):iy1 + my, max(0, ix0 - mx):ix1 + mx] = False
    if mask.any():
        b = np.where(mask, blur, -1.0)
        iy, ix = np.unravel_index(int(np.argmax(b)), b.shape)
        out["pool"], out["pool_xy"] = float(b[iy, ix]), (float((ix + 0.5) / w), float((iy + 0.5) / h))
    return out


def _calibrate(p_name, box, practicals, hero_lights):
    """Meter, keep the hero brighter than any look-light pool, then set exposure so mid-tones hit the target."""
    sc = bpy.context.scene
    target = CALIB[p_name]["mid"]
    hero_sb = _screen_box(box) if box is not None else None
    rep = {"hero_screen_box": [round(v, 2) for v in hero_sb] if hero_sb else None, "target_mid": target, "renders": 0, "dimmed_practicals": [], "hero_boost": 1.0}
    for it in range(3):
        a = _analyse(_meter_render(), hero_sb)
        rep["renders"] += 1
        # day: the sun is the key and a sunlit sky or facade may out-shine a dark car; balance only at night
        night = CALIB[p_name]["lamps"] is not None
        if not night or a["hero"] is None or a["pool"] is None or a["hero"] >= 1.1 * a["pool"] or it == 2:
            break
        changed = False
        px, py = a["pool_xy"]
        reach = 2.5 * a["k"] / a["w"]
        for o in practicals:
            g = o.get("ia_look_ground")
            if g is None:
                continue
            sx, sy, sz = _to_screen(tuple(g))
            if sz > 0 and abs(sx - px) < reach and abs(sy - py) < reach * 1.8:
                f = max(0.2, min(0.8, a["hero"] / a["pool"] * 0.8))
                o.data.energy *= f
                rep["dimmed_practicals"].append(o.name)
                changed = True
        # a pool our practicals made: dimmed above, and the hero may go up to 4x. A brighter spot no look light made
        # (an emissive surface or its reflection in a wet street) only gets the hero up to 2x: it is the scene's own
        cap = 4.0 if changed else 2.0
        if not changed:
            rep["rival_not_ours_xy"] = [round(px, 2), round(py, 2)]
        if hero_lights and rep["hero_boost"] < cap:
            f = min(cap / rep["hero_boost"], max(1.25, 1.3 * a["pool"] / max(a["hero"], 1e-5)))
            for o in hero_lights:
                o.data.energy *= f
            rep["hero_boost"] = round(rep["hero_boost"] * f, 2)
            changed = True
        if not changed:
            break
    rep["dimmed_practicals"] = sorted(set(rep["dimmed_practicals"]))
    exposure = max(-4.0, min(6.0, math.log2(target / max(a["mid"], 1e-6))))
    rep.update(mid_linear=round(a["mid"], 5), exposure=round(exposure, 2))
    if a["hero"] is not None:
        rep["hero_lum"] = round(a["hero"], 5)
    if a["pool"] is not None:
        rep["brightest_pool"] = round(a["pool"], 5)
        rep["brightest_pool_xy"] = [round(a["pool_xy"][0], 2), round(a["pool_xy"][1], 2)]  # 0..1, from bottom-left
        if a["hero"] is not None:
            rep["hero_vs_pool"] = round(a["hero"] / max(a["pool"], 1e-6), 2)
    return exposure, rep


# ---------------- grounding (EEVEE 5.x) ----------------
def _grounding(eev):
    """Contact darkening where things meet the ground: screen-space ray tracing + horizon-scan fast GI (its AO
    term is what grounds a car's tyres and a person's feet), and soft shadows with a few rays."""
    done = {}
    for attr, val in (("use_raytracing", True), ("ray_tracing_method", 'SCREEN'), ("use_fast_gi", True),
                      ("fast_gi_method", 'GLOBAL_ILLUMINATION'), ("use_shadows", True)):
        if hasattr(eev, attr):
            try:
                setattr(eev, attr, val)
                done[attr] = val
            except (TypeError, AttributeError):
                pass
    if hasattr(eev, "fast_gi_distance") and eev.fast_gi_distance < 1.5:
        eev.fast_gi_distance = 3.0  # metres the horizon scan looks for occluders: car-to-road scale
        done["fast_gi_distance"] = 3.0
    if hasattr(eev, "shadow_ray_count") and eev.shadow_ray_count < 2:
        eev.shadow_ray_count = 2
    if hasattr(eev, "shadow_step_count") and eev.shadow_step_count < 8:
        eev.shadow_step_count = 8
    return done


# ---------------- commands ----------------
def look_list(args):
    return {
        "presets": {k: v["desc"] for k, v in PRESETS.items()},
        "args": {
            "preset": "one of the presets",
            "intensity": "0..2 (default 1): strength of the look (colour tint, contrast, light strength, wet, windows); "
                         "does not change fog",
            "haze": "0..2 (default 1): fog / mist thickness only (0 = no fog)",
            "fog": "true | false | density per metre (default: the preset's haze, scaled to the scene's size)",
            "wet": "true | false | [object names] (default: large flat ground meshes on rainy/night presets)",
            "windows": "true | false | [object names] (default: tall textured meshes on night presets)",
            "windows_threshold": "0..1 brightness above which the texture glows (default 0.62)",
            "exposure": "stops; overrides the automatic exposure",
            "auto_exposure": "true (default): a tiny EEVEE metering render sets exposure so the mid-tones land in "
                             "the preset's range (night darker but readable); false = the preset's fixed exposure",
            "hero": "object name(s) to keep the brightest read: a soft key + rim aimed at it (default: the camera's "
                    "shot target from blender_live_shot); false = none",
            "lamps": "night presets: true (default) adds a real light under each emissive lamp head near the camera / "
                     "hero (cap 24); a number sets the cap; false = none. Day presets: none",
            "keep_world": "keep the scene's ia.sky environment and tune it (default true when there is one)",
            "sun_azimuth / sun_elevation": "degrees, world space (default: from the sky image, else camera-relative)",
            "world_rotation": "degrees: spin the environment (the sun lamp follows a detected sun)",
            "practicals": "neon_night: number of extra coloured street-level lights (0-8, default 0)",
            "dof": "false turns camera depth of field off; true focuses on the subject at f/2.8",
        },
    }


def look_apply(args):
    name = args.get("preset")
    if name not in PRESETS:
        raise ValueError(f"preset must be one of {list(PRESETS)}")
    p = PRESETS[name]
    intensity = max(0.0, min(2.0, float(args.get("intensity", 1.0))))
    haze = max(0.0, min(2.0, float(args.get("haze", 1.0))))
    sc = bpy.context.scene
    m = _measure()
    centre = (m["lo"] + m["hi"]) / 2
    radius = max(3.0, (m["hi"] - m["lo"]).length / 2)
    yaw = _camera_yaw(centre)
    notes = []
    changed = {"preset": name, "intensity": intensity, "haze": haze}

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
        dens = (base_d or (0.0008 if fog_arg is True else 0.0)) * scale * haze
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
    # practicals: the scene's own lamp heads light the street (night presets)
    hero_objs, hero_pt = _hero_objects(args, notes)
    box = _hero_box(hero_objs, hero_pt)
    skip = set()
    for o in hero_objs:
        skip.add(o)
        skip.update(o.children_recursive)
    lamps_arg = args.get("lamps")
    practicals = []
    if CALIB[name]["lamps"] is not None and lamps_arg is not False:
        cap = 24 if lamps_arg in (None, True) else max(0, min(64, int(lamps_arg)))
        found = _find_lamps(m, skip)
        hero_c = [(box[0] + box[1]) / 2] if box else []
        practicals = _add_practicals(found, name, coll, m, hero_c, cap, ik)
        made += [o.name for o in practicals]
        changed["lamps"] = {"found": len(found), "lit": len(practicals)}
    elif lamps_arg and CALIB[name]["lamps"] is None:
        notes.append("lamps: a night-preset option (blue_hour, neon_night, noir): none on a day preset")
    # hero key + rim
    hero_lights = _add_hero_lights(name, box, hero_objs, coll, ik) if box is not None else []
    made += [o.name for o in hero_lights]
    if box is not None:
        changed["hero"] = {"objects": [o.name for o in hero_objs] or None,
                           "point": [round(x, 2) for x in hero_pt] if hero_pt is not None else None,
                           "lights": [o.name for o in hero_lights]}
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
    vs.gamma = 1.0
    if eev is not None:
        changed["grounding"] = _grounding(eev)
    auto = args.get("auto_exposure", True) and args.get("exposure") is None and sc.camera is not None
    if auto:
        try:
            exp, meter = _calibrate(name, box, practicals, hero_lights)
            changed["meter"] = meter
        except Exception as ex:  # a failed metering render must not lose the look
            exp = p["exposure"]
            notes.append(f"auto exposure failed ({ex}); preset exposure used")
    else:
        exp = float(args.get("exposure", p["exposure"]))
    vs.exposure = exp
    changed["colour"] = {"view": vs.view_transform, "look": vs.look, "exposure": round(vs.exposure, 2),
                         "exposure_source": "metered" if auto and "meter" in changed else
                         ("args" if args.get("exposure") is not None else "preset")}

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
