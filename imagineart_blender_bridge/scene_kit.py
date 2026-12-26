# SPDX-License-Identifier: GPL-3.0-or-later
"""Turn generated media into scene pieces (main thread only):

- material: a tileable texture becomes a material at a real-world tile size on the target meshes (box projection in
  each object's own metres, so it needs no UVs and stays the same size across objects; per-object random offset and
  flip plus a noise-blended second look-up and a macro drift hide the repeats), roughness and bump from its tones.
- facade: a generated building facade on building meshes, floors measured from the ground, lit windows at night from
  the texture's own bright warm pixels (material property ia_window_glow; nodes "IA Facade ...").
- backdrop: an image plate parented to the camera that fills its frame at a distance, lit by itself, casting no
  shadows.
- cutout: an image with transparency on an upright card of a real-world height, standing on the floor and turning
  to face the camera around Z.
- cutout_video: a green-screen video on an upright card, chroma-keyed in its material, looping, facing the camera.
- sound: an audio file as a Sequencer sound strip at a frame, on the first free channel.

All of these work in a background Blender too (no operators, no window needed).
"""
import math
import os

import bpy
from mathutils import Vector

from . import paths

MODES = ("material", "facade", "backdrop", "cutout", "cutout_video", "sound")


def _image(path):
    return paths.load_image(path)


def _new_material(name):
    mat = bpy.data.materials.new(name[:63])
    mat.use_nodes = True
    return mat, mat.node_tree


def _bsdf(nt):
    return next((n for n in nt.nodes if n.type == 'BSDF_PRINCIPLED'), None)


def _transparent(mat):
    if hasattr(mat, "surface_render_method"):  # EEVEE Next (4.2+)
        mat.surface_render_method = 'DITHERED'
    elif hasattr(mat, "blend_method"):
        mat.blend_method = 'HASHED'


def _quad(name, w, h, plane="XZ", bottom=True):
    """A one-face mesh with UVs. XZ: upright, facing -Y, origin at the bottom middle. XY: facing +Z, centred."""
    if plane == "XZ":
        z0 = 0.0 if bottom else -h / 2
        v = [(-w / 2, 0, z0), (w / 2, 0, z0), (w / 2, 0, z0 + h), (-w / 2, 0, z0 + h)]
    else:
        v = [(-w / 2, -h / 2, 0), (w / 2, -h / 2, 0), (w / 2, h / 2, 0), (-w / 2, h / 2, 0)]
    me = bpy.data.meshes.new(name)
    me.from_pydata(v, [], [(0, 1, 2, 3)])
    uv = me.uv_layers.new(name="UVMap")
    for i, co in enumerate([(0, 0), (1, 0), (1, 1), (0, 1)]):
        uv.data[i].uv = co
    me.update()
    ob = bpy.data.objects.new(name, me)
    _collection("ImagineArt scene pieces").objects.link(ob)
    return ob


def _collection(name):
    c = bpy.data.collections.get(name)
    if c is None:
        c = bpy.data.collections.new(name)
        bpy.context.scene.collection.children.link(c)
    return c


def _aspect(img):
    w, h = img.size[0], img.size[1]
    return (w / h) if w and h else 1.0


# ---------------- shared node helpers (texture, facade, cutout video) ----------------
def _n(nt, bl_type, name, loc, op=None):
    n = nt.nodes.new(bl_type)
    n.name = n.label = name[:63]
    n.location = loc
    if op:
        n.operation = op
    return n


def _math(nt, name, op, a, b=None, loc=(0, 0), c=None):
    """A Math node; a/b/c are sockets or numbers."""
    m = _n(nt, "ShaderNodeMath", name, loc, op)
    for i, v in enumerate((a, b, c)):
        if v is None:
            continue
        if isinstance(v, (int, float)):
            m.inputs[i].default_value = v
        else:
            nt.links.new(v, m.inputs[i])
    return m.outputs[0]


def _sock(socks, ident):
    return next(s for s in socks if s.identifier == ident)


def _reuse_material(kind, path, key, name):
    """Idempotent re-runs: the material this kit made before from the same file and settings is cleared and rebuilt
    in place (objects already using it update too); otherwise a new one."""
    src = os.path.abspath(path)
    for m in bpy.data.materials:
        if m.get("ia_kit") == kind and m.get("ia_source") == src and m.get("ia_key") == key and m.node_tree:
            m.node_tree.nodes.clear()
            if m.node_tree.animation_data:
                m.node_tree.animation_data_clear()
            out = m.node_tree.nodes.new("ShaderNodeOutputMaterial")
            out.location = (400, 0)
            b = m.node_tree.nodes.new("ShaderNodeBsdfPrincipled")
            b.location = (100, 0)
            m.node_tree.links.new(b.outputs[0], out.inputs["Surface"])
            return m, m.node_tree
    mat, nt = _new_material(name)
    mat["ia_kit"], mat["ia_source"], mat["ia_key"] = kind, src, key
    return mat, nt


def _metric_coords(nt, tag, x, y, world_z=False):
    """Object-aligned coordinates in metres: the object's own axes (so box projection follows a turned building)
    with its scale taken out (so one repeat is the same real size on every object). world_z: height measured from
    the world ground instead (facade floors line up with the street on every building)."""
    geo = _n(nt, "ShaderNodeNewGeometry", f"{tag} position", (x, y))
    loc = _n(nt, "ShaderNodeVectorTransform", f"{tag} to object", (x + 180, y))
    loc.vector_type, loc.convert_from, loc.convert_to = 'POINT', 'WORLD', 'OBJECT'
    nt.links.new(geo.outputs["Position"], loc.inputs["Vector"])
    sc = _n(nt, "ShaderNodeCombineXYZ", f"{tag} object scale", (x + 360, y - 200))
    for i, unit in enumerate(((1, 0, 0), (0, 1, 0), (0, 0, 1))):
        vt = _n(nt, "ShaderNodeVectorTransform", f"{tag} axis {i}", (x, y - 200 - 120 * i))
        vt.vector_type, vt.convert_from, vt.convert_to = 'VECTOR', 'OBJECT', 'WORLD'
        vt.inputs["Vector"].default_value = unit
        ln = _n(nt, "ShaderNodeVectorMath", f"{tag} axis {i} length", (x + 180, y - 200 - 120 * i), 'LENGTH')
        nt.links.new(vt.outputs["Vector"], ln.inputs[0])
        nt.links.new(ln.outputs["Value"], sc.inputs[i])
    mul = _n(nt, "ShaderNodeVectorMath", f"{tag} metres", (x + 540, y), 'MULTIPLY')
    nt.links.new(loc.outputs["Vector"], mul.inputs[0])
    nt.links.new(sc.outputs["Vector"], mul.inputs[1])
    if not world_z:
        return mul.outputs["Vector"]
    a = _n(nt, "ShaderNodeSeparateXYZ", f"{tag} split", (x + 720, y))
    w = _n(nt, "ShaderNodeSeparateXYZ", f"{tag} world split", (x + 720, y + 160))
    nt.links.new(mul.outputs["Vector"], a.inputs[0])
    nt.links.new(geo.outputs["Position"], w.inputs[0])
    c = _n(nt, "ShaderNodeCombineXYZ", f"{tag} metres, ground height", (x + 900, y))
    nt.links.new(a.outputs["X"], c.inputs["X"])
    nt.links.new(a.outputs["Y"], c.inputs["Y"])
    nt.links.new(w.outputs["Z"], c.inputs["Z"])
    return c.outputs["Vector"]


def _variant(nt, tag, coords, rand, salt, tile_u, tile_v, img, blend, x, y, flip=True, z_offset=True, fixed=None,
             quantize=None):
    """One box-projected look-up of the image at tile_u x tile_v metres, moved by a per-object random offset and,
    when flip, mirrored or turned 180 degrees per object. Only sign flips: directional patterns (planks, bricks,
    courses) stay level, and nothing is stretched. quantize = n: the sideways random offset moves in whole 1/n
    repeats only (a facade's bays stay on the building's corners)."""
    def frac(k, i):
        return _math(nt, f"{tag} rand {i}", 'FRACT', _math(nt, f"{tag} rand {i} x", 'MULTIPLY', rand, k,
                                                             (x - 400, y - 60 * i)), loc=(x - 220, y - 60 * i))

    def sign(k, i):
        if not flip:
            return 1.0
        b = _math(nt, f"{tag} flip {i}", 'GREATER_THAN', frac(k, i), 0.5, (x - 60, y - 60 * i))
        return _math(nt, f"{tag} sign {i}", 'MULTIPLY_ADD', b, -2.0, (x + 100, y - 60 * i), 1.0)

    scl = _n(nt, "ShaderNodeCombineXYZ", f"{tag} scale", (x + 260, y - 120))
    for i, (s, t) in enumerate(((sign(3.17 + salt, 0), tile_u), (sign(7.31 + salt, 1), tile_u), (1.0, tile_v))):
        if isinstance(s, float):
            scl.inputs[i].default_value = s / t
        else:
            nt.links.new(_math(nt, f"{tag} scale {i}", 'DIVIDE', s, t, (x + 260, y - 300 - 60 * i)), scl.inputs[i])
    off = _n(nt, "ShaderNodeCombineXYZ", f"{tag} offset", (x + 260, y + 120))
    for i, k in ((0, 31.7), (1, 57.3)):
        o = frac(k + salt, 2 + i)
        if quantize:
            o = _math(nt, f"{tag} whole bays {i}", 'SNAP', o, 1.0 / float(quantize), (x + 100, y + 200 + 60 * i))
        nt.links.new(o, off.inputs[i])
    if z_offset:
        nt.links.new(frac(83.9 + salt, 4), off.inputs[2])
    off_out = off.outputs["Vector"]
    if fixed:  # a fixed shift (in repeats) on top of the per-object one
        add = _n(nt, "ShaderNodeVectorMath", f"{tag} shift", (x + 260, y + 260), 'ADD')
        nt.links.new(off_out, add.inputs[0])
        add.inputs[1].default_value = fixed
        off_out = add.outputs["Vector"]
    mp = _n(nt, "ShaderNodeMapping", f"{tag} mapping", (x + 440, y))
    mp.vector_type = 'POINT'
    nt.links.new(coords, mp.inputs["Vector"])
    nt.links.new(off_out, mp.inputs["Location"])
    nt.links.new(scl.outputs["Vector"], mp.inputs["Scale"])
    mp.inputs["Scale"].default_value = (1 / tile_u, 1 / tile_u, 1 / tile_v)  # linked; kept readable (tile = 1/x)
    tex = _n(nt, "ShaderNodeTexImage", f"{tag} image", (x + 640, y))
    tex.image, tex.projection, tex.projection_blend, tex.extension = img, 'BOX', blend, 'REPEAT'
    nt.links.new(mp.outputs["Vector"], tex.inputs["Vector"])
    return tex, mp


def _noise(nt, tag, coords, scale, lo, hi, to_lo, to_hi, x, y, detail=2.0, smooth=True):
    """Low-frequency noise remapped to [to_lo, to_hi] (coords in metres; scale = 1 / feature size in metres)."""
    nz = _n(nt, "ShaderNodeTexNoise", f"{tag} noise", (x, y))
    nz.inputs["Scale"].default_value, nz.inputs["Detail"].default_value = scale, detail
    nt.links.new(coords, nz.inputs["Vector"])
    mr = _n(nt, "ShaderNodeMapRange", f"{tag} range", (x + 200, y))
    if smooth:
        mr.interpolation_type = 'SMOOTHSTEP'
    mr.inputs["From Min"].default_value, mr.inputs["From Max"].default_value = lo, hi
    mr.inputs["To Min"].default_value, mr.inputs["To Max"].default_value = to_lo, to_hi
    nt.links.new(nz.outputs["Factor"], mr.inputs["Value"])
    return mr.outputs["Result"]


def _surface_from_albedo(nt, tag, col, bsdf, tile, x, y, rough=(0.92, 0.42), bump_strength=0.3):
    """Roughness and a normal from the albedo alone: dark (worn, recessed) areas rougher, bright ones smoother;
    bump from luminance, its distance tied to the tile size so the relief reads the same at any scale."""
    bw = _n(nt, "ShaderNodeRGBToBW", f"{tag} luminance", (x, y))
    nt.links.new(col, bw.inputs["Color"])
    r = _n(nt, "ShaderNodeMapRange", f"{tag} roughness", (x + 200, y))
    r.inputs["To Min"].default_value, r.inputs["To Max"].default_value = rough  # inverted value
    nt.links.new(bw.outputs["Val"], r.inputs["Value"])
    bump = _n(nt, "ShaderNodeBump", f"{tag} bump", (x + 200, y - 260))
    bump.inputs["Strength"].default_value = bump_strength
    bump.inputs["Distance"].default_value = max(0.002, 0.01 * tile)
    nt.links.new(bw.outputs["Val"], bump.inputs["Height"])
    if bsdf:
        nt.links.new(r.outputs["Result"], bsdf.inputs["Roughness"])
        nt.links.new(bump.outputs["Normal"], bsdf.inputs["Normal"])
    return bw.outputs["Val"]


def _assign(mat, obs):
    for o in obs:
        if not o.material_slots:
            o.data.materials.append(mat)
        for slot in o.material_slots:  # faces in the other slots would keep their old material
            slot.material = mat


def _meshes(objects):
    obs = [o for o in (bpy.data.objects.get(n) for n in objects) if o is not None and o.type == 'MESH']
    if not obs:
        raise ValueError("a material needs a mesh: select one (or give place.target)")
    return obs


def _prop_driver(mat, node, prop, default, lo=None, hi=None):
    """The Value node follows the material's custom property (so looks.py, or a person in the material's Custom
    Properties, raises it without touching nodes). A plain 'average' driver: no Python, works with auto-run off."""
    if prop not in mat.keys():
        mat[prop] = float(default)
    try:
        ui = mat.id_properties_ui(prop)
        ui.update(min=lo if lo is not None else 0.0, soft_max=hi if hi is not None else 10.0)
    except Exception:
        pass
    node.outputs[0].default_value = float(mat[prop])
    fc = node.outputs[0].driver_add("default_value")
    d = fc.driver
    d.type = 'AVERAGE'
    v = d.variables.new()
    v.name, v.type = "p", 'SINGLE_PROP'
    v.targets[0].id_type = 'MATERIAL'
    v.targets[0].id = mat
    v.targets[0].data_path = f'["{prop}"]'
    return fc


LOWPASS = 16  # blocks per side of the derived low-frequency map
FLATTEN = 0.85  # how much of each repeat's own large-scale shading is evened out (it is what makes a grid show)


def _lowpass(img):
    """A tiny map derived from the albedo: its LOWPASS x LOWPASS block means in linear colour (packed, reused).
    Dividing a look-up by it evens out the blotches a generated texture has at the scale of one repeat, which is
    what makes a big surface read as a grid; the macro noise then adds variation that never repeats.
    Returns (image or None, mean linear rgb)."""
    name = f"IA Texture lowpass {img.name}"[:63]
    ex = bpy.data.images.get(name)
    if ex is not None and "ia_mean" in ex.keys():
        return ex, tuple(ex["ia_mean"])
    try:
        import numpy as np
        w, h = img.size[0], img.size[1]
        if w < LOWPASS or h < LOWPASS:
            return None, (0.5, 0.5, 0.5)
        px = np.empty(w * h * 4, np.float32)
        img.pixels.foreach_get(px)
        rgb = px.reshape(h, w, 4)[..., :3].astype(np.float64)
        if not img.is_float and img.colorspace_settings.name.lower().startswith("srgb"):
            rgb = np.where(rgb <= 0.04045, rgb / 12.92, ((rgb + 0.055) / 1.055) ** 2.4)
        blocks = np.array([[c.mean(axis=(0, 1)) for c in np.array_split(r, LOWPASS, axis=1)]
                           for r in np.array_split(rgb, LOWPASS, axis=0)])  # [LOWPASS rows (bottom first), cols, 3]
        blocks = np.maximum(blocks, 0.003)
        mean = tuple(float(v) for v in blocks.reshape(-1, 3).mean(0))
    except Exception:
        return None, (0.5, 0.5, 0.5)
    low = bpy.data.images.new(name, LOWPASS, LOWPASS, float_buffer=True)
    out = np.ones((LOWPASS, LOWPASS, 4), np.float32)
    out[..., :3] = blocks
    low.pixels.foreach_set(out.ravel())
    low.pack()
    low["ia_mean"] = list(mean)
    low["ia_source"] = img.name
    return low, mean


LAYER_DRIFT = 0.08  # the least a layer's noise lets it count (1 = no drift)
SEAM_SHARPNESS = 4.0  # weight = distance-to-edge ** this: higher = less ghosting between layers, harder handover


def _seam_weight(nt, tag, mp, nabs, x, y):
    """How far this look-up is from its own repeat edges, on the two axes the box projection uses for the face
    (the axis along the normal is pushed out of the minimum by adding |normal|): min(distance) ** SEAM_SHARPNESS."""
    fr = _n(nt, "ShaderNodeVectorMath", f"{tag} in repeat", (x, y), 'FRACTION')
    nt.links.new(mp.outputs["Vector"], fr.inputs[0])
    ce = _n(nt, "ShaderNodeVectorMath", f"{tag} from centre", (x + 160, y), 'SUBTRACT')
    nt.links.new(fr.outputs["Vector"], ce.inputs[0])
    ce.inputs[1].default_value = (0.5, 0.5, 0.5)
    ab = _n(nt, "ShaderNodeVectorMath", f"{tag} from centre abs", (x + 320, y), 'ABSOLUTE')
    nt.links.new(ce.outputs["Vector"], ab.inputs[0])
    to_edge = _n(nt, "ShaderNodeVectorMath", f"{tag} to edge", (x + 480, y), 'MULTIPLY_ADD')
    nt.links.new(ab.outputs["Vector"], to_edge.inputs[0])
    to_edge.inputs[1].default_value = (-1.0, -1.0, -1.0)
    to_edge.inputs[2].default_value = (0.5, 0.5, 0.5)
    face = _n(nt, "ShaderNodeVectorMath", f"{tag} face axes", (x + 640, y), 'ADD')
    nt.links.new(to_edge.outputs["Vector"], face.inputs[0])
    nt.links.new(nabs, face.inputs[1])
    sp = _n(nt, "ShaderNodeSeparateXYZ", f"{tag} axes", (x + 800, y))
    nt.links.new(face.outputs["Vector"], sp.inputs[0])
    m = _math(nt, f"{tag} nearest edge", 'MINIMUM', _math(nt, f"{tag} nearest edge xy", 'MINIMUM', sp.outputs[0],
                                                           sp.outputs[1], (x + 960, y)), sp.outputs[2], (x + 1120, y))
    return _math(nt, f"{tag} weight", 'POWER', m, SEAM_SHARPNESS, (x + 1280, y))


def _flatten(nt, tag, tex, mp, low, mean, x, y):
    """The look-up with its repeat-scale shading evened out (FLATTEN): colour / lowpass * mean, at the same place."""
    if low is None:
        return tex.outputs["Color"]
    lt = _n(nt, "ShaderNodeTexImage", f"{tag} lowpass", (x - 200, y - 200))
    lt.image, lt.projection, lt.projection_blend, lt.extension = low, 'BOX', tex.projection_blend, 'REPEAT'
    lt.interpolation = 'Linear'
    nt.links.new(mp.outputs["Vector"], lt.inputs["Vector"])
    div = _n(nt, "ShaderNodeVectorMath", f"{tag} flat", (x, y), 'DIVIDE')
    nt.links.new(tex.outputs["Color"], div.inputs[0])
    nt.links.new(lt.outputs["Color"], div.inputs[1])
    mul = _n(nt, "ShaderNodeVectorMath", f"{tag} flat mean", (x + 180, y), 'MULTIPLY')
    nt.links.new(div.outputs["Vector"], mul.inputs[0])
    mul.inputs[1].default_value = mean
    mix = _n(nt, "ShaderNodeMix", f"{tag} evened", (x + 360, y))
    mix.data_type = 'RGBA'
    _sock(mix.inputs, "Factor_Float").default_value = FLATTEN
    nt.links.new(tex.outputs["Color"], _sock(mix.inputs, "A_Color"))
    nt.links.new(mul.outputs["Vector"], _sock(mix.inputs, "B_Color"))
    return _sock(mix.outputs, "Result_Color")


# ---------------- material ----------------
def make_material(path, objects, tile=1.0, label=""):
    """Apply a tileable texture to the meshes as one material; tile = metres one repeat covers.
    Seamless at any size: box projection in each object's own metres (no UVs, the same real tile size on scaled
    or turned objects) with a per-object random offset and mirror/180-degree turn; three look-ups shifted 0, 1/2 and
    3/4 of a repeat, each weighted by how far the point is from its own repeat edges, so an edge seam never shows;
    each repeat's own large-scale shading evened out (a tiny derived low-pass map) and a slow macro drift added, so
    a big floor shows no grid. Roughness and bump come from the albedo. Re-running with the same file and tile
    rebuilds in place."""
    obs = _meshes(objects)
    tile = max(0.01, float(tile or 1.0))
    img = _image(path)
    a = _aspect(img)
    mat, nt = _reuse_material("texture", path, f"tile={tile:g}",
                              f"ImagineArt {label or os.path.splitext(os.path.basename(path))[0]}")
    bsdf = _bsdf(nt)
    t = "IA Texture"
    co = _metric_coords(nt, f"{t} coords", -2600, 300)
    info = _n(nt, "ShaderNodeObjectInfo", f"{t} object", (-2600, 700))
    rnd = info.outputs["Random"]
    low, mean = _lowpass(img)
    nrm = _n(nt, "ShaderNodeTexCoord", f"{t} object normal", (-2600, -900))
    nabs = _n(nt, "ShaderNodeVectorMath", f"{t} normal axes", (-2400, -900), 'ABSOLUTE')
    nt.links.new(nrm.outputs["Normal"], nabs.inputs[0])
    per_tile = _n(nt, "ShaderNodeVectorMath", f"{t} in tiles", (-1100, -2000), 'SCALE')
    nt.links.new(co, per_tile.inputs[0])
    per_tile.inputs["Scale"].default_value = 1.0 / tile
    layers = []
    for i, (name, shift) in enumerate((("A", 0.0), ("B", 0.5), ("C", 0.75))):
        y0 = 1400 - 900 * i
        tx, mp = _variant(nt, f"{t} {name}", co, rnd, 0.0, tile, tile / a, img, 0.2, -1900, y0, fixed=(shift,) * 3)
        c = _flatten(nt, f"{t} {name}", tx, mp, low, mean, -1100, y0)
        w = _seam_weight(nt, f"{t} {name}", mp, nabs.outputs["Vector"], -1100, y0 - 450)
        # which layer leads also drifts with soft noise (a different field per layer), so neighbouring repeats
        # never show the same mix: the result does not repeat even though each look-up does
        ofs = _n(nt, "ShaderNodeVectorMath", f"{t} {name} drift field", (-500, y0 - 600), 'ADD')
        nt.links.new(per_tile.outputs["Vector"], ofs.inputs[0])
        ofs.inputs[1].default_value = (17.3 * (i + 1), 41.9 * (i + 1), 7.7 * (i + 1))
        lead = _noise(nt, f"{t} {name} lead", ofs.outputs["Vector"], 0.7, 0.35, 0.65, LAYER_DRIFT, 1.0, -350,
                      y0 - 600, detail=1.0)
        layers.append((c, _math(nt, f"{t} {name} led weight", 'MULTIPLY', w, lead, (-150, y0 - 450))))
    col_sum = w_sum = None
    for i, (c, w) in enumerate(layers):
        sc = _n(nt, "ShaderNodeVectorMath", f"{t} weighted {i}", (-500, 900 - 300 * i), 'SCALE')
        nt.links.new(c, sc.inputs[0])
        nt.links.new(w, sc.inputs["Scale"])
        if col_sum is None:
            col_sum, w_sum = sc.outputs["Vector"], w
        else:
            ad = _n(nt, "ShaderNodeVectorMath", f"{t} sum {i}", (-350, 900 - 300 * i), 'ADD')
            nt.links.new(col_sum, ad.inputs[0])
            nt.links.new(sc.outputs["Vector"], ad.inputs[1])
            col_sum = ad.outputs["Vector"]
            w_sum = _math(nt, f"{t} weight sum {i}", 'ADD', w_sum, w, (-350, 600 - 300 * i))
    inv = _math(nt, f"{t} weight norm", 'DIVIDE', 1.0, _math(nt, f"{t} weight floor", 'MAXIMUM', w_sum, 1e-6,
                                                                 (-350, -300)), (-200, -300))
    mixed = _n(nt, "ShaderNodeVectorMath", f"{t} mix", (-200, 300), 'SCALE')
    nt.links.new(col_sum, mixed.inputs[0])
    nt.links.new(inv, mixed.inputs["Scale"])
    # macro drift: brightness 0.88..1.08 and a touch of saturation over ~8 tiles
    macro = _noise(nt, f"{t} macro", per_tile.outputs["Vector"], 0.12, 0.3, 0.7, 0.88, 1.08, -900, -800)
    hsv = _n(nt, "ShaderNodeHueSaturation", f"{t} macro tint", (-300, 300))
    hsv.inputs["Hue"].default_value = 0.5
    nt.links.new(macro, hsv.inputs["Value"])
    sat = _math(nt, f"{t} macro saturation", 'MULTIPLY_ADD', macro, 0.5, (-300, 0), 0.5)
    nt.links.new(sat, hsv.inputs["Saturation"])
    nt.links.new(mixed.outputs["Vector"], hsv.inputs["Color"])
    col = hsv.outputs["Color"]
    _surface_from_albedo(nt, t, col, bsdf, tile, -300, -300)
    if bsdf:
        nt.links.new(col, bsdf.inputs["Base Color"])
    _assign(mat, obs)
    return {"did": "material", "material": mat.name, "objects": [o.name for o in obs], "tile_m": tile}


# ---------------- facade ----------------
FACADE_TILE = 12.0  # metres one facade repeat covers by default: the prompt asks for 4 storeys x 4 bays (3 m each)


def make_facade(path, objects, tile=None, label="", windows=None, glow=None, lit=None, align=None):
    """A generated facade on building meshes: box projection in the building's own metres with floors measured
    from the ground (place.tile = metres one repeat spans across; its height follows the image's aspect), a
    per-building sideways offset and tint, roughness/bump from the albedo, and lit windows: emission from the
    texture's own bright, warm pixels times the material property ia_window_glow (0 by day; looks.py raises it at
    night). windows = [bays, storeys] per repeat switches whole windows on and off at random (ia_window_lit = the
    share that is lit). align = {bays, storeys, phase: [u, v]} (from facade_grid): the per-building sideways offset
    moves in whole bays and the repeat is shifted so a pier sits on each object's own corner (x = y = 0 in object
    space) and a floor line on the ground (z = 0), so a building whose walls are whole bays long shows whole windows
    on every side. Re-running with the same file and tile rebuilds in place."""
    obs = _meshes(objects)
    tile = max(0.5, float(tile or FACADE_TILE))
    img = _image(path)
    a = _aspect(img)
    key = f"tile={tile:g};windows={windows}"
    if align:
        bays, storeys = int(align["bays"]), int(align["storeys"])
        pu, pv = (list(align.get("phase") or (0.0, 0.0)) + [0.0, 0.0])[:2]
        key += f";align={bays}x{storeys}@{pu:.3f},{pv:.3f}"
    mat, nt = _reuse_material("facade", path, key,
                              f"IA Facade {label or os.path.splitext(os.path.basename(path))[0]}")
    mat["ia_facade"] = True
    if align:
        mat["ia_bay_m"], mat["ia_storey_m"] = tile / bays, tile / a / storeys
    bsdf = _bsdf(nt)
    t = "IA Facade"
    co = _metric_coords(nt, f"{t} coords", -2600, 300, world_z=True)
    info = _n(nt, "ShaderNodeObjectInfo", f"{t} object", (-2600, 700))
    rnd = info.outputs["Random"]
    tex, mp = _variant(nt, t, co, rnd, 0.0, tile, tile / a, img, 0.04, -1600, 400, flip=False, z_offset=False,
                       fixed=(pu, pu, pv) if align else None, quantize=bays if align else None)
    if align:  # box projection mirrors u on the -X / -Y faces; negate it there first so piers hit every corner
        on = _n(nt, "ShaderNodeTexCoord", f"{t} object normal", (-1600, 900))
        sp = _n(nt, "ShaderNodeSeparateXYZ", f"{t} normal split", (-1400, 900))
        nt.links.new(on.outputs["Normal"], sp.inputs[0])
        sg = _n(nt, "ShaderNodeCombineXYZ", f"{t} face sign", (-1000, 900))
        for i, axis in ((0, 1), (1, 0)):  # u of a Y face is x; u of an X face is y
            ge = _math(nt, f"{t} face sign {i} test", 'GREATER_THAN', sp.outputs[axis], -1e-4, (-1200, 980 - 80 * i))
            nt.links.new(_math(nt, f"{t} face sign {i}", 'MULTIPLY_ADD', ge, 2.0, (-1100, 980 - 80 * i), -1.0),
                         sg.inputs[i])
        sg.inputs[2].default_value = 1.0
        un = _n(nt, "ShaderNodeVectorMath", f"{t} unmirrored", (-1000, 600), 'MULTIPLY')
        nt.links.new(mp.outputs["Vector"], un.inputs[0])
        nt.links.new(sg.outputs["Vector"], un.inputs[1])
        nt.links.new(un.outputs["Vector"], tex.inputs["Vector"])
    # per-building tint: value 0.9..1.08, hue +-0.012, and a slow drift across big walls
    hue = _math(nt, f"{t} hue", 'MULTIPLY_ADD', rnd, 0.024, (-700, 700), 0.488)
    per_tile = _n(nt, "ShaderNodeVectorMath", f"{t} in tiles", (-1100, -500), 'SCALE')
    nt.links.new(co, per_tile.inputs[0])
    per_tile.inputs["Scale"].default_value = 1.0 / tile
    drift = _noise(nt, f"{t} macro", per_tile.outputs["Vector"], 0.25, 0.3, 0.7, 0.93, 1.05, -900, -500)
    val = _math(nt, f"{t} value", 'MULTIPLY', _math(nt, f"{t} building value", 'MULTIPLY_ADD', rnd, 0.18,
                                                     (-700, 500), 0.9), drift, (-500, 500))
    hsv = _n(nt, "ShaderNodeHueSaturation", f"{t} tint", (-300, 300))
    nt.links.new(hue, hsv.inputs["Hue"])
    nt.links.new(val, hsv.inputs["Value"])
    nt.links.new(tex.outputs["Color"], hsv.inputs["Color"])
    col = hsv.outputs["Color"]
    _surface_from_albedo(nt, t, col, bsdf, tile * 0.5, -300, -300, rough=(0.9, 0.3), bump_strength=0.25)
    # ---- lit windows: the texture's own bright, warm pixels ----
    # score = brightest channel x warmth boost (warm interiors count fully, cool white ones less); where it starts
    # to glow is read from this texture's own pixels (its top few per cent, never below an absolute floor), so a
    # brick wall that is as bright as its windows does not light up wholesale
    raw = tex.outputs["Color"]
    lo, hi = _window_thresholds(img)
    sep = _n(nt, "ShaderNodeSeparateColor", f"{t} window rgb", (-1000, -1350))
    nt.links.new(raw, sep.inputs["Color"])
    # luminance x (a floor + warm-and-amber): a lit pane is bright AND amber (green well above blue); red brick is
    # warm but has little green, so it no longer reads as a lit window (2026-12-18: whole brick walls glowed)
    bw = _n(nt, "ShaderNodeRGBToBW", f"{t} window luminance", (-800, -1100))
    nt.links.new(raw, bw.inputs[0])
    vmax = bw.outputs[0]
    warm = _math(nt, f"{t} window warmth", 'SUBTRACT', sep.outputs[0], sep.outputs[2], (-800, -1350))
    wr0 = _n(nt, "ShaderNodeMapRange", f"{t} window warm span", (-650, -1350))
    wr0.inputs["From Min"].default_value, wr0.inputs["From Max"].default_value = 0.0, WARM_SPAN
    nt.links.new(warm, wr0.inputs["Value"])
    gr = _math(nt, f"{t} window amber", 'DIVIDE', sep.outputs[1],
               _math(nt, f"{t} window red floor", 'MAXIMUM', sep.outputs[0], 1e-4, (-900, -1500)), (-800, -1500))
    gm = _n(nt, "ShaderNodeMapRange", f"{t} window amber span", (-650, -1500))
    gm.inputs["From Min"].default_value, gm.inputs["From Max"].default_value = AMBER[0], AMBER[1]
    nt.links.new(gr, gm.inputs["Value"])
    wg = _math(nt, f"{t} window warm amber", 'MULTIPLY', wr0.outputs["Result"], gm.outputs["Result"], (-500, -1400))
    wr = _n(nt, "ShaderNodeMapRange", f"{t} window warm", (-400, -1400))
    wr.inputs["From Min"].default_value, wr.inputs["From Max"].default_value = 0.0, 1.0
    wr.inputs["To Min"].default_value, wr.inputs["To Max"].default_value = COOL_WEIGHT, 1.0
    nt.links.new(wg, wr.inputs["Value"])
    score = _math(nt, f"{t} window score", 'MULTIPLY', vmax, wr.outputs["Result"], (-500, -1100))
    br = _n(nt, "ShaderNodeMapRange", f"{t} window mask", (-350, -1100))
    br.interpolation_type = 'SMOOTHSTEP'
    br.inputs["From Min"].default_value, br.inputs["From Max"].default_value = lo, hi
    nt.links.new(score, br.inputs["Value"])
    mask = br.outputs["Result"]
    if windows:
        bays, storeys = (list(windows) + [windows[0]])[:2] if isinstance(windows, (list, tuple)) else (windows, windows)
        cells = _n(nt, "ShaderNodeVectorMath", f"{t} window cells", (-1000, -1650), 'MULTIPLY')
        cells.inputs[1].default_value = (float(bays), float(bays), float(storeys))
        if align:  # cells bounded by the piers and floor lines, not by the image's edges
            sh = _n(nt, "ShaderNodeVectorMath", f"{t} window cells from piers", (-1200, -1650), 'SUBTRACT')
            nt.links.new(mp.outputs["Vector"], sh.inputs[0])
            sh.inputs[1].default_value = (pu, pu, pv)
            nt.links.new(sh.outputs["Vector"], cells.inputs[0])
        else:
            nt.links.new(mp.outputs["Vector"], cells.inputs[0])
        fl = _n(nt, "ShaderNodeVectorMath", f"{t} window cell id", (-800, -1650), 'FLOOR')
        nt.links.new(cells.outputs["Vector"], fl.inputs[0])
        wn = _n(nt, "ShaderNodeTexWhiteNoise", f"{t} window dice", (-600, -1650))
        wn.noise_dimensions = '3D'
        nt.links.new(fl.outputs["Vector"], wn.inputs["Vector"])
        litv = _n(nt, "ShaderNodeValue", f"{t} lit share", (-600, -1850))
        _prop_driver(mat, litv, "ia_window_lit", 0.7 if lit is None else lit, 0.0, 1.0)
        on = _math(nt, f"{t} window on", 'LESS_THAN', wn.outputs["Value"], litv.outputs[0], (-400, -1650))
        mask = _math(nt, f"{t} window mask lit", 'MULTIPLY', mask, on, (-200, -1300))
    else:  # no grid given: a slow variation so not every window is equally bright
        vary = _noise(nt, f"{t} window vary", per_tile.outputs["Vector"], 3.0, 0.35, 0.65, 0.35, 1.0, -800, -1650,
                      detail=0.0)
        mask = _math(nt, f"{t} window mask lit", 'MULTIPLY', mask, vary, (-200, -1300))
    gv = _n(nt, "ShaderNodeValue", f"{t} glow", (-200, -1550))
    _prop_driver(mat, gv, "ia_window_glow", 0.0 if glow is None else glow, 0.0, 20.0)
    if glow is not None:
        mat["ia_window_glow"] = float(glow)
    strength = _math(nt, f"{t} window strength", 'MULTIPLY', mask, gv.outputs[0], (0, -1300))
    tint = _n(nt, "ShaderNodeMix", f"{t} window colour", (0, -1000))
    tint.data_type = 'RGBA'
    _sock(tint.inputs, "Factor_Float").default_value = 0.35
    nt.links.new(raw, _sock(tint.inputs, "A_Color"))
    _sock(tint.inputs, "B_Color").default_value = (1.0, 0.62, 0.32, 1.0)  # ~3000 K tungsten
    if bsdf:
        nt.links.new(col, bsdf.inputs["Base Color"])
        nt.links.new(_sock(tint.outputs, "Result_Color"), bsdf.inputs["Emission Color"])
        nt.links.new(strength, bsdf.inputs["Emission Strength"])
    _assign(mat, obs)
    return {"did": "facade", "material": mat.name, "objects": [o.name for o in obs], "tile_m": tile,
            "window_score": [lo, hi],
            "storey_band_m": round(tile / a, 2), "windows": list(windows) if isinstance(windows, (list, tuple)) else windows,
            "glow_property": "ia_window_glow", "glow": float(mat["ia_window_glow"]),
            **({"bay_m": round(tile / bays, 3), "storey_m": round(tile / a / storeys, 3)} if align else {})}


WARM_SPAN, COOL_WEIGHT = 0.3, 0.25  # (R - B) for full warmth; how much a neutral or cool pixel counts
AMBER = (0.25, 0.7)  # G / R: red brick ~0.15, an amber or yellow lit pane 0.45-0.8
WINDOW_SHARE = (0.85, 0.96)  # glow starts at this score percentile and is full at the second
WINDOW_FLOOR = 0.22  # never glow below this score (linear luminance x warmth), so walls stay dark


def _window_thresholds(img):
    """(lo, hi) of the window score for this texture, from its own pixels (see make_facade)."""
    try:
        import numpy as np
        w, h = img.size[0], img.size[1]
        px = np.empty(w * h * 4, np.float32)
        img.pixels.foreach_get(px)
        rgb = px.reshape(-1, 4)[::3, :3].astype(np.float64)
        if not img.is_float and img.colorspace_settings.name.lower().startswith("srgb"):
            rgb = np.where(rgb <= 0.04045, rgb / 12.92, ((rgb + 0.055) / 1.055) ** 2.4)
        warm = np.clip((rgb[:, 0] - rgb[:, 2]) / WARM_SPAN, 0, 1)
        amber = np.clip((rgb[:, 1] / np.maximum(rgb[:, 0], 1e-4) - AMBER[0]) / (AMBER[1] - AMBER[0]), 0, 1)
        score = (rgb @ np.array([0.2126, 0.7152, 0.0722])) * (COOL_WEIGHT + (1 - COOL_WEIGHT) * warm * amber)
        lo, hi = (float(np.percentile(score, q * 100)) for q in WINDOW_SHARE)
        lo = min(lo, hi * 0.85)  # windows that are one flat colour still get a soft ramp
    except Exception:
        lo, hi = 0.3, 0.6
    lo = max(WINDOW_FLOOR, lo)
    return round(lo, 4), round(max(hi, lo + 0.05), 4)


def set_window_glow(mat, value, lit=None):
    """For looks.py: raise or lower a facade's lit windows (0 = off) without touching its nodes."""
    mat["ia_window_glow"] = float(value)
    if lit is not None and "ia_window_lit" in mat.keys():
        mat["ia_window_lit"] = float(lit)
    mat.update_tag()
    if mat.node_tree:
        mat.node_tree.update_tag()
    return float(value)


# ---------------- backdrop ----------------
def make_backdrop(path, camera=None, distance=None, label=""):
    sc = bpy.context.scene
    cam = bpy.data.objects.get(camera) if camera else sc.camera
    if cam is None or cam.type != 'CAMERA':
        raise ValueError("a backdrop needs a camera: add one or name it (place.target)")
    img = _image(path)
    ia = _aspect(img)
    d = float(distance or 40.0)
    d = min(d, cam.data.clip_end * 0.9)
    r = sc.render
    ar = (r.resolution_x * r.pixel_aspect_x) / max(1, r.resolution_y * r.pixel_aspect_y)
    if cam.data.type == 'ORTHO':
        span = cam.data.ortho_scale
    else:
        span = 2 * d * math.tan(cam.data.angle / 2)
    fw, fh = (span, span / ar) if ar >= 1 else (span * ar, span)
    w = max(fw, fh * ia) * 1.05  # cover the frame, a little bleed
    h = w / ia
    ob = _quad(f"ImagineArt backdrop {label}".strip()[:63], w, h, plane="XY", bottom=False)
    ob.parent = cam
    ob.location = (0, 0, -d)
    ob.visible_shadow = False
    mat, nt = _new_material(f"ImagineArt backdrop {label}".strip())
    out = next(n for n in nt.nodes if n.type == 'OUTPUT_MATERIAL')
    for n in [n for n in nt.nodes if n.type == 'BSDF_PRINCIPLED']:
        nt.nodes.remove(n)
    tex = nt.nodes.new("ShaderNodeTexImage")
    tex.image, tex.location, tex.extension = img, (-500, 0), 'EXTEND'
    em = nt.nodes.new("ShaderNodeEmission")
    em.location = (-200, 0)
    nt.links.new(tex.outputs["Color"], em.inputs["Color"])
    nt.links.new(em.outputs["Emission"], out.inputs["Surface"])
    ob.data.materials.append(mat)
    return {"did": "backdrop", "object": ob.name, "camera": cam.name, "distance_m": round(d, 2),
            "size_m": [round(w, 2), round(h, 2)]}


# ---------------- cutout ----------------
def make_cutout(path, height=1.7, location=None, face_camera=True, label=""):
    img = _image(path)
    h = max(0.01, float(height or 1.7))
    ob = _quad(f"ImagineArt cutout {label}".strip()[:63], h * _aspect(img), h, plane="XZ")
    sc = bpy.context.scene
    ob.location = Vector(location) if location is not None else sc.cursor.location.copy()
    mat, nt = _new_material(f"ImagineArt cutout {label}".strip())
    bsdf = _bsdf(nt)
    tex = nt.nodes.new("ShaderNodeTexImage")
    tex.image, tex.location, tex.extension = img, (-500, 100), 'CLIP'
    if bsdf:
        nt.links.new(tex.outputs["Color"], bsdf.inputs["Base Color"])
        nt.links.new(tex.outputs["Alpha"], bsdf.inputs["Alpha"])
        bsdf.inputs["Roughness"].default_value = 0.8
    _transparent(mat)
    ob.data.materials.append(mat)
    if face_camera and sc.camera:
        c = ob.constraints.new('LOCKED_TRACK')
        c.target, c.track_axis, c.lock_axis = sc.camera, 'TRACK_NEGATIVE_Y', 'LOCK_Z'
    return {"did": "cutout", "object": ob.name, "height_m": h, "location": [round(x, 3) for x in ob.location],
            "faces_camera": bool(face_camera and sc.camera), "has_alpha": img.alpha_mode != 'NONE' and img.depth in (32, 64, 128)}


# ---------------- cutout video ----------------
KEY = (0.04, 0.16)  # green excess (G - max(R, B), linear) where the key starts and where it is fully transparent


def _subject_rows(img, lo, hi):
    """Rows (0 = bottom, fractions) the keyed subject spans in the movie's first frame, or None when the frame
    cannot be read or nearly nothing is left after the key."""
    try:
        import numpy as np
        w, h = img.size[0], img.size[1]
        if not w or not h:
            return None
        px = np.empty(w * h * 4, np.float32)
        img.pixels.foreach_get(px)
        px = px.reshape(h, w, 4)
        spill = px[..., 1] - np.maximum(px[..., 0], px[..., 2])
        keep = (spill < (lo + hi) / 2) & (px[..., 3] > 0.5)
        rows = np.where(keep.mean(axis=1) > 0.004)[0]
        if len(rows) < h * 0.15:
            return None
        return rows.min() / h, (rows.max() + 1) / h
    except Exception:
        return None


def _sequence(img, path):
    """A numbered still (walk_0001.png) with numbered siblings plays as an image sequence: returns its length
    (1 for a lone still)."""
    import re
    d, f = os.path.split(path)
    m = re.match(r"^(.*?)(\d+)(\.[^.]+)$", f)
    if not m:
        return 1
    pat = re.compile(re.escape(m.group(1)) + r"\d{" + str(len(m.group(2))) + r"}" + re.escape(m.group(3)) + "$")
    n = len([x for x in os.listdir(d or ".") if pat.match(x)])
    if n > 1:
        img.source = 'SEQUENCE'
    return max(1, n)


def _remove_object(name):
    ob = bpy.data.objects.get(name)
    if ob is None:
        return
    me, mats = ob.data, [s.material for s in ob.material_slots if s.material]
    bpy.data.objects.remove(ob)
    if me is not None and me.users == 0:
        bpy.data.meshes.remove(me)
    for m in mats:
        if m.users == 0:
            bpy.data.materials.remove(m)


def make_cutout_video(path, height=1.7, location=None, face_camera=True, label="", name=None, frame_start=None,
                      offset=0, key=None, fit=True):
    """A green-screen video (a movie file or the first frame of an image sequence) on an upright card: chroma key
    in the material (green removed with a soft edge, green spill pulled out of the subject), playing in a loop
    from frame_start (offset shifts it, e.g. to desync copies in a crowd), height = the subject's height in metres
    (measured on the first frame when fit; otherwise the card's), feet on location, turning to face the camera
    around Z. Re-running with the same name replaces the card."""
    img = _image(path)
    h = max(0.01, float(height or 1.7))
    lo, hi = (list(key) + list(KEY))[:2] if key else KEY
    base = name or f"IA Cutout video {label or os.path.splitext(os.path.basename(path))[0]}"
    base = base[:63]
    _remove_object(base)
    sc = bpy.context.scene
    span = _subject_rows(img, lo, hi) if fit else None
    sub = (span[1] - span[0]) if span else 1.0
    card_h = h / max(0.15, sub)
    ob = _quad(base, card_h * _aspect(img), card_h, plane="XZ")
    if span:  # feet (the subject's lowest keyed row) on the ground point
        me = ob.data
        for v in me.vertices:
            v.co.z -= span[0] * card_h
        me.update()
    ob.location = Vector(location) if location is not None else sc.cursor.location.copy()
    ob["ia_kit"], ob["ia_source"] = "cutout_video", os.path.abspath(path)
    mat, nt = _new_material(base)
    mat["ia_kit"], mat["ia_source"] = "cutout_video", os.path.abspath(path)
    bsdf = _bsdf(nt)
    t = "IA Cutout video"
    tex = _n(nt, "ShaderNodeTexImage", f"{t} image", (-1200, 100))
    tex.image, tex.extension = img, 'CLIP'
    frames = _sequence(img, path) if img.source in ('FILE', 'SEQUENCE') else int(getattr(img, "frame_duration", 0) or 0)
    iu = tex.image_user
    if frames > 1:
        iu.frame_duration = frames
        iu.frame_start = int(sc.frame_start if frame_start is None else frame_start)
        iu.frame_offset = int(offset or 0)
        iu.use_cyclic = True
        iu.use_auto_refresh = True
    sep = _n(nt, "ShaderNodeSeparateColor", f"{t} rgb", (-950, 100))
    nt.links.new(tex.outputs["Color"], sep.inputs["Color"])
    rb = _math(nt, f"{t} red or blue", 'MAXIMUM', sep.outputs[0], sep.outputs[2], (-750, -100))
    spill = _math(nt, f"{t} green excess", 'SUBTRACT', sep.outputs[1], rb, (-550, -100))
    km = _n(nt, "ShaderNodeMapRange", f"{t} key", (-350, -100))
    km.interpolation_type = 'SMOOTHSTEP'  # the soft edge
    km.inputs["From Min"].default_value, km.inputs["From Max"].default_value = float(lo), float(hi)
    km.inputs["To Min"].default_value, km.inputs["To Max"].default_value = 1.0, 0.0
    nt.links.new(spill, km.inputs["Value"])
    alpha = _math(nt, f"{t} alpha", 'MULTIPLY', km.outputs["Result"], tex.outputs["Alpha"], (-150, -100))
    g = _math(nt, f"{t} despill", 'MINIMUM', sep.outputs[1], rb, (-550, 200))  # green no higher than red/blue
    comb = _n(nt, "ShaderNodeCombineColor", f"{t} despilled", (-350, 200))
    nt.links.new(sep.outputs[0], comb.inputs[0])
    nt.links.new(g, comb.inputs[1])
    nt.links.new(sep.outputs[2], comb.inputs[2])
    if bsdf:
        nt.links.new(comb.outputs["Color"], bsdf.inputs["Base Color"])
        nt.links.new(alpha, bsdf.inputs["Alpha"])
        bsdf.inputs["Roughness"].default_value = 0.8
    _transparent(mat)
    ob.data.materials.append(mat)
    if face_camera and sc.camera:
        c = ob.constraints.new('LOCKED_TRACK')
        c.target, c.track_axis, c.lock_axis = sc.camera, 'TRACK_NEGATIVE_Y', 'LOCK_Z'
    fps = None
    try:
        fps = round(float(img.fps), 3) if getattr(img, "fps", 0) else None
    except Exception:
        pass
    return {"did": "cutout_video", "object": ob.name, "material": mat.name, "height_m": h,
            "card_m": [round(float(card_h * _aspect(img)), 3), round(float(card_h), 3)], "fitted": bool(span),
            "location": [round(x, 3) for x in ob.location], "frames": frames, "loops": frames > 1,
            "frame_start": iu.frame_start if frames > 1 else None, "video_fps": fps, "scene_fps": sc.render.fps,
            "faces_camera": bool(face_camera and sc.camera), "key": [lo, hi]}


# ---------------- sound ----------------
def add_sound(path, frame=None, label=""):
    sc = bpy.context.scene
    ed = sc.sequence_editor_create()
    strips = ed.strips if hasattr(ed, "strips") else ed.sequences  # B-21
    fr = int(sc.frame_current if frame is None else frame)
    top = max([s.channel for s in strips] + [0])
    st = strips.new_sound((label or os.path.splitext(os.path.basename(path))[0])[:60], path, min(128, top + 1), fr)
    paths.relink_strip(st)
    a, b = st.frame_final_start, st.frame_final_end
    for ch in range(1, st.channel):  # the lowest channel that is free over the strip's length
        if not any(s.channel == ch and s != st and s.frame_final_start < b and s.frame_final_end > a for s in strips):
            st.channel = ch
            break
    return {"did": "sound", "strip": st.name, "channel": st.channel, "frame": int(st.frame_final_start),
            "frames": int(b - a)}


def build(mode, path, place=None, label=""):
    """One entry for jobs and the gallery: place = {targets?|target?, tile?, windows?, glow?, lit?, camera?,
    distance?, height?, location?, face_camera?, frame?, name?, frame_start?, offset?, key?, fit?}."""
    p = place or {}
    if mode in ("material", "facade"):
        targets = p.get("targets") or ([p["target"]] if p.get("target") else [o.name for o in bpy.context.selected_objects])
        if mode == "facade":
            return make_facade(path, targets, p.get("tile"), label, p.get("windows"), p.get("glow"), p.get("lit"))
        return make_material(path, targets, p.get("tile") or 1.0, label)
    if mode == "backdrop":
        return make_backdrop(path, p.get("camera") or p.get("target"), p.get("distance"), label)
    if mode == "cutout":
        return make_cutout(path, p.get("height") or 1.7, p.get("location"), p.get("face_camera", True), label)
    if mode == "cutout_video":
        return make_cutout_video(path, p.get("height") or 1.7, p.get("location"), p.get("face_camera", True), label,
                                 p.get("name"), p.get("frame_start"), p.get("offset") or 0, p.get("key"),
                                 p.get("fit", True))
    if mode == "sound":
        return add_sound(path, p.get("frame"), label)
    raise ValueError(f"unknown scene piece {mode}")


# ---------------- facade grid (bays, storeys, where the piers and floor lines are) ----------------
def _period(prof, lo, hi):
    """Repeats per image of a 1-D profile: the strongest FFT bin in [lo, hi]. The profile is how much each row (or
    column) varies across, so brick courses and stone joints (high frequencies, outside the range) do not count."""
    import numpy as np
    p = np.asarray(prof, np.float64)
    p = p - p.mean()
    f = np.abs(np.fft.rfft(p)) ** 2
    hi = min(hi, len(f) - 1)
    if hi < lo or f[lo:hi + 1].max() <= 0:
        return None
    return int(lo + int(np.argmax(f[lo:hi + 1])))


def _phase(prof, k):
    """Where, as a fraction of the image, the quietest band of a k-periodic profile is (its centre)."""
    import numpy as np
    n = len(prof)
    per = n / float(k)
    bins = max(4, int(round(per)))
    acc = np.zeros(bins)
    cnt = np.zeros(bins)
    for i, v in enumerate(prof):
        b = int((i % per) / per * bins) % bins
        acc[b] += v
        cnt[b] += 1
    folded = acc / np.maximum(cnt, 1)
    sm = np.convolve(np.concatenate([folded, folded, folded]), np.ones(3) / 3, "same")[bins:2 * bins]
    return float((int(np.argmin(sm)) + 0.5) / bins * per / n)


def facade_grid(path):
    """Read a generated facade's rhythm from its pixels: {bays, storeys} per repeat and phase [u, v] (fractions of
    the image) of a pier's centre and of a floor line (the quiet band between window rows), so code can size walls
    in whole bays and put floors on the ground. Rows through windows vary a lot across; piers and spandrels do not.
    Returns None when the image has no clear grid."""
    try:
        import numpy as np
        img = _image(path)
        w, h = img.size[0], img.size[1]
        if w < 32 or h < 32:
            return None
        px = np.empty(w * h * 4, np.float32)
        img.pixels.foreach_get(px)
        L = px.reshape(h, w, 4)[..., :3].mean(2).astype(np.float64)  # rows bottom first
        s = max(1, max(w, h) // 512)
        L = L[:h // s * s, :w // s * s].reshape(h // s, s, w // s, s).mean((1, 3))
        rows, cols = L.std(1), L.std(0)  # variation across each row / down each column
        ky = _period(rows, 2, 16)  # storeys per image
        kx = _period(cols, 2, 32)  # bays per image
        if not kx or not ky:
            return None
        return {"bays": kx, "storeys": ky, "phase": [round(_phase(cols, kx), 4), round(_phase(rows, ky), 4)],
                "aspect": round(w / h, 4)}
    except Exception:
        return None


# ---------------- weathering ----------------
WEATHER = "IA Weather"
WEATHER_EFFECTS = ("dirt", "edges", "wet", "streaks", "kerb")
WEATHER_DEFAULTS = {"dirt": 0.5, "edges": 0.5, "wet": 0.3, "streaks": 0.5, "kerb": 0.5}
GRIME = (0.30, 0.27, 0.23, 1.0)  # multiplied in where dirt gathers (a warm dark grey, not black)


def _weather_targets(target):
    """Materials from material names/datablocks or objects (an instancer's collection counts too)."""
    items = target if isinstance(target, (list, tuple, set)) else [target]
    mats, missing = [], []

    def add(m):
        if m is not None and m not in mats:
            mats.append(m)

    def from_obj(o):
        if o.type == 'MESH':
            for sl in o.material_slots:
                add(sl.material)
        if o.instance_type == 'COLLECTION' and o.instance_collection:
            for x in o.instance_collection.all_objects:
                from_obj(x)
    for it in items:
        if isinstance(it, bpy.types.Material):
            add(it)
        elif isinstance(it, bpy.types.Object):
            from_obj(it)
        elif isinstance(it, str):
            if bpy.data.materials.get(it) is not None:
                add(bpy.data.materials[it])
            elif bpy.data.objects.get(it) is not None:
                from_obj(bpy.data.objects[it])
            else:
                missing.append(it)
    if missing:
        import difflib
        pool = [m.name for m in bpy.data.materials] + [o.name for o in bpy.data.objects]
        near = [n for x in missing for n in difflib.get_close_matches(x, pool, n=2)]
        raise KeyError(f"no material or object named {missing}" + (f" (did you mean {near}?)" if near else ""))
    return mats


def _weather_remove(mat):
    """Take this material's weathering out: its consumers go back to the original sources. True if there was any."""
    nt = mat.node_tree
    if nt is None:
        return False
    import json
    rec = json.loads(mat.get("ia_weather_src", "{}"))
    ours = [n for n in nt.nodes if n.name.startswith(WEATHER)]
    for ch, src in rec.items():
        out = nt.nodes.get(f"{WEATHER} out {ch}")
        fn = nt.nodes.get(src[0]) if src else None
        fs = _sock(fn.outputs, src[1]) if fn is not None else None
        if out is not None:
            for lk in list(out.outputs[0].links):
                ts = lk.to_socket
                if lk.to_node.name.startswith(WEATHER):
                    continue
                nt.links.remove(lk)
                if fs is not None:
                    nt.links.new(fs, ts)
        # looks.py remembers what fed the sockets it spliced: point those records past us, to the original
        for k in [k for k in mat.keys() if k.startswith("ia_look_")]:
            try:
                r = json.loads(mat[k])
                changed = False
                for e in r:
                    if e[2] == f"{WEATHER} out {ch}":
                        e[2], e[3] = (src[0], src[1]) if src else (None, None)
                        changed = True
                if changed:
                    mat[k] = json.dumps(r)
            except Exception:
                pass
    for n in ours:
        nt.nodes.remove(n)
    had = bool(ours) or "ia_weather_src" in mat.keys()
    for k in ("ia_weather_src", "ia_weather"):
        if k in mat.keys():
            del mat[k]
    return had


def _weather_build(mat, st, ground=0.0):
    """Splice the weathering chain between the Principled BSDF and what fed its Base Color and Roughness."""
    import json
    nt = mat.node_tree
    b = _bsdf(nt)
    if b is None:
        return False
    T = WEATHER
    bx, by = b.location.x - 900, b.location.y - 900
    rec = {}
    srcs = {}
    for ch, ident in (("color", "Base Color"), ("roughness", "Roughness")):
        sock = _sock(b.inputs, ident) if any(s.identifier == ident for s in b.inputs) else b.inputs[ident]
        lk = sock.links[0] if sock.is_linked else None
        rec[ch] = [lk.from_node.name, lk.from_socket.identifier] if lk else None
        srcs[ch] = (sock, lk.from_socket if lk else None, sock.default_value if not lk else None)
    # ---- inputs: world position, height above the ground (where street grime gathers), normal ----
    geo = _n(nt, "ShaderNodeNewGeometry", f"{T} geometry", (bx - 1600, by))
    pz = _n(nt, "ShaderNodeSeparateXYZ", f"{T} position split", (bx - 1400, by))
    nt.links.new(geo.outputs["Position"], pz.inputs[0])
    height = _math(nt, f"{T} height", 'SUBTRACT', pz.outputs["Z"], float(ground), (bx - 1200, by))
    nz = _n(nt, "ShaderNodeSeparateXYZ", f"{T} normal split", (bx - 1400, by - 500))
    nt.links.new(geo.outputs["Normal"], nz.inputs[0])
    az = _math(nt, f"{T} normal z abs", 'ABSOLUTE', nz.outputs["Z"], None, (bx - 1200, by - 500))

    def ramp(tag, v, a, c, lo=0.0, hi=1.0, at=(0, 0)):
        m = _n(nt, "ShaderNodeMapRange", f"{T} {tag}", at)
        m.interpolation_type = 'SMOOTHSTEP'
        m.inputs["From Min"].default_value, m.inputs["From Max"].default_value = a, c
        m.inputs["To Min"].default_value, m.inputs["To Max"].default_value = lo, hi
        nt.links.new(v, m.inputs["Value"])
        return m.outputs["Result"]

    up = ramp("up", nz.outputs["Z"], 0.7, 0.95, at=(bx - 1000, by - 500))  # floors, roofs, roads
    wall = ramp("wall", az, 0.3, 0.6, 1.0, 0.0, at=(bx - 1000, by - 650))  # walls, kerb faces

    def noise(tag, scale, a, c, at, vec=None, detail=3.0):
        nzn = _n(nt, "ShaderNodeTexNoise", f"{T} {tag} noise", at)
        nzn.inputs["Scale"].default_value, nzn.inputs["Detail"].default_value = scale, detail
        nt.links.new(vec or geo.outputs["Position"], nzn.inputs["Vector"])
        return ramp(f"{tag} noise range", nzn.outputs[0], a, c, at=(at[0] + 200, at[1]))

    def mul(tag, *vals, at=(0, 0)):
        out = vals[0]
        for i, v in enumerate(vals[1:]):
            out = _math(nt, f"{T} {tag} {i}", 'MULTIPLY', out, v, (at[0] + 150 * i, at[1]))
        return out
    masks = {}
    if st.get("dirt", 0) > 0:  # grime gathering at the base of walls; patchy on the ground
        base = ramp("dirt base", height, 0.0, 3.2, 1.0, 0.0, at=(bx - 1000, by + 200))
        patch = noise("dirt", 0.35, 0.3, 0.75, (bx - 1000, by + 450))
        wall_dirt = mul("dirt wall", wall, base, _math(nt, f"{T} dirt soft", 'MULTIPLY_ADD', patch, 0.6, (bx - 600, by + 450), 0.4),
                        at=(bx - 450, by + 300))
        ground_dirt = mul("dirt ground", up, patch, 0.55, at=(bx - 450, by + 450))
        masks["dirt"] = _math(nt, f"{T} dirt mask", 'MAXIMUM', wall_dirt, ground_dirt, (bx, by + 350))
    if st.get("streaks", 0) > 0:  # long vertical runs under the window sills, on walls only
        st_vec = _n(nt, "ShaderNodeVectorMath", f"{T} streak stretch", (bx - 1200, by + 800), 'MULTIPLY')
        nt.links.new(geo.outputs["Position"], st_vec.inputs[0])
        st_vec.inputs[1].default_value = (1.4, 1.4, 0.05)
        runs = noise("streaks", 1.0, 0.45, 0.68, (bx - 1000, by + 800), st_vec.outputs["Vector"], detail=4.0)
        storey = float(mat.get("ia_storey_m", 3.4))
        sill = _math(nt, f"{T} under sill", 'FRACT', _math(nt, f"{T} storey phase", 'DIVIDE',
                     _math(nt, f"{T} from sill", 'SUBTRACT', height, 0.9, (bx - 1000, by + 1000)), storey,
                     (bx - 850, by + 1000)), None, (bx - 700, by + 1000))
        fade = _math(nt, f"{T} streak fade", 'POWER', sill, 1.6, (bx - 550, by + 1000))  # strongest just below a sill
        masks["streaks"] = mul("streak mask", wall, runs, _math(nt, f"{T} streak floor", 'MULTIPLY_ADD', fade, 0.7,
                                                                  (bx - 400, by + 1000), 0.3), at=(bx - 250, by + 850))
    if st.get("wet", 0) > 0:  # puddles on what faces up, and a damp sheen on all of it
        masks["wet"] = mul("wet mask", up, noise("wet", 0.28, 0.56, 0.64, (bx - 1000, by - 900)), at=(bx - 450, by - 900))
        masks["damp"] = mul("damp mask", up, st["wet"], at=(bx - 450, by - 1000))
    if st.get("kerb", 0) > 0:  # the bottom 30 cm of any wall: scuffed paler, a tyre-black line at the very bottom
        low = ramp("kerb band", height, 0.0, 0.32, 1.0, 0.0, at=(bx - 1000, by - 1150))
        masks["kerb"] = mul("kerb mask", wall, low, noise("kerb", 2.5, 0.3, 0.7, (bx - 1000, by - 1350)),
                            at=(bx - 450, by - 1150))
    if st.get("edges", 0) > 0:
        # convex edges lighter: geometry pointiness and the bevel normal's difference (Cycles); concave corners
        # darker: ambient occlusion (EEVEE and Cycles), the curvature that EEVEE can see
        bev = _n(nt, "ShaderNodeBevel", f"{T} bevel", (bx - 1400, by - 1600))
        bev.inputs["Radius"].default_value = 0.06
        dot = _n(nt, "ShaderNodeVectorMath", f"{T} bevel dot", (bx - 1200, by - 1600), 'DOT_PRODUCT')
        nt.links.new(bev.outputs["Normal"], dot.inputs[0])
        nt.links.new(geo.outputs["Normal"], dot.inputs[1])
        bend = _math(nt, f"{T} bevel bend", 'SUBTRACT', 1.0, dot.outputs["Value"], (bx - 1100, by - 1600))
        bdiff = ramp("bevel edge", bend, 0.005, 0.1, at=(bx - 1000, by - 1600))
        # pointiness only where the mesh is dense enough to mean anything (Cycles; on a low-poly box it is
        # interpolated across whole faces, so it is gated by the bevel's own edge band)
        pt = ramp("pointiness edge", geo.outputs["Pointiness"], 0.52, 0.6, at=(bx - 1000, by - 1800))
        convex = _math(nt, f"{T} convex", 'MAXIMUM', bdiff, mul("pointiness gated", pt, bdiff, at=(bx - 900, by - 1800)),
                       (bx - 800, by - 1700))
        brk = noise("edge break", 4.0, 0.35, 0.65, (bx - 1000, by - 2000))
        masks["edges"] = mul("edge mask", convex, brk, at=(bx - 600, by - 1700))
        ao = _n(nt, "ShaderNodeAmbientOcclusion", f"{T} cavity", (bx - 1000, by - 2250))
        ao.inputs["Distance"].default_value = 2.0
        ao.samples = 8
        masks["cavity"] = _math(nt, f"{T} cavity mask", 'SUBTRACT', 1.0, ao.outputs["AO"], (bx - 800, by - 2250))

    def mix(tag, fac, a, bcol=None, blend='MULTIPLY', b_sock=None, at=(0, 0)):
        m = _n(nt, "ShaderNodeMix", f"{T} {tag}", at)
        m.data_type, m.blend_type = 'RGBA', blend
        m.clamp_factor = True
        nt.links.new(fac, _sock(m.inputs, "Factor_Float"))
        if isinstance(a, tuple):
            _sock(m.inputs, "A_Color").default_value = a
        else:
            nt.links.new(a, _sock(m.inputs, "A_Color"))
        if b_sock is not None:
            nt.links.new(b_sock, _sock(m.inputs, "B_Color"))
        else:
            _sock(m.inputs, "B_Color").default_value = bcol
        return _sock(m.outputs, "Result_Color")
    sock, src, dv = srcs["color"]
    col = src if src is not None else tuple(dv)
    x = bx + 100
    if "dirt" in masks:
        col = mix("dirt", _math(nt, f"{T} dirt amount", 'MULTIPLY', masks["dirt"], 0.8 * st["dirt"], (x - 150, by + 300)),
                  col, GRIME, at=(x, by + 300))
        x += 200
    if "streaks" in masks:
        col = mix("streaks", _math(nt, f"{T} streak amount", 'MULTIPLY', masks["streaks"], 0.8 * st["streaks"],
                                   (x - 150, by + 600)), col, (0.42, 0.40, 0.37, 1.0), at=(x, by + 600))
        x += 200
    if "kerb" in masks:
        col = mix("kerb scuff", _math(nt, f"{T} kerb amount", 'MULTIPLY', masks["kerb"], 0.45 * st["kerb"],
                                      (x - 150, by - 200)), col, (1.0, 1.0, 1.0, 1.0), blend='SCREEN', at=(x, by - 200))
        x += 200
    if "edges" in masks:
        col = mix("edge wear", _math(nt, f"{T} edge amount", 'MULTIPLY', masks["edges"], 0.5 * st["edges"],
                                     (x - 150, by - 400)), col, (0.75, 0.72, 0.68, 1.0), blend='SCREEN', at=(x, by - 400))
        x += 200
        col = mix("cavity", _math(nt, f"{T} cavity amount", 'MULTIPLY', masks["cavity"], 1.5 * st["edges"],
                                  (x - 150, by - 600)), col, GRIME, at=(x, by - 600))
        x += 200
    if "wet" in masks:
        col = mix("damp", _math(nt, f"{T} damp amount", 'MULTIPLY', masks["damp"], 0.3, (x - 150, by - 700)),
                  col, (0.7, 0.7, 0.72, 1.0), at=(x, by - 700))
        x += 200
        col = mix("wet", _math(nt, f"{T} wet amount", 'MULTIPLY', masks["wet"], 0.75 * st["wet"], (x - 150, by - 800)),
                  col, (0.45, 0.45, 0.48, 1.0), at=(x, by - 800))
        x += 200
    out_c = _n(nt, "NodeReroute", f"{T} out color", (x + 100, by))
    if isinstance(col, tuple):
        return False
    nt.links.new(col, out_c.inputs[0])
    nt.links.new(out_c.outputs[0], sock)
    # roughness: grime rougher, puddles near mirror
    rsock, rsrc, rdv = srcs["roughness"]
    r = rsrc if rsrc is not None else float(rdv)
    if "dirt" in masks:
        r = _math(nt, f"{T} dirt roughness", 'MULTIPLY_ADD', masks["dirt"], 0.12 * st["dirt"], (x - 300, by - 1100), r)
    if "wet" in masks:
        damp = _math(nt, f"{T} damp roughness factor", 'MULTIPLY_ADD', masks["damp"], -0.45, (x - 450, by - 1250), 1.0)
        r = _math(nt, f"{T} damp roughness", 'MULTIPLY', r, damp, (x - 300, by - 1250))
        wm = _n(nt, "ShaderNodeMix", f"{T} wet roughness", (x - 100, by - 1100))
        wm.data_type, wm.clamp_factor = 'FLOAT', True
        nt.links.new(_math(nt, f"{T} wet gloss", 'MULTIPLY', masks["wet"], st["wet"], (x - 300, by - 1300)),
                     _sock(wm.inputs, "Factor_Float"))
        nt.links.new(r, _sock(wm.inputs, "A_Float"))
        _sock(wm.inputs, "B_Float").default_value = 0.06
        r = _sock(wm.outputs, "Result_Float")
    if not isinstance(r, float):
        out_r = _n(nt, "NodeReroute", f"{T} out roughness", (x + 100, by - 1100))
        nt.links.new(r, out_r.inputs[0])
        nt.links.new(out_r.outputs[0], rsock)
    else:
        rec.pop("roughness")
    mat["ia_weather_src"] = json.dumps(rec)
    mat["ia_weather"] = json.dumps(st)
    return True


def weathering(target, args=None):
    """A reversible weathering layer on materials (an ImagineArt texture stays the base; nothing is baked):
    dirt gathering at the base of walls and in patches on the ground, convex edges worn paler (Cycles: pointiness and
    bevel; EEVEE and Cycles: concave corners darkened by ambient occlusion), puddles darkening and glossing what faces
    up, streaks running down walls under the window sills (storey from the facade's ia_storey_m), kerb scuffs and a
    tyre line along the bottom of walls. target: material/object names or datablocks. args: {dirt?, edges?, wet?,
    streaks?, kerb?: 0..1 (defaults 0.5 0.5 0.3 0.5 0.5), strength?: 0..1 multiplies all, ground?: world z of the
    street (0; dirt, streaks and kerb are measured from it), remove?: true}.
    Nodes are named "IA Weather ..."; re-running replaces the layer (idempotent); remove restores the original links."""
    a = dict(args or {})
    mats = _weather_targets(target)
    k = max(0.0, min(1.0, float(a.get("strength", 1.0))))
    st = {e: round(max(0.0, min(1.0, float(a.get(e, WEATHER_DEFAULTS[e])))) * k, 4) for e in WEATHER_EFFECTS}
    done, removed, skipped = [], [], []
    for m in mats:
        if m.node_tree is None or _bsdf(m.node_tree) is None:
            skipped.append(m.name)
            continue
        if _weather_remove(m):
            removed.append(m.name)
        if a.get("remove") or not any(st.values()):
            continue
        if _weather_build(m, st, float(a.get("ground", 0.0))):
            done.append(m.name)
        else:
            skipped.append(m.name)
    res = {"weathered": done, "effects": st if not a.get("remove") else {}, "materials": len(mats)}
    if a.get("remove"):
        res = {"removed": removed, "materials": len(mats)}
    if skipped:
        res["skipped"] = skipped
    return res
