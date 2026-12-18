# SPDX-License-Identifier: GPL-3.0-or-later
"""The feature catalog: which provider endpoint does what, how to fill its inputs and where its output is.
Data lives in catalog.json so models can be swapped (or rerouted to ImagineArt) without code changes.
IAB_CATALOG may point at another catalog file (tests use a fake one).

Feature fields:
  id, group (image | video | material | environment | cutout | audio | model3d), label, endpoint, description,
  provider (imagineart: the only one since 0.16), tool, status_tool, premium (paid ImagineArt plans only: no fallback, a clear error), model_kind (image | video: the model picker), models: [ids] (a fixed picker list, first = default; 3D), chain: [{tool, arg, label, args?, arg_list?, prompt_template?}] (ImagineArt steps run in order; each takes the previous result's URL in
  `arg`, as a one-item list when arg_list (e.g. generate_video's image_url); args are fixed arguments; prompt_template
  "{prompt}, ..." builds the step's own prompt from the job's prompt, args.prompt being the fallback),
  inputs: {prompt: field, prompt_required, image: field | images: field (list), image_required, min_images, max_images,
          prompt_or_image (at least one of the two)},
  knobs: {aspect|seed|duration|negative|resolution: provider field}, aspect_values: [...], duration_values: [...],
  defaults: {field: value}, model_defaults: {model: {field: value}} (applied for the chosen model; dicts merge,
  the caller's values win), output: {path, extra: [paths], ext},
  import: image_plane | video_plane | model | hdri | file | material | facade | backdrop | cutout | cutout_video | sound
  (the last six are scene_kit.py pieces),
  price: human text (est.), timeout: s, license: note,
  settings_schema: {model: [{name, type: bool | int | float | enum, choices (enum), default (the server's; null = the
          server picks), min, max, help}]} (the model's own `settings`; jobs.build_args refuses unknown names and
          values for a listed model, and passes a model that isn't listed through unchecked),
  presets: {id: {label, description, cost_note?, settings: {model: {setting: value}}}} (params.preset; the chosen
          model's map replaces model_defaults' settings, params.settings wins over it, a null there drops the key),
  default_preset: the preset the panel starts on (no params.preset = model_defaults, kept equal to it),
  beta: shown as "(beta)" in the panel; not yet verified on production
"""
import json
import os

_HERE = os.path.dirname(os.path.abspath(__file__))
GROUPS = [("image", "Image"), ("video", "Video"), ("material", "Material"), ("environment", "Sky and backdrop"),
          ("cutout", "Cutout"), ("audio", "Sound"), ("model3d", "3D")]  # "tools" went with fal (0.16)
_cache = {"file": None, "mtime": None, "features": []}


def _file():
    return os.environ.get("IAB_CATALOG") or os.path.join(_HERE, "catalog.json")


def features():
    f = _file()
    m = os.path.getmtime(f)
    if _cache["file"] != f or _cache["mtime"] != m:
        with open(f) as fh:
            data = json.load(fh)
        _cache.update(file=f, mtime=m, features=data["features"])
    return _cache["features"]


def get(fid):
    for f in features():
        if f["id"] == fid:
            return f
    raise KeyError(f"unknown feature {fid!r}")


def in_group(group):
    return [f for f in features() if f["group"] == group and not f.get("hidden")]


def brief(f):
    """What an agent needs to pick a feature."""
    inp = f.get("inputs", {})
    return {"id": f["id"], "group": f["group"], "label": f["label"], "description": f.get("description", ""),
            "prompt": bool(inp.get("prompt")), "image_input": "required" if inp.get("image_required") else
            ("optional" if (inp.get("image") or inp.get("images")) else "none"),
            "mesh_input": "selected mesh" if inp.get("mesh") else "none",
            "knobs": sorted(f.get("knobs", {})), "result": f.get("import"), "price": f.get("price", ""),
            "service": "ImagineArt",
            **({"premium": "needs a paid ImagineArt plan"} if f.get("premium") else {}),
            **({"license": f["license"]} if f.get("license") else {}),
            **({"models": f["models"]} if f.get("models") else {}),
            **({"presets": f["presets"], "default_preset": f.get("default_preset")} if f.get("presets") else {}),
            **({"beta": True} if f.get("beta") else {})}
