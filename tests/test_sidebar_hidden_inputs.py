"""The sidebar keeps one prompt and one input for every feature, and hides the ones a feature doesn't take:
what is hidden must not be sent.

Run: python3 -m unittest discover tests
"""
import importlib.util
import os
import sys
import types
import unittest
from unittest import mock

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "imagineart_blender_bridge")
NAME = "iab_sidebar_addon"  # the whole add-on, apart from the bare package other tests load


def _load():
    bpy = mock.MagicMock()
    for n in ("AddonPreferences", "Operator", "Panel", "Menu", "PropertyGroup", "Gizmo", "GizmoGroup"):
        setattr(bpy.types, n, object)
    fakes = {n: mock.MagicMock() for n in ("blf", "gpu", "bpy_extras", "bpy_extras.object_utils", "gpu_extras",
                                           "gpu_extras.batch", "gpu_extras.presets", "mathutils", "bmesh")}
    fakes.update({"bpy": bpy, "bpy.utils": bpy.utils, "bpy.utils.previews": bpy.utils.previews})
    spec = importlib.util.spec_from_file_location(NAME, os.path.join(SRC, "__init__.py"),
                                                  submodule_search_locations=[SRC])
    addon = importlib.util.module_from_spec(spec)
    with mock.patch.dict(sys.modules, fakes):
        sys.modules[NAME] = addon
        spec.loader.exec_module(addon)
    return addon


addon = _load()


def state(**kw):
    s = dict(prompt="", source="none", image_file="", negative="", aspect="", duration="", aspect_e="_",
             duration_e="_", seed=-1, extra="", ia_model="", tile_m=1.0, height_m=1.7, distance_m=40.0,
             m3d_preset="standard", m3d=types.SimpleNamespace())
    s.update(kw)
    return types.SimpleNamespace(**s)


class HiddenSidebarInputs(unittest.TestCase):
    def launch(self, feature_id, **kw):
        """What Generate asks for, checked by the same build_args a real job goes through."""
        f = addon.catalog.get(feature_id)
        sent = {}

        def start(fid, prompt, files, source, params, **_):
            images = list(files) + (["capture.png"] if source else [])
            sent.update(prompt=prompt, images=images)
            addon.jobs.build_args(addon.catalog.get(fid), prompt, images, params, to_url=lambda p: p)
            return "job"

        with mock.patch.object(addon.jobs, "start", start), mock.patch.object(addon.safety, "log"), \
                mock.patch.object(addon.bpy.path, "abspath", lambda p: p):
            addon._launch(state(feature=feature_id, **kw), f)
        return sent

    def test_prompt_left_from_another_feature(self):
        sent = self.launch("ia.cutout_image", prompt="a red fox", source="camera")
        self.assertEqual(sent, {"prompt": "", "images": ["capture.png"]})

    def test_input_left_from_another_feature(self):
        for source in ("viewport", "camera", "file"):
            for fid in ("ia.music", "ia.sfx", "ia.speech", "ia.sky"):
                with self.subTest(feature=fid, source=source):
                    sent = self.launch(fid, prompt="calm piano", source=source, image_file="ref.png")
                    self.assertEqual(sent, {"prompt": "calm piano", "images": []})

    def test_fields_a_feature_takes_are_still_sent(self):
        sent = self.launch("ia.image", prompt=" a chair ", source="file", image_file="ref.png")
        self.assertEqual(sent, {"prompt": "a chair", "images": ["ref.png"]})

    def test_hidden_input_does_not_stand_in_for_a_prompt(self):
        context = types.SimpleNamespace(scene=types.SimpleNamespace(iab=state(source="camera")), selected_objects=[])
        with mock.patch.dict(addon.link.state, status="connected"), \
                mock.patch.dict(addon.account.state, signed_in=True, balance=None):
            self.assertEqual(addon._blocker(context, addon.catalog.get("ia.music")), "Write a prompt")
            self.assertEqual(addon._blocker(context, addon.catalog.get("ia.image")), "")


if __name__ == "__main__":
    unittest.main()
