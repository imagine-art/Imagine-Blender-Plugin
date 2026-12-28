# SPDX-License-Identifier: GPL-3.0-or-later
"""Generation jobs: build the request from a catalog feature, run it on ImagineArt (through the bridge) off the main thread, download the result,
then bring it into the scene on the main thread. History is kept in <state>/history.json.

Start a job only from the main thread (it may capture the viewport). Results never overwrite files.
"""
import json
import os
import queue
import re
import threading
import time
import uuid

import bpy

from . import catalog, link, paths
from .providers import ProviderError, data_uri, download

jobs = {}  # id -> job dict (newest last by insertion)
_done = queue.Queue()  # job ids finished off-thread, waiting for import on the main thread
_lock = threading.Lock()
HISTORY_MAX = 200


def adopt(path, group):
    """Files the agent downloaded into the state folder move into the project (beside the .blend, imagineart/<group>/)
    so the work travels with the file. Returns the new path (never overwrites)."""
    import shutil
    dl = os.path.join(link.state_dir(), "downloads")
    if not os.path.abspath(path).startswith(os.path.abspath(dl) + os.sep):
        return path
    d = os.path.join(output_dir(), group)
    os.makedirs(d, exist_ok=True)
    dest = os.path.join(d, os.path.basename(path))
    base, ext = os.path.splitext(dest)
    n = 1
    while os.path.exists(dest):
        dest = f"{base}_{n}{ext}"
        n += 1
    shutil.move(path, dest)
    return dest


GROUP_OF = {"model": "model3d", "image_plane": "image", "video_plane": "video", "hdri": "environment",
            "material": "material", "backdrop": "environment", "cutout": "cutout", "sound": "audio",
            "facade": "material", "cutout_video": "cutout"}


def output_dir():
    if bpy.data.filepath:
        return os.path.join(os.path.dirname(bpy.data.filepath), "imagineart")
    return os.path.join(link.state_dir(), "outputs")


def _history_file():
    return os.path.join(link.state_dir(), "history.json")


def _save_history():
    try:
        os.makedirs(link.state_dir(), exist_ok=True)
        keep = [{k: v for k, v in j.items() if not k.startswith("_")} for j in list(jobs.values())[-HISTORY_MAX:]]
        tmp = _history_file() + ".tmp"
        with open(tmp, "w") as f:
            json.dump(keep, f, indent=1, default=str)
        os.replace(tmp, _history_file())
    except OSError:
        pass


def load_history():
    try:
        with open(_history_file()) as f:
            for j in json.load(f):
                jobs.setdefault(j["id"], j)
    except (OSError, ValueError, KeyError):
        pass


def _get(obj, path):
    """'images[0].url' style lookup; returns None when missing."""
    for part in re.findall(r"[^.\[\]]+|\[\d+\]", path):
        if part.startswith("["):
            i = int(part[1:-1])
            obj = obj[i] if isinstance(obj, list) and len(obj) > i else None
        else:
            obj = obj.get(part) if isinstance(obj, dict) else None
        if obj is None:
            return None
    return obj


def capture(view):
    """Main thread: viewport or camera to a PNG for use as an input image."""
    from . import commands
    d = os.path.join(link.state_dir(), "captures")
    os.makedirs(d, exist_ok=True)
    f = os.path.join(d, f"{view}_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:4]}.png")
    commands.screenshot({"file": f, "view": view, "percentage": 100})
    return f


def export_selection():
    """Main thread: the selected objects as a GLB (the input for retexture, remesh, rig)."""
    sel = [o for o in bpy.context.selected_objects if o.type == 'MESH']
    if not sel:
        raise ValueError("select the mesh to use first")
    d = os.path.join(link.state_dir(), "captures")
    os.makedirs(d, exist_ok=True)
    f = os.path.join(d, f"selection_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:4]}.glb")
    bpy.ops.export_scene.gltf(filepath=f, use_selection=True, export_format='GLB', export_apply=True)
    return f


def build_args(feature, prompt="", images=(), params=None, mesh=None, to_url=None):
    """to_url(path) turns a local file into something the provider accepts (upload URL or data: URI)."""
    to_url = to_url or data_uri
    inp = feature.get("inputs", {})
    args = dict(feature.get("defaults", {}))
    if prompt:
        if not inp.get("prompt"):
            raise ValueError(f"{feature['label']} takes no prompt")
        tpl = feature.get("prompt_template")
        args[inp["prompt"]] = tpl.format(prompt=prompt) if tpl else prompt
    elif inp.get("prompt_required"):
        raise ValueError(f"{feature['label']} needs a prompt")
    if images:
        field = inp.get("image") or inp.get("images")
        if not field:
            raise ValueError(f"{feature['label']} takes no image input")
        images = list(images)[: inp.get("max_images", 10)]
        uris = [to_url(p) for p in images]
        args[field] = uris if inp.get("images") else uris[0]
    elif inp.get("image_required"):
        raise ValueError(f"{feature['label']} needs an input image")
    if images and len(images) < inp.get("min_images", 1):
        raise ValueError(f"{feature['label']} needs at least {inp['min_images']} images")
    if inp.get("prompt_or_image") and not prompt and not images:
        raise ValueError(f"{feature['label']} needs a prompt, an input image, or both")
    params = dict(params or {})
    preset = params.pop("preset", None)
    videos = params.pop("_video_files", None)
    if videos:
        if not inp.get("videos"):
            raise ValueError(f"{feature['label']} takes no video input")
        args[inp["videos"]] = [to_url(p) for p in videos]
    if inp.get("mesh"):
        if not mesh:
            raise ValueError(f"{feature['label']} needs a mesh (select one)")
        args[inp["mesh"]] = to_url(mesh)
    knobs = feature.get("knobs", {})
    for k, v in (params or {}).items():
        if v in (None, ""):
            continue
        if k == knobs.get("duration") and feature.get("duration_is_string"):
            v = str(v)
        args[k] = v
    # per-model defaults (e.g. Meshy simplified to a scene-friendly mesh); the caller's own values win
    model = args.get("model")
    md = dict((feature.get("model_defaults") or {}).get(model) or {})
    if preset not in (None, ""):  # a quality preset replaces the default settings for this model
        presets = feature.get("presets") or {}
        if preset not in presets:
            raise ValueError(f"{feature['label']} has no preset {preset!r}" + (
                f": one of {', '.join(presets)}" + _did_you_mean(preset, presets) if presets else " (it takes none)"))
        md["settings"] = dict((presets[preset].get("settings") or {}).get(model) or {})
    if "settings" in args or "settings" in md:
        mine = args.get("settings")
        if mine is not None and not isinstance(mine, dict):
            raise ValueError(f"params.settings must be an object of setting: value, not {type(mine).__name__}")
        _check_settings(feature, model, mine or {})
        merged = {k: v for k, v in {**md.get("settings", {}), **(mine or {})}.items() if v is not None}
        md.pop("settings", None)
        args.pop("settings", None)
        if merged:
            args["settings"] = merged
    for k, v in md.items():
        if isinstance(v, dict):
            args[k] = {**v, **(args.get(k) or {})}
        else:
            args.setdefault(k, v)
    return args


def _did_you_mean(word, names):
    import difflib
    near = difflib.get_close_matches(str(word), [str(n) for n in names], n=1, cutoff=0.5)
    return f" (did you mean {near[0]!r}?)" if near else ""


def _check_settings(feature, model, settings):
    """Refuse a setting the chosen model doesn't have, or a value it can't take. A model missing from the feature's
    settings_schema (new on the server) passes through unchecked. A None value means 'drop it' and is allowed."""
    schema = (feature.get("settings_schema") or {}).get(model)
    if schema is None:
        return
    spec = {s["name"]: s for s in schema}
    for k, v in settings.items():
        if k not in spec:
            raise ValueError(f"{model} has no setting {k!r}{_did_you_mean(k, spec)}. Its settings: {', '.join(spec)}")
        if v is None:
            continue
        s, t = spec[k], spec[k]["type"]
        if t == "enum":
            if v not in s["choices"]:
                raise ValueError(f"{model} {k} can't be {v!r}{_did_you_mean(v, s['choices'])}: "
                                 f"one of {', '.join(s['choices'])}")
            continue
        ok = (isinstance(v, bool) if t == "bool" else
              isinstance(v, int) and not isinstance(v, bool) if t == "int" else
              isinstance(v, (int, float)) and not isinstance(v, bool))
        if not ok:
            want = {"bool": "true or false", "int": "a whole number", "float": "a number"}[t]
            raise ValueError(f"{model} {k} takes {want}, not {v!r}")
        if s.get("min") is not None and v < s["min"] or s.get("max") is not None and v > s["max"]:
            rng = f"{s.get('min', '')} to {s.get('max', '')}" if s.get("max") is not None else f"at least {s['min']}"
            raise ValueError(f"{model} {k} is {v}: it takes {rng}")


def start(feature_id, prompt="", image_files=(), source=None, params=None, origin="user", on_done=None, place=None,
          extra=None):
    """Main thread. source: None | "viewport" | "camera" (captured now). Returns the job id."""
    feature = catalog.get(feature_id)
    if not getattr(bpy.app, "online_access", True):
        raise ProviderError("Blender is set to work offline: turn on Allow Online Access (Preferences > System > "
                            "Network) to generate")
    if not is_imagineart(feature):  # owner, 2026-12-17: everything goes through ImagineArt; fal is gone
        raise ProviderError(f"{feature['label']} is not an ImagineArt feature")
    if link.state.get("status") != "connected":
        raise ProviderError("not connected to ImagineArt yet: press Generate again in a moment")
    # validate first (cheap, no capture or export yet)
    probe = list(image_files) + (["<capture>"] if source in ("viewport", "camera") else [])
    build_args(feature, prompt, probe, params, "<selection>", to_url=lambda p: p)
    images = list(image_files)
    if source in ("viewport", "camera"):
        images.insert(0, capture(source))
    mesh = export_selection() if feature.get("inputs", {}).get("mesh") else None
    for f in images:
        data_uri_check(f)
    place = _scene_defaults(feature, place)
    pending_args = (prompt, images, params, mesh)
    jid = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
    job = {"id": jid, "feature": feature_id, "label": feature["label"], "group": feature["group"],
           "endpoint": feature["endpoint"], "prompt": prompt, "inputs": [os.path.basename(i) for i in images],
           "status": "queued", "origin": origin, "created": time.time(), "files": [], "imported": [],
           "outdir": output_dir(), "error": None, "_on_done": on_done, "_stop": False, "place": place,
           "input_paths": list(images), "params": dict(params or {}), **(extra or {})}  # input_paths: for Retry
    with _lock:
        jobs[jid] = job
    job["service"] = "ImagineArt"
    threading.Thread(target=_ia_worker, args=(job, feature, pending_args), daemon=True).start()
    _save_history()
    return jid


def _scene_defaults(feature, place):
    """Main thread, at start: where a scene piece goes is decided now (the selection or cursor may change while
    the job runs). Material: the selected meshes; backdrop: the scene camera; cutout: the 3D cursor; sound: the
    current frame."""
    if place is False:
        return False
    mode = feature.get("import")
    p = dict(place or {})
    if mode in ("material", "facade") and not p.get("targets") and not p.get("target"):
        p["targets"] = [o.name for o in bpy.context.selected_objects if o.type == 'MESH']
        if not p["targets"]:
            raise ValueError("select the mesh(es) the material is for, or give place.target")
    elif mode == "backdrop" and not p.get("camera") and not p.get("target"):
        if not bpy.context.scene.camera:
            raise ValueError("a backdrop needs a scene camera")
        p["camera"] = bpy.context.scene.camera.name
    elif mode in ("cutout", "cutout_video") and p.get("location") is None:
        p["location"] = list(bpy.context.scene.cursor.location)
    elif mode == "sound" and p.get("frame") is None:
        p["frame"] = bpy.context.scene.frame_current
    else:
        return place
    return p


def is_imagineart(feature):
    return feature.get("provider") == "imagineart"


def _ia_worker(job, feature, pending_args):
    """ImagineArt through the bridge: upload inputs, start the tool, follow the queued assets, download."""
    from .providers.imagineart import ImagineArtClient
    try:
        client = ImagineArtClient()
        prompt, images, params, mesh = pending_args
        if images or mesh:
            phase(job, "uploading")
        args = build_args(feature, prompt, images, params, mesh, to_url=client.upload)
        phase(job, "submitting")
        sub = client.submit(feature["tool"], args, feature.get("status_tool"))
        job["sub"] = {k: sub[k] for k in ("provider", "tool", "ids", "status_tool")}
        _save_history()  # resumable from here
        _ia_follow(job, feature, client, sub)
    except Exception as e:
        if feature.get("premium") and not job.get("_stop"):  # owner: premium features fail on free plans, no fallback
            e = ProviderError(f"{feature['label']} is a premium feature: it needs a paid ImagineArt plan. ({e})")
        _fail(job, e)
    _done.put(job["id"])


def _ia_follow(job, feature, client, sub):
    """Wait for the tool, then run the feature's chain (e.g. generate, then remove the background), each step taking
    the previous result's URL. The job keeps the step it is on, so a resume continues from there."""
    def on_status(s):
        if s != job["status"]:
            phase(job, s)
    stop = lambda: job["_stop"]
    urls = client.wait(sub, on_status=on_status, timeout=feature.get("timeout", 1800), should_stop=stop)
    chain = feature.get("chain") or []
    for i in range(int(job["sub"].get("step", 0)), len(chain)):
        st = chain[i]
        phase(job, st.get("label") or st["tool"])
        step_args = dict(st.get("args", {}))
        if st.get("prompt_template"):  # this step's prompt carries the user's words (e.g. the video of a cutout)
            step_args["prompt"] = st["prompt_template"].format(prompt=job.get("prompt") or "the subject")
        step_args[st["arg"]] = [urls[0]] if st.get("arg_list") else urls[0]
        sub = client.submit(st["tool"], step_args, st.get("status_tool"))
        job["sub"] = {**{k: sub[k] for k in ("provider", "tool", "ids", "status_tool")}, "step": i + 1}
        _save_history()
        urls = client.wait(sub, on_status=on_status, timeout=feature.get("timeout", 1800), should_stop=stop)
    _collect(job, feature, {"_urls": urls})


def _ia_resume_worker(job, feature):
    from .providers.imagineart import ImagineArtClient
    try:
        phase(job, "resumed")
        _ia_follow(job, feature, ImagineArtClient(), {**job["sub"], "done": []})
    except Exception as e:
        _fail(job, e)
    _done.put(job["id"])


def _fail(job, e):
    if job.get("_stop"):
        job["error"] = f"cancelled{'' if 'ImagineArt' not in str(e) else ' (' + str(e) + ')'}"
        phase(job, "cancelled")
    else:
        job["error"] = f"{type(e).__name__}: {e}"
        phase(job, "failed")
        from . import account
        account.note_error(job["error"])


_STATUS_TEXT = {"queued": "Starting", "submitting": "Starting", "uploading": "Uploading input", "resumed": "Generating",
                "downloading": "Downloading", "downloaded": "Placing", "done": "Done", "cancelled": "Cancelled",
                "failed": "Failed", "import failed": "Failed"}
_WAITING = {"in_queue", "queued", "pending", "waiting", "submitted", "starting"}
_WORKING = {"in_progress", "processing", "running", "generating", "started", "in progress"}


def status_text(status):
    """One plain wording for every provider's states: Starting, Uploading input, Waiting in line, Generating,
    Downloading, Placing, Done, Failed, Cancelled, or a step name (e.g. remove_background -> Remove background)."""
    s = str(status or "")
    if s in _STATUS_TEXT:
        return _STATUS_TEXT[s]
    low = s.lower().replace("-", "_")
    if low in _WAITING:
        return "Waiting in line"
    if low in _WORKING or low.replace("_", " ") in _WORKING:
        return "Generating"
    return s.replace("_", " ").capitalize() if s else "Starting"


def retry(jid):
    """Start a failed or cancelled job again with the same feature, prompt, inputs, settings and placement."""
    j = jobs.get(jid)
    if not j:
        raise KeyError(f"no job {jid}")
    files = [f for f in j.get("input_paths") or [] if os.path.isfile(f)]
    if j.get("inputs") and not files:
        raise ValueError("its input images are gone; start it again from the sidebar")
    new = start(j["feature"], j.get("prompt", ""), files, None, j.get("params") or None, origin="user", place=j.get("place"))
    j["hidden"] = True  # the new tile replaces the failed one
    _save_history()
    return new


def phase(job, status):
    """Record a status change with seconds since the job started (shown in job_status as 'phases')."""
    job["status"] = status
    job.setdefault("phases", []).append([status, round(time.time() - job["created"], 1)])


def cancel(jid):
    """Ask a running job to stop (the provider request is cancelled too). True if it was running."""
    j = jobs.get(jid)
    if j and j.get("status") not in TERMINAL and j.get("status") not in ("downloading", "downloaded"):
        j["_stop"] = True
        return True
    return False


def data_uri_check(path):
    if not os.path.isfile(path):
        raise FileNotFoundError(path)


TERMINAL = ("done", "failed", "import failed", "cancelled")


def resume(jid=None):
    """Main thread. Pick up jobs that were still running when Blender closed: those submitted to the provider are
    polled again (their results still land); those never submitted are marked failed (nothing was charged)."""
    out = []
    for j in list(jobs.values()):
        if (jid and j["id"] != jid) or j.get("status") in TERMINAL or j.get("_thread"):
            continue
        try:
            feature = catalog.get(j["feature"])
        except KeyError:
            feature = None
        if feature and j.get("sub") and j["sub"].get("provider") == "imagineart":
            j["_stop"], j["_thread"] = False, True
            j.setdefault("files", [])
            threading.Thread(target=_ia_resume_worker, args=(j, feature), daemon=True).start()
            out.append(j["id"])
        elif j.get("sub"):  # an old fal job from before 0.16 (or a removed feature): it cannot be followed
            j["error"] = "this job ran on fal or a removed feature, which the plugin no longer has"
            phase(j, "failed")
            j["finished"] = time.time()
        elif not j.get("sub"):
            j["error"] = "Blender closed before this job was submitted (nothing was charged)"
            phase(j, "failed")
            j["finished"] = time.time()
    _save_history()
    return out


def _collect(job, feature, out):
    if True:
        urls = list(out.get("_urls") or [])
        for path in [] if urls else [feature["output"]["path"], *feature["output"].get("extra", [])]:
            v = _get(out, path)
            if isinstance(v, str):
                urls.append(v)
            elif isinstance(v, list):
                urls += [x if isinstance(x, str) else (x or {}).get("url") for x in v]
        urls = [u for u in urls if u]
        if not urls:
            raise ProviderError(f"no output at {feature['output']['path']} in {str(out)[:300]}")
        phase(job, "downloading")
        ext_default = feature["output"].get("ext", "")
        for n, u in enumerate(urls):
            ext = os.path.splitext(u.split("?")[0])[1] or ext_default
            if len(ext) > 6:
                ext = ext_default
            name = f"{feature['id'].replace('.', '_')}_{job['id']}_{n}{ext}"
            dest = os.path.join(job["outdir"], feature["group"], name)
            job["files"].append(download(u, dest))
            # ImagineArt can say a 3D job is complete while its address still serves the preview PNG for a few
            # minutes (B-49): a .glb that is not glTF is fetched again until the model is there.
            for _ in range(40 if ext.lower() == ".glb" else 0):
                with open(dest, "rb") as fh:
                    if fh.read(4) == b"glTF" or job.get("_stop"):
                        break
                time.sleep(15)
                download(u, dest)
        tp = feature["output"].get("thumb")
        tu = _get(out, tp) if tp else None
        if isinstance(tu, str) and tu.startswith("http"):
            try:
                ext = os.path.splitext(tu.split("?")[0])[1] or ".png"
                job["thumb"] = download(tu, os.path.join(job["outdir"], feature["group"], "_thumbs", f"{job['id']}{ext}"))
            except Exception:
                pass  # a missing preview never fails the job
        phase(job, "downloaded")
        if out.get("seed") is not None:
            job["seed"] = out.get("seed")


# ---------------- main thread: bring results into the scene ----------------
def _collection(name):
    c = bpy.data.collections.get(name)
    if c is None:
        c = bpy.data.collections.new(name)
        bpy.context.scene.collection.children.link(c)
    return c


def _import_plane(path, coll_name):
    before = set(bpy.data.objects)
    op = getattr(bpy.ops.image, "import_as_mesh_planes", None)
    if op is None:
        raise RuntimeError("this Blender has no image-as-plane importer (needs 4.2 or newer)")
    op(files=[{"name": os.path.basename(path)}], directory=os.path.dirname(path) + os.sep)
    new = [o for o in bpy.data.objects if o not in before]
    for o in new:
        for slot in o.material_slots:
            for n in (slot.material.node_tree.nodes if slot.material and slot.material.node_tree else []):
                if n.type == 'TEX_IMAGE':
                    paths.relink(n.image)
    coll = _collection(coll_name)
    for o in new:
        for c in list(o.users_collection):
            c.objects.unlink(o)
        coll.objects.link(o)
    return [o.name for o in new]


def _set_world_hdri(path):
    img = paths.load_image(path)
    w = bpy.data.worlds.new(f"ImagineArt {os.path.splitext(os.path.basename(path))[0]}")
    w.use_nodes = True
    nt = w.node_tree
    bg = next(n for n in nt.nodes if n.type == 'BACKGROUND')
    env = nt.nodes.new("ShaderNodeTexEnvironment")
    env.image = img
    env.location = (-300, 300)
    nt.links.new(env.outputs["Color"], bg.inputs["Color"])
    old = bpy.context.scene.world
    bpy.context.scene.world = w
    return [f"world:{w.name}", f"previous world kept: {old.name if old else None}"]


def _world_bounds(objs):
    from mathutils import Vector
    pts = [o.matrix_world @ Vector(c) for o in objs if o.type in ('MESH', 'CURVE', 'FONT', 'SURFACE') for c in o.bound_box]
    if not pts:
        return None
    return (Vector((min(p.x for p in pts), min(p.y for p in pts), min(p.z for p in pts))),
            Vector((max(p.x for p in pts), max(p.y for p in pts), max(p.z for p in pts))))


def place_beside_scene(names, gap=0.5):
    """Move newly imported objects so they stand on the floor, in a row to the right of everything else."""
    new = [bpy.data.objects[n] for n in names if n in bpy.data.objects]
    if not new:
        return
    bpy.context.view_layer.update()
    others = [o for o in bpy.context.scene.objects if o not in new and o.visible_get()]
    nb, ob = _world_bounds(new), _world_bounds(others)
    if nb is None:
        return
    target_x = (ob[1].x + gap) if ob else 0.0
    shift = (target_x - nb[0].x, -(nb[0].y + nb[1].y) / 2, -nb[0].z)
    roots = [o for o in new if o.parent not in new]
    for o in roots:
        o.location.x += shift[0]
        o.location.y += shift[1]
        o.location.z += shift[2]


KIND = {"model": "model", "image_plane": "image", "video_plane": "video", "hdri": "environment", "file": "file",
        "material": "image", "backdrop": "image", "cutout": "image", "sound": "audio",
        "facade": "image", "cutout_video": "video"}
MODEL_EXT = {".glb", ".gltf", ".fbx", ".obj", ".stl", ".ply", ".usd", ".usda", ".usdc", ".usdz", ".blend"}
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff", ".bmp"}
VIDEO_EXT = {".mp4", ".mov", ".webm", ".mkv", ".avi"}
HDRI_EXT = {".hdr", ".exr"}
AUDIO_EXT = {".mp3", ".wav", ".ogg", ".flac", ".m4a", ".aac"}


def mode_for(path):
    ext = os.path.splitext(path)[1].lower()
    if ext in MODEL_EXT:
        return "model"
    if ext in IMAGE_EXT:
        return "image_plane"
    if ext in VIDEO_EXT:
        return "video_plane"
    if ext in HDRI_EXT:
        return "hdri"
    if ext in AUDIO_EXT:
        return "sound"
    return "file"


def import_media(files, mode, label, tag, place=True):
    """Main thread: bring files into the scene. Returns the created object names (and world:/image: notes)."""
    out = []
    from . import safety
    safety.checkpoint(f"Before ImagineArt {label}")
    from . import scene_kit
    for f in files:
        m = mode if mode != "auto" else mode_for(f)
        if m in scene_kit.MODES:
            r = scene_kit.build(m, f, None, label)
            out += [r[k] for k in ("object", "strip") if r.get(k)] + ([f"material:{r['material']}"] if r.get("material") else [])
            continue
        if m == "model":
            from . import commands
            r = commands.import_asset({"file": f, "collection": f"ImagineArt {label} {tag}"})
            out += r["objects"]
        elif m in ("image_plane", "video_plane"):
            if bpy.app.background:
                paths.load_image(f)
                out.append(f"image:{os.path.basename(f)}")
            else:
                out += _import_plane(f, "ImagineArt images" if m == "image_plane" else "ImagineArt videos")
        elif m == "hdri":
            out += _set_world_hdri(f)
        else:
            out.append(f"file:{f}")
    if place:
        try:
            place_beside_scene([n for n in out if ":" not in n])
        except Exception:
            pass  # placement is a nicety; never fail the import over it
    return out


def _place_opts(p):
    return {k: p.get(k) for k in ("size", "yaw_deg", "name", "ground") if p.get(k) is not None}


def _import(job):
    if job.get("no_import") or job.get("place") is False:  # Studio rounds / place:false: gallery only (e.g. a
        return []                                           # reference image for image -> 3D)
    feature = catalog.get(job["feature"])
    mode = feature.get("import", "file")
    from . import scene_kit
    if mode in scene_kit.MODES:  # material, backdrop, cutout, sound: built where the job asked (see start)
        from . import safety
        safety.checkpoint(f"Before ImagineArt {job['label']}")
        r = scene_kit.build(mode, job["files"][0], job.get("place"), job["label"])
        job["placed"] = r
        return [r[k] for k in ("object", "strip") if r.get(k)] + ([f"material:{r['material']}"] if r.get("material") else [])
    if job.get("place"):  # generate-and-place in one call
        from . import gallery
        p = job["place"]
        first = {"id": job["id"], "label": job["label"], "kind": KIND.get(mode, "file"), "mode": mode, "file": job["files"][0]}
        r = gallery.place(first, p.get("target"), p.get("location"), -1, p.get("height"), **_place_opts(p))
        job["placed"] = r
        rest = import_media(job["files"][1:], mode, job["label"], job["id"][-6:]) if job["files"][1:] else []
        return (r.get("objects") or [r.get("material") or r.get("camera") or "world"]) + rest
    return import_media(job["files"], mode, job["label"], job["id"][-6:])


def start_external(label, prompt="", service="ImagineArt", tool="", origin="agent"):
    """A generation running outside this plugin (an ImagineArt tool the agent called): a running tile in the gallery
    until finish_external."""
    jid = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
    jobs[jid] = {"id": jid, "feature": "", "label": label, "group": "", "endpoint": f"{service}:{tool}", "prompt": prompt,
                 "inputs": [], "status": "generating", "origin": origin, "created": time.time(), "files": [],
                 "imported": [], "outdir": output_dir(), "error": None, "service": service}
    _save_history()
    return jid


def finish_external(jid, files, mode="auto", place=None, error=None):
    """Main thread: the external job's results (local files) join the project and the scene."""
    job = jobs[jid]
    job["finished"] = time.time()
    if error or not files:
        job["error"] = error or "no files came back"
        phase(job, "failed")
        link.event("job_failed", job=jid, feature=job["endpoint"], status="failed", error=job["error"])
        _save_history()
        return job
    m = mode if mode != "auto" else mode_for(files[0])
    try:
        files = [adopt(f, GROUP_OF.get(m, "tools")) for f in files]
        job.update(files=files, mode=m, group=GROUP_OF.get(m, "tools"))
        if place is False:
            job["imported"] = []
        elif place:
            from . import gallery
            first = {"id": jid, "label": job["label"], "kind": KIND.get(m, "file"), "mode": m, "file": files[0]}
            r = gallery.place(first, place.get("target"), place.get("location"), -1, place.get("height"), **_place_opts(place))
            job["placed"] = r
            job["imported"] = r.get("objects") or []
        else:
            job["imported"] = import_media(files, m, job["label"], jid[-6:])
    except Exception as e:  # end the job here too, or its card says "generating" for good
        job["error"] = f"{type(e).__name__}: {e}"
        phase(job, "import failed")
        link.event("job_failed", job=jid, feature=job["endpoint"], status="import failed", files=job.get("files"),
                   error=job["error"])
        _save_history()
        raise
    phase(job, "done")
    link.event("job_done", job=jid, feature=job["endpoint"], status="done", imported=job["imported"], files=files,
               placed=job.get("placed"))
    _save_history()
    return job


def add_item(files, mode, label, source="", origin="agent", imported=None, thumb=None):
    """Record a finished result that did not come from a local job (e.g. imported from an ImagineArt URL) so it
    shows in the gallery."""
    jid = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
    m = mode if mode != "auto" else mode_for(files[0])
    group = {"model": "model3d", "image_plane": "image", "video_plane": "video", "hdri": "environment"}.get(m, "tools")
    jobs[jid] = {"id": jid, "feature": "", "label": label, "group": group, "endpoint": source, "prompt": "",
                 "inputs": [], "status": "done", "origin": origin, "created": time.time(), "finished": time.time(),
                 "files": list(files), "imported": imported or [], "outdir": os.path.dirname(files[0]), "error": None,
                 "mode": m, "thumb": thumb}
    _save_history()
    return jid


def item_mode(job):
    if job.get("mode"):
        return job["mode"]
    try:
        return catalog.get(job["feature"]).get("import", "file")
    except KeyError:
        return mode_for(job["files"][0]) if job.get("files") else "file"


def gallery_items():
    """Finished results, newest first: {id, label, kind, mode, file, thumb_src, origin, prompt, created}."""
    out = []
    for j in reversed(list(jobs.values())):
        if j.get("status") != "done" or not j.get("files") or j.get("hidden"):
            continue
        f = j["files"][0]
        if not os.path.isfile(f):
            continue
        m = item_mode(j)
        thumb_src = j.get("thumb") if j.get("thumb") and os.path.isfile(j["thumb"]) else None
        out.append({"id": j["id"], "label": j.get("label", ""), "kind": KIND.get(m, "file"), "mode": m, "file": f,
                    "thumb_src": thumb_src, "origin": j.get("origin", ""), "prompt": j.get("prompt", ""),
                    "created": j.get("created")})
    return out


def pump():
    """Main-thread timer work: import finished jobs, run callbacks."""
    while True:
        try:
            jid = _done.get_nowait()
        except queue.Empty:
            break
        job = jobs.get(jid)
        if not job:
            continue
        if job["status"] == "downloaded":
            try:
                job["imported"] = _import(job)
                phase(job, "done")
                if job.get("service") == "ImagineArt":
                    from . import account
                    account.refresh_soon()
            except Exception as e:
                job["status"] = "import failed"
                job["error"] = f"{type(e).__name__}: {e}"
        job["finished"] = time.time()
        link.event("job_done" if job["status"] == "done" else "job_failed", job=job["id"], feature=job["feature"],
                   status=job["status"], imported=job.get("imported"), files=job.get("files"), error=job.get("error"))
        cb = job.pop("_on_done", None)
        if cb:
            try:
                cb(job)
            except Exception:
                pass
        _save_history()


def public(job):
    return {k: v for k, v in job.items() if not k.startswith("_")}
