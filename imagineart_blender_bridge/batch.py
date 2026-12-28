# SPDX-License-Identifier: GPL-3.0-or-later
"""batch: many typed plugin commands in one call, one undo step, optionally all-or-nothing, with a scene diff.

{calls: [{cmd, args}], all_or_nothing?: true}
- Up to 200 calls of the plugin's own typed commands (looked up in commands.COMMANDS at run time, so staging modules
  count). Not allowed inside a batch: Python (kind "code": exec, reload_staging), paid generations (kind "spend"),
  another batch; with all_or_nothing also no "file" commands (a file written can't be taken back).
- Everything is validated before anything runs (unknown commands get did-you-mean names).
- The batch is ONE undo step (safety.py pushes the checkpoint around the whole "edit" command; the calls inside
  push none).
- all_or_nothing (default): the first failing call stops the batch and the scene goes back to how it was.
  Rollback order: (1) Blender's undo (push a step, ed.undo), then VERIFIED against a snapshot taken before the batch;
  (2) if undo is unavailable, refused, or lands on a different state, the journal: objects and datablocks the batch
  added are removed, transforms/parents/visibility/scene settings recorded before are put back. The journal can't
  bring back an object the batch deleted: the reply says so (`rollback.complete: false`, `not_restored`).
  Verified 2026-12-18 on Blender 5.2.2: ed.undo works headless (-b --factory-startup, an empty scene from
  read_factory_settings, and a loaded .blend); in a UI session it runs with a window context override.
- Reply: per-call results, plus the diff (objects added / removed / changed / renamed, datablocks added / removed,
  scene settings changed) of what the batch left in the scene.
"""
import contextlib
import difflib
import json
import math

import bpy

MAX_CALLS = 200
NO_KINDS = {"code": "runs Python", "spend": "spends credits"}
NO_CMDS = {"batch", "exec", "exec_check", "reload_staging"}
ID_COLLS = ("objects", "meshes", "materials", "lights", "cameras", "worlds", "images", "actions", "node_groups",
            "collections", "curves", "textures", "particles", "volumes", "grease_pencils", "fonts", "sounds",
            "movieclips", "scenes", "lattices", "metaballs", "pointclouds", "hair_curves", "armatures")
SCENE_KEYS = ("frame_start", "frame_end", "frame_current", "render.fps", "render.engine", "render.resolution_x",
              "render.resolution_y", "render.resolution_percentage", "render.filepath", "render.film_transparent",
              "render.use_motion_blur", "view_settings.view_transform", "view_settings.look",
              "view_settings.exposure", "view_settings.gamma", "eevee.taa_render_samples", "eevee.use_raytracing")


def _r(v, n=4):
    return tuple(round(float(x), n) for x in v)


def _get(obj, path):
    for p in path.split("."):
        obj = getattr(obj, p, None)
        if obj is None:
            return None
    return obj


def _set(obj, path, value):
    *head, last = path.split(".")
    for p in head:
        obj = getattr(obj, p)
    setattr(obj, last, value)


def _obj_state(o):
    d = o.data
    data_fp = None
    if d is not None:
        t = type(d).__name__
        if hasattr(d, "vertices"):
            data_fp = (len(d.vertices), len(d.polygons))
        elif t.endswith("Light"):
            data_fp = (d.type, round(d.energy, 4), _r(d.color))
        elif t == "Camera":
            data_fp = (round(d.lens, 4), d.type)
    ad = o.animation_data
    return {
        "type": o.type, "data": d.name if d else None, "data_fp": data_fp,
        "parent": o.parent.name if o.parent else None,
        "loc": _r(o.location), "rot_mode": o.rotation_mode,
        "rot": _r(o.rotation_quaternion) if o.rotation_mode == 'QUATERNION' else _r(o.rotation_euler),
        "scale": _r(o.scale), "hide_viewport": o.hide_viewport, "hide_render": o.hide_render,
        "mats": tuple(s.material.name if s.material else None for s in o.material_slots),
        "mods": tuple((m.name, m.type, m.show_viewport, m.show_render) for m in o.modifiers),
        "cons": tuple(c.name for c in o.constraints),
        "action": ad.action.name if ad and ad.action else None,
        "colls": tuple(sorted(c.name for c in o.users_collection)),
    }


def snapshot():
    """A cheap fingerprint of the file: every object's state, every datablock's id, the scenes' key settings."""
    objs = {o.session_uid: (o.name, _obj_state(o)) for o in bpy.data.objects}
    ids = {}
    for c in ID_COLLS:
        coll = getattr(bpy.data, c, None)
        if coll is not None and c != "objects":
            ids[c] = {i.session_uid: i.name for i in coll}
    scenes = {}
    for s in bpy.data.scenes:
        st = {k: _get(s, k) for k in SCENE_KEYS}
        st["camera"] = s.camera.name if s.camera else None
        st["world"] = s.world.name if s.world else None
        scenes[s.name] = st
    return {"objects": objs, "ids": ids, "scenes": scenes}


def _by_name(snap):
    return {name: st for name, st in snap["objects"].values()}


def diff(a, b):
    """What changed from snapshot a to b. Objects are matched by session id (renames show as renamed)."""
    ao, bo = a["objects"], b["objects"]
    added = sorted(bo[u][0] for u in bo.keys() - ao.keys())
    removed = sorted(ao[u][0] for u in ao.keys() - bo.keys())
    renamed, changed = {}, []
    for u in ao.keys() & bo.keys():
        (n1, s1), (n2, s2) = ao[u], bo[u]
        if n1 != n2:
            renamed[n1] = n2
        if s1 != s2:
            changed.append({"object": n2, "what": sorted(k for k in s1 if s1[k] != s2.get(k))})
    changed.sort(key=lambda c: c["object"])
    data = {}
    for c in a["ids"].keys() | b["ids"].keys():
        x, y = a["ids"].get(c, {}), b["ids"].get(c, {})
        add = sorted(y[u] for u in y.keys() - x.keys())
        rem = sorted(x[u] for u in x.keys() - y.keys())
        if add or rem:
            data[c] = {k: v for k, v in (("added", add[:50]), ("removed", rem[:50])) if v}
    scene = {}
    for name in a["scenes"].keys() & b["scenes"].keys():
        sa, sb = a["scenes"][name], b["scenes"][name]
        ch = {k: [sa[k], sb.get(k)] for k in sa if sa[k] != sb.get(k)}
        if ch:
            scene[name] = ch
    out = {"added": added[:100], "removed": removed[:100], "changed": changed[:100]}
    if renamed:
        out["renamed"] = renamed
    if data:
        out["data"] = data
    if scene:
        out["scene"] = scene
    for k in ("added", "removed", "changed"):
        n = len({"added": added, "removed": removed, "changed": changed}[k])
        if n > 100:
            out[f"{k}_total"] = n
    return out


def diff_empty(d):
    return not (d["added"] or d["removed"] or d["changed"] or d.get("renamed") or d.get("data") or d.get("scene"))


def diff_text(d):
    bits = []
    for k in ("added", "removed"):
        if d[k]:
            bits.append(f"{k} {', '.join(d[k][:5])}{' …' if len(d[k]) > 5 else ''}")
    if d["changed"]:
        bits.append("changed " + ", ".join(f"{c['object']} ({'/'.join(c['what'])})" for c in d["changed"][:5]))
    if d.get("data"):
        bits.append("datablocks " + ", ".join(f"{k} {v}" for k, v in list(d["data"].items())[:3]))
    if d.get("scene"):
        bits.append("scene settings " + ", ".join(k for s in d["scene"].values() for k in s))
    return "; ".join(bits) or "nothing"


def _same(a, b):
    """Same state by NAMES (an undo rebuilds datablocks, so session ids may differ)."""
    if _by_name(a) != _by_name(b) or a["scenes"] != b["scenes"]:
        return False
    return all(sorted(a["ids"].get(c, {}).values()) == sorted(b["ids"].get(c, {}).values())
               for c in a["ids"].keys() | b["ids"].keys())


# ---------------------------------------------------------------- undo and the journal
def _ctx():
    """ed.undo needs a window in context; the bridge runs from a timer where there may be none."""
    try:
        if bpy.context.window is None:
            wm = bpy.context.window_manager
            if wm and wm.windows:
                w = wm.windows[0]
                return bpy.context.temp_override(window=w, screen=w.screen)
    except Exception:
        pass
    return contextlib.nullcontext()


def undo_push(message):
    try:
        with _ctx():
            return 'FINISHED' in bpy.ops.ed.undo_push(message=message)
    except Exception:
        return False


def _undo():
    try:
        if bpy.context.mode != 'OBJECT':  # edit-mode undo steps are per mesh, not the file
            return False
        with _ctx():
            return 'FINISHED' in bpy.ops.ed.undo()
    except Exception:
        return False


def _redo():
    try:
        with _ctx():
            bpy.ops.ed.redo()
    except Exception:
        pass


def _journal(before):
    """Put back what can be put back without undo: remove what was added, restore recorded object state and scene
    settings. Returns the names it could not restore (objects the batch deleted)."""
    now = snapshot()
    keep_obj = before["objects"]
    for o in [o for o in bpy.data.objects if o.session_uid not in keep_obj]:
        bpy.data.objects.remove(o, do_unlink=True)
    for c, uids in before["ids"].items():
        coll = getattr(bpy.data, c, None)
        if coll is None or c == "scenes":
            continue
        for i in [i for i in coll if i.session_uid not in uids]:
            try:
                coll.remove(i)
            except Exception:
                pass
    by_uid = {o.session_uid: o for o in bpy.data.objects}
    missing = []
    for uid, (name, st) in keep_obj.items():
        o = by_uid.get(uid)
        if o is None:
            missing.append(name)
            continue
        try:
            if o.name != name:
                o.name = name
            o.parent = bpy.data.objects.get(st["parent"]) if st["parent"] else None
            o.location = st["loc"]
            o.rotation_mode = st["rot_mode"]
            if st["rot_mode"] == 'QUATERNION':
                o.rotation_quaternion = st["rot"]
            else:
                o.rotation_euler = st["rot"]
            o.scale = st["scale"]
            o.hide_viewport, o.hide_render = st["hide_viewport"], st["hide_render"]
            if st["data"] and o.data and o.data.name != st["data"]:
                d = getattr(bpy.data, {"MESH": "meshes", "LIGHT": "lights", "CAMERA": "cameras",
                                       "CURVE": "curves"}.get(o.type, "meshes"), {}).get(st["data"])
                if d is not None:
                    o.data = d
            for slot, m in zip(o.material_slots, st["mats"]):
                if (slot.material.name if slot.material else None) != m:
                    slot.material = bpy.data.materials.get(m) if m else None
            for coll in o.users_collection:
                if coll.name not in st["colls"]:
                    coll.objects.unlink(o)
            for cname in st["colls"]:
                coll = bpy.data.collections.get(cname) or next(
                    (s.collection for s in bpy.data.scenes if s.collection.name == cname), None)
                if coll is not None and o.name not in coll.objects:
                    coll.objects.link(o)
            want = st["action"]
            if (o.animation_data.action.name if o.animation_data and o.animation_data.action else None) != want:
                if want is None and o.animation_data:
                    o.animation_data.action = None
                elif want:
                    o.animation_data_create().action = bpy.data.actions.get(want)
        except Exception:
            missing.append(name)
    for sname, st in before["scenes"].items():
        s = bpy.data.scenes.get(sname)
        if s is None:
            continue
        for k in SCENE_KEYS:
            if st.get(k) is not None and _get(s, k) != st[k]:
                try:
                    if k == "frame_current":
                        s.frame_set(st[k])
                    else:
                        _set(s, k, st[k])
                except Exception:
                    pass
        s.camera = bpy.data.objects.get(st["camera"]) if st["camera"] else None
        s.world = bpy.data.worlds.get(st["world"]) if st["world"] else None
    del now
    return missing


def rollback(before, start_pushed=True):
    """Return the scene to the `before` snapshot. -> {method, complete, not_restored?}"""
    if start_pushed and undo_push("ImagineArt agent: failed batch") and _undo():
        if _same(before, snapshot()):
            return {"method": "undo", "complete": True}
        _redo()  # undo landed on another state: go back to where we were and use the journal
    missing = _journal(before)
    try:
        bpy.context.view_layer.update()
    except Exception:
        pass
    ok = _same(before, snapshot())
    out = {"method": "journal", "complete": ok}
    if missing:
        out["not_restored"] = missing[:50]
    return out


# ---------------------------------------------------------------- the command
def _clip(v):
    try:
        s = json.dumps(v, default=str)
    except Exception:
        s = repr(v)
    if len(s) <= 1500:
        try:
            return json.loads(s)
        except Exception:
            return s
    return {"clipped": s[:1200] + " …", "chars": len(s)}


def _validate(calls, all_or_nothing):
    from . import commands
    if not isinstance(calls, list) or not calls:
        raise ValueError("calls must be a non-empty list of {cmd, args}")
    if len(calls) > MAX_CALLS:
        raise ValueError(f"{len(calls)} calls: a batch takes at most {MAX_CALLS}; split it")
    problems, plan = [], []
    for i, c in enumerate(calls):
        if not isinstance(c, dict) or "cmd" not in c:
            problems.append(f"#{i}: each call is {{cmd, args}}")
            continue
        cmd, args = c["cmd"], c.get("args") or {}
        entry = commands.COMMANDS.get(cmd)
        if entry is None:
            near = difflib.get_close_matches(str(cmd), list(commands.COMMANDS), n=3)
            problems.append(f"#{i}: unknown command {cmd!r}" + (f" (did you mean {near}?)" if near else ""))
            continue
        fn, kind = entry
        if cmd in NO_CMDS or kind in NO_KINDS:
            problems.append(f"#{i}: {cmd!r} can't run inside a batch ({NO_KINDS.get(kind, 'nested batch or Python')})")
            continue
        if all_or_nothing and kind == "file":
            problems.append(f"#{i}: {cmd!r} writes a file, which can't be rolled back: run it after the batch, "
                            f"or use all_or_nothing=false")
            continue
        if not isinstance(args, dict):
            problems.append(f"#{i}: args of {cmd!r} must be an object")
            continue
        plan.append((i, cmd, fn, kind, args))
    if problems:
        raise ValueError("batch refused, nothing ran: " + "; ".join(problems[:20]))
    return plan


def batch(args):
    """args: {calls: [{cmd, args}], all_or_nothing?: true}. Runs typed commands as one undo step; with
    all_or_nothing the first failure rolls the whole batch back. -> {ok, ran, failed_at?, results, diff, rollback?}"""
    aon = args.get("all_or_nothing", True) is not False
    plan = _validate(args.get("calls"), aon)
    before = snapshot()
    pushed = undo_push("ImagineArt agent: batch start") if aon else False
    results, failed = [], None
    for i, cmd, fn, kind, a in plan:
        try:
            bpy.context.view_layer.update()  # world positions are stale until then, and a call reads what the last one moved
            res = fn(dict(a))
            results.append({"i": i, "cmd": cmd, "ok": True, "result": _clip(res)})
        except Exception as e:  # noqa: BLE001
            results.append({"i": i, "cmd": cmd, "ok": False, "error": f"{type(e).__name__}: {e}"[:600]})
            if failed is None:
                failed = i
            if aon:
                break
    try:
        bpy.context.view_layer.update()
    except Exception:
        pass
    attempted = diff(before, snapshot())
    out = {"ok": failed is None, "ran": len(results), "of": len(plan), "results": results}
    if failed is not None:
        out["failed_at"] = failed
    if failed is not None and aon:
        out["skipped"] = len(plan) - len(results)
        out["rollback"] = rollback(before, pushed)
        out["rolled_back"] = out["rollback"]["complete"]
        out["attempted"] = attempted
        out["diff"] = diff(before, snapshot())
        out["note"] = ("nothing changed: the batch was rolled back" if out["rolled_back"] else
                       "rollback was partial: see rollback.not_restored")
    else:
        out["diff"] = attempted
    return out


COMMANDS = {
    "batch": (batch, "edit"),
}
