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
from mathutils import Quaternion, Vector

GEOM = {'MESH', 'CURVE', 'FONT', 'SURFACE', 'META'}


def r(v, n=4):
    return [round(float(x), n) for x in v]


def _rotation_deg(o):
    """Degrees, XYZ Euler. rotation_euler is stale unless it is the object's rotation mode (glTF imports aren't)."""
    if o.rotation_mode == 'QUATERNION':
        e = o.rotation_quaternion.to_euler()
    elif o.rotation_mode == 'AXIS_ANGLE':
        angle, *axis = o.rotation_axis_angle
        e = Quaternion(axis, angle).to_euler()
    else:
        e = o.rotation_euler
    return r([math.degrees(a) for a in e], 3)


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
        "location": r(o.location), "rotation_deg": _rotation_deg(o),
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


MAX_INPUT_MB = 50


def check_media(files):
    """Agent-supplied inputs are uploaded to the provider: only images and videos, only real files, size-capped."""
    from . import jobs
    for f in files:
        if not os.path.isabs(f) or not os.path.isfile(f):
            raise FileNotFoundError(f"not an existing absolute path: {f}")
        ext = os.path.splitext(f)[1].lower()
        if ext not in jobs.IMAGE_EXT | jobs.VIDEO_EXT:
            raise ValueError(f"only image or video files can be sent as inputs, not {ext or 'this file'}: {f}")
        if os.path.getsize(f) > MAX_INPUT_MB * 1024 * 1024:
            raise ValueError(f"input over {MAX_INPUT_MB} MB: {f}")


def approve_spend(args):
    """args: {service, tool, arguments, cost?}: the user's Paid generations setting for spending outside this
    plugin (an ImagineArt tool call). Reaching here means it is allowed (Never is refused before this runs)."""
    return {"approved": True}


def generate(args):
    """args: {feature, prompt?, source?: "viewport"|"camera", image_files?: [abs paths], params?: {field: value}}
    Starts the job and returns at once; poll job_status. Results land in the scene when done."""
    from . import jobs
    files = args.get("image_files") or []
    check_media(files)
    jid = jobs.start(args["feature"], args.get("prompt", ""), files, args.get("source"), args.get("params"),
                     origin="agent", place=args.get("place"))
    return {"job": jid, "status": jobs.jobs[jid]["status"]}


def cancel_job(args):
    """args: {job}: stop a running generation (the provider request is cancelled too)."""
    from . import jobs
    if args["job"] not in jobs.jobs:
        raise KeyError(f"no job {args['job']}")
    return {"job": args["job"], "cancelling": jobs.cancel(args["job"]), "status": jobs.jobs[args["job"]]["status"]}


def resume_job(args):
    """args: {job?}: poll again jobs that were running when Blender closed (all of them without job)."""
    from . import jobs
    return {"resumed": jobs.resume(args.get("job"))}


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
    m = mode if mode != "auto" else jobs.mode_for(f)
    f = jobs.adopt(f, jobs.GROUP_OF.get(m, "tools"))
    imported = jobs.import_media([f], mode, label, "url")
    jid = jobs.add_item([f], mode, label, source=args.get("source", ""), imported=imported)
    return {"item": jid, "file": f, "imported": imported, "mode": jobs.item_mode(jobs.jobs[jid])}


def capture(args):
    """args: {what: viewport|camera|selection}: an input file for a generation (PNG, or GLB of the selected meshes)."""
    from . import jobs
    w = args.get("what", "viewport")
    return {"file": jobs.export_selection() if w == "selection" else jobs.capture(w)}


def ext_job_start(args):
    """args: {label, prompt?, service?, tool?}: a running tile in the gallery for a generation done elsewhere."""
    from . import jobs
    return {"job": jobs.start_external(args.get("label") or args.get("tool") or "Generation", args.get("prompt", ""),
                                       args.get("service", "ImagineArt"), args.get("tool", ""))}


def ext_job_finish(args):
    """args: {job, files: [abs paths], as?, place?: {target?, location?, height?} | false, error?}"""
    from . import jobs
    for f in args.get("files") or []:
        if not os.path.isabs(f) or not os.path.isfile(f):
            raise FileNotFoundError(f"not an existing absolute path: {f}")
    if args["job"] not in jobs.jobs:
        raise KeyError(f"no job {args['job']}")
    j = jobs.finish_external(args["job"], args.get("files") or [], args.get("as") or "auto", args.get("place"),
                             args.get("error"))
    return jobs.public(j)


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
    r = gallery.place(it, args.get("target"), args.get("location"), -1, args.get("height"),
                      **{k: args[k] for k in ("size", "yaw_deg", "name", "ground") if args.get(k) is not None})
    _link.event("placed", item=it["id"], label=it["label"], by="agent", **r)
    return r


# ---------------- typed edits (so agents rarely need Python; each is one undo step) ----------------
def _obj(name):
    o = bpy.data.objects.get(name)
    if o is None:
        near = [n for n in bpy.data.objects.keys() if name.lower() in n.lower()][:5]
        raise KeyError(f"no object named {name!r}" + (f" (did you mean {near}?)" if near else ""))
    return o


def _vec3(v, what):
    if v is None:
        return None
    if not (isinstance(v, (list, tuple)) and len(v) == 3):
        raise ValueError(f"{what} must be [x, y, z]")
    return [float(x) for x in v]


def _color(c):
    """#rrggbb (sRGB, as people pick colours) or [r, g, b] (linear) -> linear RGBA."""
    if c is None:
        return None
    if isinstance(c, str):
        h = c.lstrip("#")
        if len(h) != 6:
            raise ValueError("colour must be #rrggbb or [r, g, b]")
        srgb = [int(h[i:i + 2], 16) / 255 for i in (0, 2, 4)]
        lin = [x / 12.92 if x <= 0.04045 else ((x + 0.055) / 1.055) ** 2.4 for x in srgb]
        return (*lin, 1.0)
    return (*[float(x) for x in c][:3], 1.0)


def transform(args):
    """args: {objects: [names], location?, rotation_deg?, scale? (number or [x,y,z]), relative?: bool}"""
    import math
    out = []
    for n in args["objects"]:
        o = _obj(n)
        rel = bool(args.get("relative"))
        loc = _vec3(args.get("location"), "location")
        rot = _vec3(args.get("rotation_deg"), "rotation_deg")
        sc = args.get("scale")
        if loc:
            o.location = [a + b for a, b in zip(o.location, loc)] if rel else loc
        if rot:
            r = [math.radians(x) for x in rot]
            if o.rotation_mode in {'QUATERNION', 'AXIS_ANGLE'}:  # glTF imports use quaternions: Euler edits do nothing
                o.rotation_mode = 'XYZ'
            o.rotation_euler = [a + b for a, b in zip(o.rotation_euler, r)] if rel else r
        if sc is not None:
            v = [float(sc)] * 3 if isinstance(sc, (int, float)) else _vec3(sc, "scale")
            o.scale = [a * b for a, b in zip(o.scale, v)] if rel else v
        out.append({"name": o.name, "location": [round(x, 4) for x in o.location],
                    "rotation_deg": _rotation_deg(o), "scale": [round(x, 4) for x in o.scale]})
    return {"objects": out}


def set_material(args):
    """args: {objects: [names], material?: existing name to assign, color?, metallic?, roughness?, emission?: {color, strength},
    alpha?, name?, slot?: index}: builds (or edits) a Principled material and assigns it."""
    mats = []
    for n in args["objects"]:
        o = _obj(n)
        if not hasattr(o.data, "materials"):
            raise TypeError(f"{o.name} ({o.type}) cannot hold materials")
        if args.get("material"):
            m = bpy.data.materials.get(args["material"])
            if m is None:
                raise KeyError(f"no material named {args['material']!r}")
        else:
            m = bpy.data.materials.new(args.get("name") or f"{o.name} material")
            m.use_nodes = True
        b = next((x for x in m.node_tree.nodes if x.type == 'BSDF_PRINCIPLED'), None) if m.use_nodes else None
        if b is not None:
            if args.get("color") is not None:
                b.inputs["Base Color"].default_value = _color(args["color"])
            for key, sock in (("metallic", "Metallic"), ("roughness", "Roughness"), ("alpha", "Alpha")):
                if args.get(key) is not None:
                    b.inputs[sock].default_value = float(args[key])
            e = args.get("emission")
            if e:
                b.inputs["Emission Color"].default_value = _color(e.get("color", "#ffffff"))
                b.inputs["Emission Strength"].default_value = float(e.get("strength", 1.0))
        slot = args.get("slot")
        if slot is not None and slot < len(o.material_slots):
            o.material_slots[slot].material = m
        elif o.material_slots:
            o.material_slots[0].material = m
        else:
            o.data.materials.append(m)
        mats.append({"object": o.name, "material": m.name})
    return {"assigned": mats}


def add_object(args):
    """args: {kind: cube|sphere|plane|cylinder|cone|torus|empty|text, name?, location?, rotation_deg?, size?: metres,
    text?}: a new object without operators."""
    import math
    import bmesh
    kind = args["kind"]
    size = float(args.get("size", 1.0))
    name = args.get("name") or kind.capitalize()
    if kind == "empty":
        o = bpy.data.objects.new(name, None)
        o.empty_display_size = size / 2
    elif kind == "text":
        cu = bpy.data.curves.new(name, 'FONT')
        cu.body = args.get("text", name)
        cu.size = size
        o = bpy.data.objects.new(name, cu)
    else:
        me = bpy.data.meshes.new(name)
        bm = bmesh.new()
        if kind == "cube":
            bmesh.ops.create_cube(bm, size=size)
        elif kind == "sphere":
            bmesh.ops.create_uvsphere(bm, u_segments=32, v_segments=16, radius=size / 2)
        elif kind == "plane":
            bmesh.ops.create_grid(bm, x_segments=1, y_segments=1, size=size / 2)
        elif kind in ("cylinder", "cone"):
            bmesh.ops.create_cone(bm, cap_ends=True, segments=32, radius1=size / 2, radius2=0 if kind == "cone" else size / 2,
                                  depth=size)
        elif kind == "torus":
            bm.free()
            raise ValueError("torus: use exec for now")
        else:
            bm.free()
            raise ValueError(f"unknown kind {kind!r}")
        if kind != "plane":
            for f in bm.faces:
                f.smooth = kind in ("sphere",)
        bm.to_mesh(me)
        bm.free()
        me.uv_layers.new(name="UVMap") if not me.uv_layers else None
        o = bpy.data.objects.new(name, me)
    bpy.context.scene.collection.objects.link(o) if not bpy.context.collection else bpy.context.collection.objects.link(o)
    if args.get("location"):
        o.location = _vec3(args["location"], "location")
    if args.get("rotation_deg"):
        o.rotation_euler = [math.radians(x) for x in _vec3(args["rotation_deg"], "rotation_deg")]
    return {"name": o.name, "type": o.type}


def add_light(args):
    """args: {type: point|sun|spot|area, name?, location?, rotation_deg?, energy? (W; sun: strength), color?, size?,
    look_at?: [x,y,z]}"""
    import math
    t = args.get("type", "point").upper()
    d = bpy.data.lights.new(args.get("name") or f"{t.title()} light", t)
    if args.get("energy") is not None:
        d.energy = float(args["energy"])
    if args.get("color") is not None:
        d.color = _color(args["color"])[:3]
    if args.get("size") is not None and hasattr(d, "size"):
        d.size = float(args["size"])
    o = bpy.data.objects.new(d.name, d)
    (bpy.context.collection or bpy.context.scene.collection).objects.link(o)
    o.location = _vec3(args.get("location"), "location") or (0, 0, 3)
    if args.get("rotation_deg"):
        o.rotation_euler = [math.radians(x) for x in _vec3(args["rotation_deg"], "rotation_deg")]
    if args.get("look_at"):
        _aim(o, args["look_at"])
    return {"name": o.name, "type": t, "energy": d.energy}


def _aim(o, target):
    from mathutils import Vector
    d = Vector(_vec3(target, "look_at")) - o.location
    o.rotation_euler = d.to_track_quat('-Z', 'Y').to_euler()


def set_camera(args):
    """args: {name?, location?, look_at?: [x,y,z], lens? (mm), make_active?: true}: edits the named camera, else the
    scene camera, else creates one."""
    sc = bpy.context.scene
    o = bpy.data.objects.get(args["name"]) if args.get("name") else sc.camera
    if o is None:
        cd = bpy.data.cameras.new(args.get("name") or "Camera")
        o = bpy.data.objects.new(cd.name, cd)
        (bpy.context.collection or sc.collection).objects.link(o)
        o.location = (7, -7, 4)
        _aim(o, (0, 0, 1))
    if o.type != 'CAMERA':
        raise TypeError(f"{o.name} is not a camera")
    if args.get("location"):
        o.location = _vec3(args["location"], "location")
    if args.get("look_at"):
        _aim(o, args["look_at"])
    if args.get("lens"):
        o.data.lens = float(args["lens"])
    if args.get("make_active", True):
        sc.camera = o
    return {"name": o.name, "location": [round(x, 4) for x in o.location], "lens": o.data.lens, "active": sc.camera == o}


def delete(args):
    """args: {objects: [names]}"""
    gone = []
    for n in args["objects"]:
        o = _obj(n)
        bpy.data.objects.remove(o, do_unlink=True)
        gone.append(n)
    return {"deleted": gone}


def select(args):
    """args: {objects: [names], active?: name, add?: bool}"""
    if not args.get("add"):
        for o in bpy.context.view_layer.objects:
            o.select_set(False)
    for n in args["objects"]:
        _obj(n).select_set(True)
    act = args.get("active") or (args["objects"][0] if args["objects"] else None)
    if act:
        bpy.context.view_layer.objects.active = _obj(act)
    return {"selected": [o.name for o in bpy.context.selected_objects], "active": act}


def keyframe(args):
    """args: {object, property: location|rotation_euler|scale|<data path>, frame, value?: [..] or number, index?}
    Sets the value (if given) and inserts a key at that frame."""
    import math
    o = _obj(args["object"])
    prop = args["property"]
    if args.get("value") is not None:
        v = args["value"]
        if prop == "rotation_euler" and isinstance(v, (list, tuple)):
            v = [math.radians(x) for x in v]  # degrees in, like the other tools
        if args.get("index") is not None:
            getattr(o, prop)[int(args["index"])] = v
        else:
            o.path_resolve(prop)  # validates the path
            setattr(o, prop, v) if "." not in prop else exec_path(o, prop, v)
    ok = o.keyframe_insert(data_path=prop, frame=float(args["frame"]), index=int(args.get("index", -1)))
    return {"object": o.name, "property": prop, "frame": args["frame"], "inserted": bool(ok)}


def exec_path(o, path, v):
    owner_path, attr = path.rsplit(".", 1)
    setattr(o.path_resolve(owner_path), attr, v)


def set_frame_range(args):
    """args: {start?, end?, fps?, current?}"""
    sc = bpy.context.scene
    if args.get("start") is not None:
        sc.frame_start = int(args["start"])
    if args.get("end") is not None:
        sc.frame_end = int(args["end"])
    if args.get("fps") is not None:
        fps = float(args["fps"])
        if not fps > 0:
            raise ValueError(f"fps must be above 0, not {args['fps']}")
        # Blender's rate is fps / fps_base: a base left over from an NTSC file (1.001) would skew the new rate
        sc.render.fps = max(1, round(fps))
        sc.render.fps_base = sc.render.fps / fps
    if args.get("current") is not None:
        sc.frame_set(int(args["current"]))
    return {"start": sc.frame_start, "end": sc.frame_end, "fps": round(sc.render.fps / sc.render.fps_base, 3),
            "current": sc.frame_current}


COMMANDS = {
    "transform": (transform, "edit"),
    "set_material": (set_material, "edit"),
    "add_object": (add_object, "edit"),
    "add_light": (add_light, "edit"),
    "set_camera": (set_camera, "edit"),
    "delete": (delete, "edit"),
    "select": (select, "edit"),
    "keyframe": (keyframe, "edit"),
    "set_frame_range": (set_frame_range, "edit"),
    "approve_spend": (approve_spend, "spend"),
    "capture": (capture, "file"),
    "ext_job_start": (ext_job_start, "file"),
    "ext_job_finish": (ext_job_finish, "edit"),
    "cancel_job": (cancel_job, "file"),
    "resume_job": (resume_job, "file"),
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

STAGING = ("looks", "cine", "motion", "models", "timeline", "envgen", "fx", "export", "guard", "batch")


def reload_staging(args):
    """args: {}. Re-read the staging modules (looks, cine, motion, models) from the installed add-on on disk, so an
    update applies without restarting Blender. The panel UI and the core (link, jobs) still need a restart."""
    import importlib
    import sys
    done = []
    for name in STAGING:
        full = f"{__package__}.{name}"
        mod = sys.modules.get(full)
        mod = importlib.reload(mod) if mod else importlib.import_module(full)
        COMMANDS.update(mod.COMMANDS)
        done.append(name)
    import os
    man = os.path.join(os.path.dirname(os.path.abspath(__file__)), "blender_manifest.toml")
    ver = next((ln.split("=", 1)[1].strip().strip('"') for ln in open(man) if ln.startswith("version")), "?")
    return {"reloaded": done, "version_on_disk": ver, "commands": len(COMMANDS)}


COMMANDS["reload_staging"] = (reload_staging, "code")

# Staging commands (2026-12-18): light and looks, camera and checks, motion, models. Each module keeps its own COMMANDS.
for _mod in STAGING:
    try:
        COMMANDS.update(__import__(f"{__package__}.{_mod}", fromlist=["COMMANDS"]).COMMANDS)
    except ImportError:
        pass
