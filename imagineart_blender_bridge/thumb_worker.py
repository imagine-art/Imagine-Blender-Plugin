# SPDX-License-Identifier: GPL-3.0-or-later
"""Runs inside a separate background Blender (never the user's session): makes gallery previews.

Usage: blender -b --factory-startup --python thumb_worker.py -- spec.json
spec: [{"id", "kind": image|video|environment|model, "src", "out"}]. Writes <out> (PNG, at most SIZE px) and
<out minus .png>.rgba8 (8-byte header: width, height as uint32 little-endian, then RGBA bytes, bottom row first),
which the gallery turns into a GPU texture without touching the user's file.
"""
import json
import math
import os
import struct
import sys

import bpy
from mathutils import Vector

SIZE = 256


def _dump_raw(png, raw):
    img = bpy.data.images.load(png, check_existing=False)
    w, h = img.size
    px = [0.0] * (w * h * 4)
    img.pixels.foreach_get(px)
    data = bytes(max(0, min(255, int(v * 255 + 0.5))) for v in px)
    tmp = raw + ".tmp"
    with open(tmp, "wb") as f:
        f.write(struct.pack("<II", w, h))
        f.write(data)
    os.replace(tmp, raw)
    bpy.data.images.remove(img)


def _image(t):
    img = bpy.data.images.load(t["src"], check_existing=False)
    w, h = img.size
    if not w or not h:
        raise RuntimeError("image has no size")
    k = min(1.0, t.get("size", SIZE) / max(w, h))  # Studio asks for larger previews than the gallery
    img.scale(max(1, round(w * k)), max(1, round(h * k)))
    if img.is_float:
        scene = bpy.context.scene
        scene.render.image_settings.file_format = 'PNG'
        img.save_render(t["out"], scene=scene)  # tone-mapped like a render (HDR/EXR environments)
    else:
        img.filepath_raw = t["out"]
        img.file_format = 'PNG'
        img.save()
    bpy.data.images.remove(img)


def _video(t):
    clip = bpy.data.movieclips.load(t["src"])
    w, h = clip.size
    if not w or not h:
        raise RuntimeError("video has no size")
    scene = bpy.context.scene
    ed = scene.sequence_editor_create()
    strips = ed.strips if hasattr(ed, "strips") else ed.sequences  # an empty collection is falsy
    k = SIZE / max(w, h)
    r = scene.render
    r.resolution_x, r.resolution_y, r.resolution_percentage = max(1, round(w * k)), max(1, round(h * k)), 100
    # the default fit keeps the video's own pixel size, which would leave only its centre in this small frame
    strip = strips.new_movie("v", t["src"], 1, 1, fit_method='FIT')
    r.use_sequencer = True
    r.image_settings.file_format = 'PNG'
    scene.view_settings.view_transform = 'Standard'
    # a third of the way in: many clips open on a fade from black
    scene.frame_set(max(1, int(strip.frame_final_duration // 3)))
    r.filepath = t["out"]
    bpy.ops.render.render(write_still=True)
    strips.remove(strip)  # the next video in this run must not show this one behind it


IMPORTERS = {
    ".glb": lambda p: bpy.ops.import_scene.gltf(filepath=p), ".gltf": lambda p: bpy.ops.import_scene.gltf(filepath=p),
    ".fbx": lambda p: bpy.ops.import_scene.fbx(filepath=p), ".obj": lambda p: bpy.ops.wm.obj_import(filepath=p),
    ".stl": lambda p: bpy.ops.wm.stl_import(filepath=p), ".ply": lambda p: bpy.ops.wm.ply_import(filepath=p),
    ".usd": lambda p: bpy.ops.wm.usd_import(filepath=p), ".usda": lambda p: bpy.ops.wm.usd_import(filepath=p),
    ".usdc": lambda p: bpy.ops.wm.usd_import(filepath=p), ".usdz": lambda p: bpy.ops.wm.usd_import(filepath=p),
}


def _model(t):
    bpy.ops.wm.read_factory_settings(use_empty=True)
    ext = os.path.splitext(t["src"])[1].lower()
    if ext not in IMPORTERS:
        raise RuntimeError(f"no importer for {ext}")
    IMPORTERS[ext](t["src"])
    scene = bpy.context.scene
    bpy.context.view_layer.update()
    pts = [o.matrix_world @ Vector(c) for o in scene.objects if o.type == 'MESH' for c in o.bound_box]
    if not pts:
        raise RuntimeError("no mesh in the file")
    lo = Vector((min(p.x for p in pts), min(p.y for p in pts), min(p.z for p in pts)))
    hi = Vector((max(p.x for p in pts), max(p.y for p in pts), max(p.z for p in pts)))
    center, radius = (lo + hi) / 2, max((hi - lo).length / 2, 1e-4)
    cam_data = bpy.data.cameras.new("thumb")
    cam_data.lens = 70
    cam = bpy.data.objects.new("thumb", cam_data)
    scene.collection.objects.link(cam)
    d = Vector((1.0, -1.35, 0.75)).normalized()
    fov = 2 * math.atan(cam_data.sensor_width / (2 * cam_data.lens))
    cam.location = center + d * (radius / math.sin(fov / 2)) * 1.05
    cam.rotation_euler = (-d).to_track_quat('-Z', 'Y').to_euler()
    cam_data.clip_end = radius * 50
    scene.camera = cam
    r = scene.render
    r.engine = 'BLENDER_WORKBENCH'
    r.resolution_x = r.resolution_y = SIZE
    r.resolution_percentage = 100
    r.film_transparent = True
    r.image_settings.file_format = 'PNG'
    r.image_settings.color_mode = 'RGBA'
    sh = scene.display.shading
    sh.light, sh.color_type = 'STUDIO', 'TEXTURE'
    sh.show_cavity, sh.cavity_type = True, 'WORLD'
    scene.display.render_aa = '8'
    r.filepath = t["out"]
    bpy.ops.render.render(write_still=True)


def main():
    spec = json.load(open(sys.argv[sys.argv.index("--") + 1]))
    for t in spec:
        try:
            os.makedirs(os.path.dirname(t["out"]), exist_ok=True)
            {"image": _image, "environment": _image, "video": _video, "model": _model}[t["kind"]](t)
            _dump_raw(t["out"], os.path.splitext(t["out"])[0] + ".rgba8")
            print("THUMB_OK", t["id"], flush=True)
        except Exception as e:
            print("THUMB_FAIL", t["id"], type(e).__name__, str(e)[:200], flush=True)


main()
