# SPDX-License-Identifier: GPL-3.0-or-later
"""Turn generated media into scene pieces (main thread only):

- material: a tileable texture becomes a material at a real-world tile size on the target meshes (world-space box
  projection, so it needs no UVs and stays the same size across objects), with roughness and bump from its tones.
- backdrop: an image plate parented to the camera that fills its frame at a distance, lit by itself, casting no
  shadows.
- cutout: an image with transparency on an upright card of a real-world height, standing on the floor and turning
  to face the camera around Z.
- sound: an audio file as a Sequencer sound strip at a frame, on the first free channel.

All of these work in a background Blender too (no operators, no window needed).
"""
import math
import os

import bpy
from mathutils import Vector

from . import paths

MODES = ("material", "backdrop", "cutout", "sound")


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


# ---------------- material ----------------
def make_material(path, objects, tile=1.0, label=""):
    """Apply a tileable texture to the meshes as one material; tile = metres one repeat covers."""
    obs = [o for o in (bpy.data.objects.get(n) for n in objects) if o is not None and o.type == 'MESH']
    if not obs:
        raise ValueError("a material needs a mesh: select one (or give place.target)")
    tile = max(0.01, float(tile or 1.0))
    img = _image(path)
    mat, nt = _new_material(f"ImagineArt {label or os.path.splitext(os.path.basename(path))[0]}")
    bsdf = _bsdf(nt)
    geo = nt.nodes.new("ShaderNodeNewGeometry")
    geo.location = (-1100, 200)
    mp = nt.nodes.new("ShaderNodeMapping")
    mp.location = (-900, 200)
    mp.inputs["Scale"].default_value = (1 / tile, 1 / tile, 1 / tile)
    tex = nt.nodes.new("ShaderNodeTexImage")
    tex.location = (-680, 200)
    tex.image, tex.projection, tex.projection_blend, tex.extension = img, 'BOX', 0.15, 'REPEAT'
    nt.links.new(geo.outputs["Position"], mp.inputs["Vector"])
    nt.links.new(mp.outputs["Vector"], tex.inputs["Vector"])
    bw = nt.nodes.new("ShaderNodeRGBToBW")
    bw.location = (-400, -60)
    nt.links.new(tex.outputs["Color"], bw.inputs["Color"])
    rough = nt.nodes.new("ShaderNodeMapRange")  # lighter areas a little rougher: a cheap, neutral guess
    rough.location = (-220, -60)
    rough.inputs["To Min"].default_value, rough.inputs["To Max"].default_value = 0.35, 0.9
    nt.links.new(bw.outputs["Val"], rough.inputs["Value"])
    bump = nt.nodes.new("ShaderNodeBump")
    bump.location = (-220, -300)
    bump.inputs["Strength"].default_value = 0.25
    nt.links.new(bw.outputs["Val"], bump.inputs["Height"])
    if bsdf:
        nt.links.new(tex.outputs["Color"], bsdf.inputs["Base Color"])
        nt.links.new(rough.outputs["Result"], bsdf.inputs["Roughness"])
        nt.links.new(bump.outputs["Normal"], bsdf.inputs["Normal"])
    for o in obs:
        if o.material_slots:
            o.material_slots[0].material = mat
        else:
            o.data.materials.append(mat)
    return {"did": "material", "material": mat.name, "objects": [o.name for o in obs], "tile_m": tile}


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
    """One entry for jobs and the gallery: place = {targets?|target?, tile?, camera?, distance?, height?, location?,
    face_camera?, frame?}."""
    p = place or {}
    if mode == "material":
        targets = p.get("targets") or ([p["target"]] if p.get("target") else [o.name for o in bpy.context.selected_objects])
        return make_material(path, targets, p.get("tile") or 1.0, label)
    if mode == "backdrop":
        return make_backdrop(path, p.get("camera") or p.get("target"), p.get("distance"), label)
    if mode == "cutout":
        return make_cutout(path, p.get("height") or 1.7, p.get("location"), p.get("face_camera", True), label)
    if mode == "sound":
        return add_sound(path, p.get("frame"), label)
    raise ValueError(f"unknown scene piece {mode}")
