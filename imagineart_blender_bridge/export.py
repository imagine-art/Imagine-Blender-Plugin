# SPDX-License-Identifier: GPL-3.0-or-later
"""Export the scene for a game engine, the web or a 3D printer, without touching the scene.

    export_scene -> one file per call, with an engine preset (axes, units, format), a triangle budget, clean names,
                    optional texture baking, and a re-import check in a fresh headless Blender.

How it never modifies the scene: the chosen objects are evaluated (modifiers applied, instances realised as linked
copies) into NEW meshes inside a temporary scene "IA Export tmp" that is not linked to any window. Decimation, baking,
material copies and renames all happen on those copies; the exporter runs on the temporary scene through a context
override; then every copy is deleted. The only thing touched in the user's data is a name: when a clean export name
equals an existing object/mesh/material name ("Mesh_0"), that datablock is renamed for the export and renamed back in
a finally block, so the copy can carry the clean name.

Presets (Blender is Z-up, -Y forward, 1 unit = 1 m):
  unity     FBX, Y up, -Z forward, 1 unit = 1 m, scale baked in (FBX_SCALE_ALL + bake_space_transform: no 100x, no
            -90 X rotation on import)
  unreal    FBX, Z up, X forward (Blender +X stays Unreal +X), file units cm (1 m = 100 uu on import)
  roblox    FBX, Y up, -Z forward, coordinates in studs (1 stud = 0.28 m, Roblox "Units" docs); import with the 3D
            Importer's Scale Unit = Stud. 20,000 triangles per mesh (Roblox "Mesh specifications"); 2,048 studs per axis
  godot     GLB (Godot 4 imports glTF natively; no Draco: Godot cannot read it)
  gltf      GLB or .gltf (+ .bin/textures beside it)
  fbx       FBX, Blender's defaults (Y up, -Z forward), textures embedded
  usd       .usd/.usda/.usdc (textures written to a textures/ folder beside it) or .usdz (packed)
  web       GLB with Draco compression (meshopt with compression="meshopt"); falls back to none if unavailable
  print_stl binary STL in millimetres (real size, slicers read mm), checked for non-manifold edges
"""
import json
import os
import re
import subprocess
import tempfile

import bpy

STUD = 0.28  # metres per Roblox stud (create.roblox.com/docs/physics/units)
TMP_SCENE = "IA Export tmp"
HOLD = ".ia-export-hold"
GEOM = {'MESH', 'CURVE', 'FONT', 'SURFACE', 'META'}

# fmt: format; ext: allowed extensions; per_object: default tri cap per mesh; up/forward/units: for the reply;
# reimport: the size Blender's own importer sees per metre of the scene (verified by the re-import check).
PRESETS = {
    "unity": {"fmt": "fbx", "ext": (".fbx",), "up": "+Y", "forward": "-Z", "units": "1 unit = 1 m", "reimport": 1.0,
              "fbx": {"axis_forward": '-Z', "axis_up": 'Y', "global_scale": 1.0, "apply_unit_scale": True,
                      "apply_scale_options": 'FBX_SCALE_ALL', "bake_space_transform": True}},
    "unreal": {"fmt": "fbx", "ext": (".fbx",), "up": "+Z", "forward": "+X", "units": "cm (1 m = 100 uu)", "reimport": 1.0,
               "fbx": {"axis_forward": 'Y', "axis_up": 'Z', "global_scale": 1.0, "apply_unit_scale": True,
                       "apply_scale_options": 'FBX_SCALE_NONE', "bake_space_transform": False}},
    "roblox": {"fmt": "fbx", "ext": (".fbx",), "up": "+Y", "forward": "-Z", "units": "studs (1 stud = 0.28 m)",
               "per_object": 20000, "max_extent": 2048.0, "reimport": 1.0 / STUD,
               "fbx": {"axis_forward": '-Z', "axis_up": 'Y', "global_scale": 1.0 / STUD, "apply_unit_scale": True,
                       "apply_scale_options": 'FBX_SCALE_ALL', "bake_space_transform": True}},
    "godot": {"fmt": "gltf", "ext": (".glb", ".gltf"), "up": "+Y", "forward": "+Z (glTF)", "units": "1 unit = 1 m",
              "reimport": 1.0, "compression": "none"},
    "gltf": {"fmt": "gltf", "ext": (".glb", ".gltf"), "up": "+Y", "forward": "+Z (glTF)", "units": "1 unit = 1 m",
             "reimport": 1.0, "compression": "none"},
    "fbx": {"fmt": "fbx", "ext": (".fbx",), "up": "+Y", "forward": "-Z", "units": "1 unit = 1 m", "reimport": 1.0,
            "fbx": {"axis_forward": '-Z', "axis_up": 'Y', "global_scale": 1.0, "apply_unit_scale": True,
                    "apply_scale_options": 'FBX_SCALE_NONE', "bake_space_transform": False}},
    "usd": {"fmt": "usd", "ext": (".usd", ".usda", ".usdc", ".usdz"), "up": "+Z", "forward": "-Y",
            "units": "metres (metersPerUnit 1)", "reimport": 1.0},
    "web": {"fmt": "gltf", "ext": (".glb",), "up": "+Y", "forward": "+Z (glTF)", "units": "1 unit = 1 m",
            "reimport": 1.0, "compression": "draco"},
    "print_stl": {"fmt": "stl", "ext": (".stl",), "up": "+Z", "forward": "+Y", "units": "millimetres",
                  "reimport": 1000.0, "print": True},
}
ENGINE_PRESETS = {"unity", "unreal", "roblox", "godot", "gltf", "fbx", "usd", "web"}


# ---------------------------------------------------------------- helpers
def _near(name, names):
    import difflib
    m = difflib.get_close_matches(name or "", list(names), n=3)
    return f" (did you mean {m}?)" if m else ""


def clean_name(name, taken):
    """Engine-safe name: letters, digits and _ only, no Blender .001 suffix, never starting with a digit, unique."""
    base = re.sub(r"\.\d{3}$", "", name or "")
    base = re.sub(r"[^A-Za-z0-9_]+", "_", base).strip("_") or "Object"
    if base[0].isdigit():
        base = "M_" + base
    n, k = base, 2
    while n.lower() in taken:
        n, k = f"{base}_{k}", k + 1
    taken.add(n.lower())
    return n


def _tris(me):
    me.calc_loop_triangles()
    return len(me.loop_triangles)


def _bbox(objs):
    lo, hi = [1e30] * 3, [-1e30] * 3
    for o in objs:
        mw = o.matrix_world
        for v in o.data.vertices:
            p = mw @ v.co
            for i in range(3):
                lo[i], hi[i] = min(lo[i], p[i]), max(hi[i], p[i])
    return [round(hi[i] - lo[i], 4) for i in range(3)] if objs and lo[0] < 1e29 else [0, 0, 0]


def _pick(args):
    """The objects to export: names given, else the selected geometry, else every visible geometry object.
    Empties that instance a collection come along when picked by name or selected."""
    vl = bpy.context.view_layer
    names = args.get("objects")
    if names:
        if isinstance(names, str):
            names = [names]
        out = []
        for n in names:
            o = bpy.data.objects.get(n)
            if o is None:
                raise KeyError(f"no object named {n!r}" + _near(n, (x.name for x in bpy.data.objects)))
            out.append(o)
        return out, "named"
    sel = [o for o in vl.objects if o.select_get() and (o.type in GEOM or o.instance_type == 'COLLECTION')]
    if sel:
        return sel, "selection"
    return [o for o in vl.objects if o.visible_get() and o.type in GEOM], "all visible"


class _Holds:
    """Temporary renames of the user's datablocks so a copy can carry the clean name; always undone."""
    def __init__(self):
        self.held = []

    def claim(self, coll, name):
        o = coll.get(name)
        if o is not None:
            old = o.name
            o.name = old + HOLD
            self.held.append((o, old))

    def release(self):
        for o, old in reversed(self.held):
            try:
                o.name = old
            except ReferenceError:
                pass
        self.held = []


# ---------------------------------------------------------------- materials
def _bsdf(mat):
    if not (mat and mat.use_nodes and mat.node_tree):
        return None
    out = next((n for n in mat.node_tree.nodes if n.type == 'OUTPUT_MATERIAL' and n.is_active_output), None)
    if out and out.inputs[0].links:
        n = out.inputs[0].links[0].from_node
        if n.type == 'BSDF_PRINCIPLED':
            return n
    return next((n for n in mat.node_tree.nodes if n.type == 'BSDF_PRINCIPLED'), None)


def _color_source(mat):
    """'none' (flat colour), 'image' (an Image Texture straight into Base Color), 'procedural' (anything else),
    'no_bsdf' (no Principled BSDF: engines will see a default material)."""
    b = _bsdf(mat)
    if b is None:
        return "no_bsdf"
    s = b.inputs["Base Color"]
    if not s.links:
        return "none"
    n = s.links[0].from_node
    return "image" if n.type == 'TEX_IMAGE' and n.image else "procedural"


def _images(mat):
    if not (mat and mat.use_nodes and mat.node_tree):
        return []
    return [n.image for n in mat.node_tree.nodes if n.type == 'TEX_IMAGE' and n.image]


def _image_missing(img):
    if img.packed_file or img.source in {'GENERATED', 'VIEWER'}:
        return False
    if img.has_data:
        return False
    p = bpy.path.abspath(img.filepath, library=img.library)
    return not (p and os.path.exists(p))


# ---------------------------------------------------------------- copies
def _copy_geometry(picked, apply_mods):
    """[(source label, mesh copy, matrix_world, material list)] with linked copies for instances, and the picked
    objects that gave at least one of them."""
    dg = bpy.context.evaluated_depsgraph_get()
    cache, out, used = {}, [], set()
    chosen = {o.original for o in picked}

    def mats_of(ev):
        return [s.material for s in ev.material_slots]

    def mesh_for(ev, key):
        if key not in cache:
            if apply_mods:
                me = bpy.data.meshes.new_from_object(ev, preserve_all_data_layers=True, depsgraph=dg)
            else:
                me = bpy.data.meshes.new_from_object(ev.original)
            cache[key] = me
        return cache[key]

    for inst in dg.object_instances:
        ob = inst.object
        if inst.is_instance:
            par = inst.parent.original if inst.parent else None
            if par not in chosen or ob.type not in GEOM:
                continue
            used.add(par)
            key = ("i", ob.data.as_pointer() if ob.data else ob.original.name, apply_mods)
            out.append((f"{par.name}/{ob.original.name}", mesh_for(ob, key), inst.matrix_world.copy(), mats_of(ob)))
        else:
            if ob.original not in chosen or ob.type not in GEOM:
                continue
            used.add(ob.original)
            key = ("o", ob.original.name, apply_mods)
            out.append((ob.original.name, mesh_for(ob, key), ob.matrix_world.copy(), mats_of(ob)))
    return out, used


def _why_left_out(o):
    """Why a picked object gave nothing to export, in words that say what to do about it."""
    if bpy.context.view_layer.objects.get(o.name) is not o:
        return "is not in this scene's view layer (or its collection is excluded)"
    if not o.visible_get():
        return "is hidden: show it in the viewport first"
    if o.children:
        return f"has no geometry of its own ({o.type.lower()}): name its children instead"
    return f"has no geometry ({o.type.lower()})"


def _decimate(tmp, obj, ratio):
    m = obj.modifiers.new("IA Export Decimate", 'DECIMATE')
    m.ratio = max(0.001, min(1.0, ratio))
    m.use_collapse_triangulate = True
    vl = tmp.view_layers[0]
    vl.update()
    dg = vl.depsgraph
    new = bpy.data.meshes.new_from_object(obj.evaluated_get(dg), preserve_all_data_layers=True, depsgraph=dg)
    obj.modifiers.remove(m)
    return new


def _swap_mesh(tmp, items, old, ratio, made_meshes):
    """Decimate one export mesh (a copy) and point every placed copy that uses it at the result."""
    first = next(it for it in items if it["mesh"] is old)
    new = _decimate(tmp, bpy.data.objects[first["name"]], ratio)
    nm = old.name
    for it in items:
        if it["mesh"] is old:
            bpy.data.objects[it["name"]].data = new
            it["mesh"] = new
    made_meshes[:] = [m for m in made_meshes if m is not old]
    bpy.data.meshes.remove(old)
    new.name = nm
    made_meshes.append(new)


def _ensure_uv(tmp, obj):
    if obj.data.uv_layers:
        return False
    obj.data.uv_layers.new(name="UVMap")
    vl = tmp.view_layers[0]
    with bpy.context.temp_override(scene=tmp, view_layer=vl, active_object=obj, object=obj, selected_objects=[obj],
                                   selected_editable_objects=[obj]):
        obj.select_set(True, view_layer=vl)
        vl.objects.active = obj
        bpy.ops.object.mode_set(mode='EDIT')
        bpy.ops.mesh.select_all(action='SELECT')
        bpy.ops.uv.smart_project(island_margin=0.02)
        bpy.ops.object.mode_set(mode='OBJECT')
    return True


def _bake_base_color(tmp, obj, mat, path, size):
    """Bake the material's Base Color (diffuse colour only, no light) to a PNG and wire it in; on the copy only."""
    vl = tmp.view_layers[0]
    tmp.render.engine = 'CYCLES'
    tmp.cycles.samples = 1
    tmp.cycles.device = 'CPU'
    img = bpy.data.images.new(os.path.basename(path), size, size, alpha=False)
    nt = mat.node_tree
    node = nt.nodes.new('ShaderNodeTexImage')
    node.name = "IA Export Bake"
    node.image = img
    for n in nt.nodes:
        n.select = False
    node.select = True
    nt.nodes.active = node
    tmp.render.bake.use_pass_direct = False
    tmp.render.bake.use_pass_indirect = False
    tmp.render.bake.use_pass_color = True
    tmp.render.bake.margin = 8
    for o in vl.objects:
        o.select_set(o == obj, view_layer=vl)
    vl.objects.active = obj
    with bpy.context.temp_override(scene=tmp, view_layer=vl, active_object=obj, object=obj, selected_objects=[obj],
                                   selected_editable_objects=[obj]):
        bpy.ops.object.bake(type='DIFFUSE', pass_filter={'COLOR'}, use_clear=True, margin=8)
    img.filepath_raw = path
    img.file_format = 'PNG'
    img.save()
    b = _bsdf(mat)
    for lk in list(b.inputs["Base Color"].links):
        nt.links.remove(lk)
    nt.links.new(node.outputs["Color"], b.inputs["Base Color"])
    return img


# ---------------------------------------------------------------- exporters
def _run_exporter(p, fmt, path, tmp, objs, compression):
    vl = tmp.view_layers[0]
    for o in vl.objects:
        o.select_set(o in objs, view_layer=vl)
    vl.objects.active = objs[0]
    ov = dict(scene=tmp, view_layer=vl, active_object=objs[0], object=objs[0], selected_objects=list(objs),
              selected_editable_objects=list(objs))
    warns = []
    with bpy.context.temp_override(**ov):
        if fmt == "fbx":
            bpy.ops.export_scene.fbx(filepath=path, check_existing=False, use_selection=True, object_types={'MESH'},
                                     use_mesh_modifiers=False, mesh_smooth_type='FACE', use_tspace=True,
                                     add_leaf_bones=False, path_mode='COPY', embed_textures=True, **p["fbx"])
        elif fmt == "gltf":
            kw = dict(filepath=path, check_existing=False, use_selection=True, use_active_scene=True,
                      export_format='GLB' if path.lower().endswith(".glb") else 'GLTF_SEPARATE',
                      export_yup=True, export_apply=False, export_cameras=False, export_lights=False,
                      export_animations=False, export_extras=False)
            if compression == "draco":
                kw.update(export_draco_mesh_compression_enable=True, export_draco_mesh_compression_level=6)
            elif compression == "meshopt":
                kw.update(export_meshopt_compression_enable=True)
            try:
                bpy.ops.export_scene.gltf(**kw)
            except Exception as e:  # the compression library is missing on this build: write it uncompressed
                if compression in ("draco", "meshopt"):
                    warns.append(f"{compression} compression unavailable ({str(e)[:120]}); wrote uncompressed")
                    kw = {k: v for k, v in kw.items() if "draco" not in k and "meshopt" not in k}
                    if os.path.exists(path):
                        os.remove(path)
                    bpy.ops.export_scene.gltf(**kw)
                else:
                    raise
        elif fmt == "usd":
            bpy.ops.wm.usd_export(filepath=path, check_existing=False, selected_objects_only=True, export_animation=False,
                                  export_materials=True, generate_preview_surface=True, export_textures_mode='NEW',
                                  overwrite_textures=False, relative_paths=True, export_lights=False,
                                  export_cameras=False, convert_world_material=False, evaluation_mode='RENDER')
        elif fmt == "stl":
            bpy.ops.wm.stl_export(filepath=path, check_existing=False, export_selected_objects=True, ascii_format=False,
                                  global_scale=1000.0 * float(p.get("scale_mul", 1.0)), use_scene_unit=False,
                                  apply_modifiers=False, forward_axis='Y', up_axis='Z')
    return warns


VERIFY = r'''
import bpy, json, sys
p, fmt = sys.argv[sys.argv.index("--") + 1:][:2]
bpy.ops.wm.read_factory_settings(use_empty=True)
if fmt == "fbx": bpy.ops.import_scene.fbx(filepath=p)
elif fmt == "gltf": bpy.ops.import_scene.gltf(filepath=p)
elif fmt == "usd": bpy.ops.wm.usd_import(filepath=p)
else: bpy.ops.wm.stl_import(filepath=p)
bpy.context.view_layer.update()
ms = [o for o in bpy.data.objects if o.type == 'MESH']
lo, hi, tris = [1e30]*3, [-1e30]*3, 0
for o in ms:
    o.data.calc_loop_triangles(); tris += len(o.data.loop_triangles)
    for v in o.data.vertices:
        q = o.matrix_world @ v.co
        for i in range(3): lo[i], hi[i] = min(lo[i], q[i]), max(hi[i], q[i])
imgs = [i for i in bpy.data.images if i.type == 'IMAGE']
print("IAX " + json.dumps({"meshes": len(ms), "tris": tris, "names": sorted(o.name for o in ms)[:50],
      "size": [round(hi[i]-lo[i], 4) for i in range(3)] if ms else [0,0,0],
      "materials": len(bpy.data.materials), "images": len(imgs),
      "images_ok": sum(1 for i in imgs if i.has_data or i.size[0] > 0)}))
'''


def verify_file(path, fmt, timeout=180):
    """Import the written file in a fresh headless Blender (no add-ons, no user prefs) and report what it holds."""
    fd, script = tempfile.mkstemp(suffix="_ia_verify.py")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(VERIFY)
        r = subprocess.run([bpy.app.binary_path, "-b", "--factory-startup", "--python", script, "--", path, fmt],
                           capture_output=True, text=True, timeout=timeout)
        line = next((ln for ln in r.stdout.splitlines() if ln.startswith("IAX ")), None)
        if not line:
            return {"ok": False, "error": (r.stderr or r.stdout)[-400:]}
        d = json.loads(line[4:])
        d["ok"] = d["meshes"] > 0
        return d
    except (OSError, subprocess.SubprocessError) as e:
        return {"ok": False, "error": str(e)[:300]}
    finally:
        os.remove(script)


def _non_manifold(me):
    import bmesh
    bm = bmesh.new()
    bm.from_mesh(me)
    n = sum(1 for e in bm.edges if not e.is_manifold)
    bm.free()
    return n


# ---------------------------------------------------------------- the command
def export_scene(args):
    """args: {file (absolute, new), preset, objects?: [names], apply_modifiers?: true, tri_budget?: int (total) |
    {"total": n} | {"per_object": n}, bake_textures?: false, bake_size?: 1024, compression?: "draco"|"meshopt"|"none"
    (gltf-family presets), scale?: 1.0 (extra multiplier), verify?: true}"""
    path = args.get("file") or ""
    preset = args.get("preset") or ""
    if preset not in PRESETS:
        raise ValueError(f"unknown preset {preset!r}: one of {sorted(PRESETS)}" + _near(preset, PRESETS))
    p = dict(PRESETS[preset])
    if not os.path.isabs(path):
        raise ValueError(f"file must be an absolute path, got {path!r}")
    ext = os.path.splitext(path)[1].lower()
    if ext not in p["ext"]:
        raise ValueError(f"preset {preset} writes {'/'.join(p['ext'])}, not {ext or 'no extension'}: "
                         f"name the file like {os.path.splitext(path)[0]}{p['ext'][0]}")
    if os.path.exists(path):
        raise FileExistsError(f"{path} exists: exports never overwrite, pick a new name (_v002)")
    out_dir = os.path.dirname(path)
    os.makedirs(out_dir, exist_ok=True)
    fmt = p["fmt"]
    scale = float(args.get("scale", 1.0) or 1.0)
    if fmt == "fbx" and scale != 1.0:
        p["fbx"] = dict(p["fbx"], global_scale=p["fbx"]["global_scale"] * scale)
    p["scale_mul"] = scale
    compression = args.get("compression") or p.get("compression", "none")
    if compression not in ("draco", "meshopt", "none"):
        raise ValueError("compression must be draco, meshopt or none")
    if fmt != "gltf":
        compression = "none"
    if preset == "godot" and compression == "draco":
        raise ValueError("Godot cannot read Draco-compressed glTF: leave compression out (or use meshopt)")
    apply_mods = bool(args.get("apply_modifiers", True))
    bake = bool(args.get("bake_textures", False))
    bake_size = int(args.get("bake_size", 1024))
    budget = args.get("tri_budget")
    per_obj, total = p.get("per_object"), None
    if isinstance(budget, (int, float)) and budget:
        total = int(budget)
    elif isinstance(budget, dict):
        per_obj = int(budget["per_object"]) if budget.get("per_object") else per_obj
        total = int(budget["total"]) if budget.get("total") else None
    elif budget not in (None, 0):
        raise ValueError('tri_budget is a number (total) or {"total": n} / {"per_object": n}')

    picked, how = _pick(args)
    if not picked:
        raise RuntimeError("nothing to export: no visible mesh objects (select some or pass objects)")

    before_files = set(os.listdir(out_dir))
    warnings, items, written = [], [], []
    holds = _Holds()
    stale = bpy.data.scenes.get(TMP_SCENE)
    if stale is not None:
        bpy.data.scenes.remove(stale)
    tmp = bpy.data.scenes.new(TMP_SCENE)
    made_objs, made_meshes, made_mats, made_imgs = [], [], [], []
    try:
        geo, used = _copy_geometry(picked, apply_mods)
        left_out = [f"{o.name} {_why_left_out(o)}" for o in dict.fromkeys(picked) if o not in used]
        made_meshes += list({id(g[1]): g[1] for g in geo}.values())
        if not geo:
            raise RuntimeError("the picked objects have no geometry to export: " + "; ".join(left_out[:20]))
        warnings += [f"not exported: {why}" for why in left_out[:20]]
        if len(left_out) > 20:
            warnings.append(f"not exported: {len(left_out) - 20} more objects")
        # clean, unique names (objects, meshes, materials), holding any user datablock already named that
        taken_o, taken_m = set(), set()
        mat_copy = {}
        for src, me, mw, mats in geo:
            nm = clean_name(src.replace("/", "_"), taken_o)
            holds.claim(bpy.data.objects, nm)
            ob = bpy.data.objects.new(nm, me)
            ob.name = nm
            ob.matrix_world = mw
            tmp.collection.objects.link(ob)
            made_objs.append(ob)
            items.append({"name": nm, "source": src, "mesh": me})
            for i, m in enumerate(mats[:len(me.materials)] if me.materials else []):
                if m is None:
                    continue
                if m not in mat_copy:
                    mn = clean_name(m.name, taken_m)
                    holds.claim(bpy.data.materials, mn)
                    c = m.copy()
                    c.name = mn
                    mat_copy[m] = c
                    made_mats.append(c)
                me.materials[i] = mat_copy[m]
        # meshes: name each after its first user
        seen = set()
        for it in items:
            me = it["mesh"]
            if id(me) in seen:
                continue
            seen.add(id(me))
            holds.claim(bpy.data.meshes, it["name"])
            me.name = it["name"]

        # triangle budget: per unique mesh (engines limit per mesh), then a total across every placed copy
        tri0 = {id(it["mesh"]): _tris(it["mesh"]) for it in items}
        for it in items:
            it["tris_before"] = tri0[id(it["mesh"])]
        users = {}
        for it in items:
            users.setdefault(id(it["mesh"]), []).append(it)
        tmp.view_layers[0].update()
        for mid, its in users.items():
            t = tri0[mid]
            if per_obj and t > per_obj:
                _swap_mesh(tmp, items, its[0]["mesh"], per_obj / t * 0.98, made_meshes)  # collapse lands a bit over
        if total:
            cur = sum(_tris(it["mesh"]) for it in items)
            if cur > total:
                for me in list({id(it["mesh"]): it["mesh"] for it in items}.values()):
                    _swap_mesh(tmp, items, me, total / cur * 0.98, made_meshes)

        # materials: report image problems, bake procedural colour when asked (engines only read image textures)
        baked = []
        if fmt != "stl":
            mats_used = {}
            for it in items:
                ob = bpy.data.objects[it["name"]]
                for m in ob.data.materials:
                    if m:
                        mats_used.setdefault(m, []).append(ob)
            for m, obs in mats_used.items():
                for img in _images(m):
                    if _image_missing(img):
                        warnings.append(f"material {m.name}: texture {img.name} is missing on disk ({img.filepath})")
                src = _color_source(m)
                if src == "no_bsdf":
                    warnings.append(f"material {m.name} has no Principled BSDF: engines will show a default material")
                elif src == "procedural":
                    if not bake:
                        warnings.append(f"material {m.name}: colour comes from nodes, engines will see a flat colour; "
                                        f"pass bake_textures=true")
                        continue
                    stem = os.path.splitext(os.path.basename(path))[0]
                    for k, ob in enumerate({o.data.name: o for o in obs}.values()):  # one bake per mesh
                        mm = m if k == 0 else m.copy()
                        if k:
                            made_mats.append(mm)
                            ob.data.materials[[x for x in ob.data.materials].index(m)] = mm
                        if _ensure_uv(tmp, ob):
                            warnings.append(f"{ob.name} had no UVs: smart-projected on the export copy")
                        png = os.path.join(out_dir, f"{stem}_{ob.name}_{m.name}_basecolor.png")
                        if os.path.exists(png):
                            raise FileExistsError(f"{png} exists: pick a new export name")
                        made_imgs.append(_bake_base_color(tmp, ob, mm, png, bake_size))
                        baked.append(png)

        # per-object reports and preset limits
        objs = [bpy.data.objects[it["name"]] for it in items]
        k = p["reimport"] * scale if fmt != "stl" else 1000.0 * scale
        for it in items:
            me = it["mesh"]
            it["tris"] = _tris(me)
        for it, ob in zip(items, objs):
            t = it["tris"]
            if per_obj and t > per_obj:
                warnings.append(f"{it['name']}: {t} triangles, over the {per_obj} per-mesh limit after decimation")
            if p.get("max_extent"):
                ext_ = max(_bbox([ob])) * k
                if ext_ > p["max_extent"]:
                    warnings.append(f"{it['name']}: {ext_:.0f} studs long, over Roblox's {p['max_extent']:.0f}-stud MeshPart limit")
        if p.get("print"):
            done = set()
            for it in items:
                if id(it["mesh"]) in done:
                    continue
                done.add(id(it["mesh"]))
                nm_e = _non_manifold(it["mesh"])
                it["non_manifold_edges"] = nm_e
                if nm_e:
                    warnings.append(f"{it['name']}: {nm_e} non-manifold edges (holes or open shells): a slicer may "
                                    f"fail or print it hollow; make it watertight (Remesh / 3D-Print Toolbox) first")
        total_tris = sum(it["tris"] for it in items)
        if total and total_tris > total * 1.02:
            warnings.append(f"{total_tris} triangles total, over the {total} budget")
        size_scene = _bbox(objs)

        warnings += _run_exporter(p, fmt, path, tmp, objs, compression)
        if not os.path.exists(path):
            raise RuntimeError(f"the {fmt} exporter wrote nothing to {path}")
    finally:
        for o in made_objs:
            try:
                bpy.data.objects.remove(o, do_unlink=True)
            except ReferenceError:
                pass
        for coll, made in ((bpy.data.meshes, made_meshes), (bpy.data.materials, made_mats), (bpy.data.images, made_imgs)):
            for d in made:
                try:
                    coll.remove(d)
                except (ReferenceError, RuntimeError):
                    pass
        try:
            bpy.data.scenes.remove(tmp)
        except ReferenceError:
            pass
        holds.release()

    written = sorted(os.path.join(out_dir, f) for f in set(os.listdir(out_dir)) - before_files)
    res = {"file": path, "preset": preset, "format": fmt, "picked": how, "files": written,
           "objects": [{"name": it["name"], "source": it["source"], "tris": it["tris"], "tris_before": it["tris_before"],
                        **({"non_manifold_edges": it["non_manifold_edges"]} if "non_manifold_edges" in it else {})}
                       for it in items][:200],
           "count": len(items), "tris": total_tris, "size_m": size_scene, "up": p["up"], "forward": p["forward"],
           "units": p["units"], "compression": compression, "baked": baked,
           "mb": round(os.path.getsize(path) / 1e6, 3), "warnings": warnings}
    if len(items) > 200:
        res["objects_note"] = f"first 200 of {len(items)}"
    if args.get("verify", True):
        v = verify_file(path, fmt)
        if v.get("ok"):
            want = [round(s * k, 3) for s in size_scene]
            v["expected_size"] = want
            v["size_ok"] = all(abs(a - b) <= max(0.02 * b, 1e-3) for a, b in zip(v["size"], want))
            v["tris_ok"] = abs(v["tris"] - total_tris) <= max(4, 0.01 * total_tris)
            if not v["size_ok"]:
                warnings.append(f"re-import size {v['size']} differs from the expected {want}")
            if not v["tris_ok"]:
                warnings.append(f"re-import has {v['tris']} triangles, expected {total_tris}")
        else:
            warnings.append(f"re-import check failed: {v.get('error', 'no meshes')}")
        res["reimport"] = v
    return res


COMMANDS = {"export_scene": (export_scene, "file")}
