# SPDX-License-Identifier: GPL-3.0-or-later
"""Commands the agent can call (protocol v2). Each runs on the main thread.
COMMANDS maps name -> (function, kind). kind: "read" (no change), "edit" (undo checkpoint first),
"code" (arbitrary Python: needs approval, see safety.py), "file" (writes a new file, never overwrites).
"""
import ast
import contextlib
import io
import json
import math
import os
import re

import bpy
from mathutils import Vector

GEOM = {'MESH', 'CURVE', 'FONT', 'SURFACE', 'META'}


def r(v, n=4):
    return [round(float(x), n) for x in v]


def _bounds(o):
    if o.type not in GEOM:
        return None
    pts = [o.matrix_world @ Vector(c) for c in o.bound_box]
    lo = [min(p[i] for p in pts) for i in range(3)]
    hi = [max(p[i] for p in pts) for i in range(3)]
    return {"min": r(lo), "max": r(hi), "size": r([hi[i] - lo[i] for i in range(3)])}


# ---------------- read ----------------
def info(args):
    C, sc = bpy.context, bpy.context.scene
    us = sc.unit_settings
    return {
        "file": bpy.data.filepath, "dirty": bpy.data.is_dirty, "version": bpy.app.version_string,
        "scene": sc.name, "frame": sc.frame_current, "frames": [sc.frame_start, sc.frame_end],
        "fps": sc.render.fps / sc.render.fps_base, "engine": sc.render.engine,
        "camera": sc.camera.name if sc.camera else None,
        "active": C.view_layer.objects.active.name if C.view_layer.objects.active else None,
        "selected": [o.name for o in C.view_layer.objects if o.select_get()][:100],
        "counts": {"objects": len(bpy.data.objects), "materials": len(bpy.data.materials),
                   "collections": len(bpy.data.collections)},
        "units": {"system": us.system, "length": us.length_unit, "scale_length": us.scale_length},
    }


def _coll_tree(c, depth=0):
    node = {"name": c.name, "objects": len(c.objects)}
    if depth < 6 and c.children:
        node["children"] = [_coll_tree(x, depth + 1) for x in c.children]
    return node


def scene_summary(args):
    """Everything an agent needs to orient itself, compact. args: {limit: 200}"""
    limit = int(args.get("limit", 200))
    C, sc = bpy.context, bpy.context.scene
    bpy.context.view_layer.update()
    objs = []
    for o in sc.objects:
        if len(objs) >= limit:
            break
        b = _bounds(o)
        objs.append({"name": o.name, "type": o.type, "parent": o.parent.name if o.parent else None,
                     "collection": o.users_collection[0].name if o.users_collection else None,
                     "location": r(o.matrix_world.translation, 3), "size": b["size"] if b else None,
                     "visible": o.visible_get(), "render": not o.hide_render,
                     "materials": len(getattr(o, "material_slots", []))})
    by_type = {}
    for o in sc.objects:
        by_type[o.type] = by_type.get(o.type, 0) + 1
    w = sc.world
    return {
        **info(args),
        "render": {"engine": sc.render.engine, "resolution": [sc.render.resolution_x, sc.render.resolution_y],
                   "percentage": sc.render.resolution_percentage, "film_transparent": sc.render.film_transparent,
                   "view_transform": sc.view_settings.view_transform},
        "world": w.name if w else None, "by_type": by_type,
        "collections": _coll_tree(sc.collection), "objects": objs, "truncated": len(sc.objects) > limit,
    }


def _material_brief(m):
    out = {"name": m.name, "users": m.users}
    if m.use_nodes and m.node_tree:
        b = next((n for n in m.node_tree.nodes if n.type == 'BSDF_PRINCIPLED'), None)
        if b:
            def val(k):
                i = b.inputs.get(k)
                if i is None:
                    return None
                if i.is_linked:
                    return "linked:" + i.links[0].from_node.type
                v = i.default_value
                return r(v) if hasattr(v, "__len__") else round(float(v), 4)
            out["principled"] = {k: val(k) for k in ("Base Color", "Metallic", "Roughness", "Transmission Weight",
                                                     "Emission Color", "Emission Strength", "Alpha")}
        out["node_types"] = sorted({n.type for n in m.node_tree.nodes})
    return out


def object_detail(args):
    """args: {name}"""
    o = bpy.data.objects.get(args.get("name", ""))
    if o is None:
        raise KeyError(f"no object named {args.get('name')!r}")
    d = {
        "name": o.name, "type": o.type, "data": o.data.name if o.data else None,
        "parent": o.parent.name if o.parent else None, "children": [c.name for c in o.children][:100],
        "collections": [c.name for c in o.users_collection],
        "location": r(o.location), "rotation_deg": r([math.degrees(a) for a in o.rotation_euler], 3),
        "scale": r(o.scale), "world_location": r(o.matrix_world.translation), "bounds": _bounds(o),
        "dimensions": r(o.dimensions), "visible": o.visible_get(), "hide_render": o.hide_render,
        "modifiers": [{"name": m.name, "type": m.type, "render": m.show_render} for m in getattr(o, "modifiers", [])],
        "constraints": [{"name": c.name, "type": c.type} for c in o.constraints],
        "materials": [_material_brief(s.material) for s in getattr(o, "material_slots", []) if s.material],
        "custom_props": {k: (o[k] if isinstance(o[k], (int, float, str, bool)) else str(o[k]))
                         for k in o.keys() if not k.startswith("_")},
    }
    ad = o.animation_data
    if ad and ad.action:
        d["animation"] = {"action": ad.action.name, "frame_range": r(ad.action.frame_range, 2)}
    if o.type == 'MESH':
        me = o.data
        d["mesh"] = {"verts": len(me.vertices), "edges": len(me.edges), "faces": len(me.polygons),
                     "tris": sum(len(p.vertices) - 2 for p in me.polygons), "uv_layers": [u.name for u in me.uv_layers]}
    elif o.type == 'LIGHT':
        d["light"] = {"type": o.data.type, "energy": o.data.energy, "color": r(o.data.color),
                      "shadow": getattr(o.data, "use_shadow", None)}
    elif o.type == 'CAMERA':
        d["camera"] = {"lens": o.data.lens, "sensor": o.data.sensor_width, "clip": [o.data.clip_start, o.data.clip_end],
                       "type": o.data.type}
    return d


def _view3d():
    wm = bpy.context.window_manager
    for win in wm.windows:
        for area in win.screen.areas:
            if area.type == 'VIEW_3D':
                region = next((x for x in area.regions if x.type == 'WINDOW'), None)
                if region:
                    return win, area, region
    return None


# ---------------- files ----------------
def screenshot(args):
    """args: {file (new .png), view: "viewport"|"camera", percentage: 50}
    viewport = what the user sees in the 3D view (overlays included); camera = an OpenGL render through the scene camera."""
    file = args["file"]
    if os.path.exists(file):
        raise FileExistsError(f"{file} exists")
    view = args.get("view", "viewport")
    sc = bpy.context.scene
    if view == "camera" and not sc.camera:
        raise RuntimeError("scene has no camera")
    v = _view3d()
    if not v:
        raise RuntimeError("no 3D viewport open (Blender must run with its UI)")
    win, area, region = v
    pct, fmt = sc.render.resolution_percentage, sc.render.image_settings.file_format
    try:
        sc.render.resolution_percentage = int(args.get("percentage", 50))
        sc.render.image_settings.file_format = 'PNG'
        with bpy.context.temp_override(window=win, area=area, region=region):
            bpy.ops.render.opengl(view_context=(view == "viewport"))
        bpy.data.images["Render Result"].save_render(file)
    finally:
        sc.render.resolution_percentage, sc.render.image_settings.file_format = pct, fmt
    return {"file": file, "view": view}


_VER = re.compile(r"^(.*)_v(\d{3})\.blend$")


def save_version(args):
    fp = bpy.data.filepath
    if not fp:
        raise RuntimeError("file was never saved: save it once first (for example name_v001.blend)")
    d, name = os.path.split(fp)
    m = _VER.match(name)
    base = m.group(1) if m else name[:-6]
    top = 0
    for sub in (d, os.path.join(d, "_archive"), os.path.join(d, "_archive", "previous-versions")):
        try:
            names = os.listdir(sub)
        except OSError:
            continue
        for n in names:
            mm = re.match(re.escape(base) + r"_v(\d{3})\.", n)
            if mm:
                top = max(top, int(mm.group(1)))
    new = os.path.join(d, f"{base}_v{top + 1:03d}.blend")
    if os.path.exists(new):
        raise FileExistsError(new)
    bpy.ops.wm.save_as_mainfile(filepath=new, relative_remap=True)
    return {"file": new, "previous": fp}


# ---------------- edits ----------------
IMPORTERS = {
    ".glb": ("import_scene", "gltf"), ".gltf": ("import_scene", "gltf"), ".fbx": ("import_scene", "fbx"),
    ".obj": ("wm", "obj_import"), ".stl": ("wm", "stl_import"), ".ply": ("wm", "ply_import"),
    ".usd": ("wm", "usd_import"), ".usda": ("wm", "usd_import"), ".usdc": ("wm", "usd_import"),
    ".usdz": ("wm", "usd_import"),
}


def import_asset(args):
    """args: {file (absolute), collection?: name (default "Imported <stem>"), location?: [x,y,z]}
    Imports into its own new collection so it can be found, hidden or removed as a unit."""
    path = args["file"]
    if not os.path.isabs(path) or not os.path.isfile(path):
        raise FileNotFoundError(f"not an existing absolute path: {path}")
    ext = os.path.splitext(path)[1].lower()
    stem = os.path.splitext(os.path.basename(path))[0]
    sc = bpy.context.scene
    coll = bpy.data.collections.new(args.get("collection") or f"Imported {stem}")
    sc.collection.children.link(coll)
    before = set(bpy.data.objects)
    if ext == ".blend":
        with bpy.data.libraries.load(path, link=False) as (src, dst):
            dst.objects = list(src.objects)
        new = [o for o in dst.objects if o is not None]
    elif ext in IMPORTERS:
        mod, op = IMPORTERS[ext]
        if not hasattr(getattr(bpy.ops, mod), op):
            raise RuntimeError(f"this Blender has no importer for {ext}")
        getattr(getattr(bpy.ops, mod), op)(filepath=path)
        new = [o for o in bpy.data.objects if o not in before]
    else:
        raise ValueError(f"unsupported file type {ext}; supported: .blend {' '.join(sorted(IMPORTERS))}")
    for o in new:
        for c in list(o.users_collection):
            c.objects.unlink(o)
        coll.objects.link(o)
    if args.get("location"):
        off = Vector(args["location"])
        for o in new:
            if o.parent is None:
                o.location += off
    bpy.context.view_layer.update()
    return {"collection": coll.name, "objects": [o.name for o in new][:200], "count": len(new),
            "bounds": {o.name: _bounds(o) for o in new[:20] if _bounds(o)}}


def run_python(args):
    """args: {code}. The last expression's value is returned, with stdout/stderr."""
    code = args.get("code", "")
    ns = {"bpy": bpy, "C": bpy.context, "D": bpy.data, "__name__": "__iab__"}
    tree = ast.parse(code, "<agent>", "exec")
    last = None
    if tree.body and isinstance(tree.body[-1], ast.Expr):
        last = ast.Expression(tree.body.pop().value)
    out, err = io.StringIO(), io.StringIO()
    result = None
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        exec(compile(tree, "<agent>", "exec"), ns)
        if last is not None:
            result = eval(compile(last, "<agent>", "eval"), ns)
    try:
        json.dumps(result)
    except (TypeError, ValueError):
        result = repr(result)
    return {"result": result, "stdout": out.getvalue()[-20000:], "stderr": err.getvalue()[-20000:]}


# ---------------- generation ----------------
def list_features(args):
    """args: {group?}"""
    from . import catalog
    fs = catalog.in_group(args["group"]) if args.get("group") else catalog.features()
    return {"features": [catalog.brief(f) for f in fs]}


def generate(args):
    """args: {feature, prompt?, source?: "viewport"|"camera", image_files?: [abs paths], params?: {field: value}}
    Starts the job and returns at once; poll job_status. Results land in the scene when done."""
    from . import jobs
    files = args.get("image_files") or []
    for f in files:
        if not os.path.isabs(f) or not os.path.isfile(f):
            raise FileNotFoundError(f"not an existing absolute path: {f}")
    jid = jobs.start(args["feature"], args.get("prompt", ""), files, args.get("source"), args.get("params"),
                     origin="agent")
    return {"job": jid, "status": jobs.jobs[jid]["status"]}


def job_status(args):
    """args: {job?} (omit for the 10 latest)"""
    from . import jobs
    if args.get("job"):
        j = jobs.jobs.get(args["job"])
        if not j:
            raise KeyError(f"no job {args['job']}")
        return jobs.public(j)
    return {"jobs": [jobs.public(j) for j in list(jobs.jobs.values())[-10:]]}


def import_file(args):
    """args: {file, as?: auto|model|image_plane|video_plane|hdri|file, label?, source?}: import and add to the gallery."""
    from . import jobs
    f = args["file"]
    if not os.path.isabs(f) or not os.path.isfile(f):
        raise FileNotFoundError(f"not an existing absolute path: {f}")
    mode = args.get("as") or "auto"
    label = args.get("label") or os.path.basename(f)
    imported = jobs.import_media([f], mode, label, "url")
    jid = jobs.add_item([f], mode, label, source=args.get("source", ""), imported=imported)
    return {"item": jid, "imported": imported, "mode": jobs.item_mode(jobs.jobs[jid])}


def gallery(args):
    """args: {kind?: image|video|model|environment, limit?}: the generations gallery, newest first."""
    from . import jobs
    its = jobs.gallery_items()
    if args.get("kind"):
        its = [i for i in its if i["kind"] == args["kind"]]
    lim = int(args.get("limit") or 50)
    return {"items": [{k: i[k] for k in ("id", "label", "kind", "file", "origin", "prompt", "created")} for i in its[:lim]],
            "total": len(its)}


def place_item(args):
    """args: {item, target?: object name, location?: [x, y, z]}: what dropping a gallery tile does. An image or
    video on a mesh becomes its texture; a model stands on the target or at the location; an environment sets the
    world. Neither target nor location: beside the scene."""
    from . import gallery, link as _link
    it = gallery.find_item(args["item"])
    if it is None:
        raise KeyError(f"no gallery item {args['item']!r}")
    r = gallery.place(it, args.get("target"), args.get("location"))
    _link.event("placed", item=it["id"], label=it["label"], by="agent", **r)
    return r


COMMANDS = {
    "gallery": (gallery, "read"),
    "place_item": (place_item, "edit"),
    "import_file": (import_file, "edit"),
    "list_features": (list_features, "read"),
    "generate": (generate, "spend"),
    "job_status": (job_status, "read"),
    "info": (info, "read"),
    "scene_summary": (scene_summary, "read"),
    "object_detail": (object_detail, "read"),
    "screenshot": (screenshot, "file"),
    "save_version": (save_version, "file"),
    "import_asset": (import_asset, "edit"),
    "exec": (run_python, "code"),
}
