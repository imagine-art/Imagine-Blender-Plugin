""""Generate again" is a paid run: it must ask for what was asked for the first time.

Run: python3 -m unittest discover tests
"""
import os
import sys
import types
import unittest
from unittest import mock

PKG = "imagineart_blender_bridge"
sys.modules.setdefault("bpy", types.ModuleType("bpy"))
if PKG not in sys.modules:  # load the submodules without running the add-on's __init__
    pkg = types.ModuleType(PKG)
    pkg.__path__ = [os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), PKG)]
    sys.modules[PKG] = pkg

# gallery.py draws in the viewport: stand in for Blender's modules while it is imported
ui = types.SimpleNamespace(types=mock.MagicMock(), props=mock.MagicMock())
ui.types.Operator = ui.types.Gizmo = ui.types.GizmoGroup = object
drawing = {n: mock.MagicMock() for n in ("blf", "gpu", "bpy_extras", "gpu_extras", "gpu_extras.batch", "mathutils")}
with mock.patch.dict(sys.modules, drawing), mock.patch.dict(sys.modules["bpy"].__dict__, vars(ui)):
    from imagineart_blender_bridge import gallery  # noqa: E402


class GenerateAgain(unittest.TestCase):
    def again(self, **job):
        job = {"id": "j1", "feature": "ia.image", "label": "Image", "prompt": "a chair", "status": "done", **job}
        op = gallery.IAB_OT_gallery_action()
        op.action, op.item, op.report = "again", "j1", mock.Mock()
        unused = {f"{PKG}.safety": mock.MagicMock()}  # imported by execute(); it needs more of Blender
        with mock.patch.dict(sys.modules, unused), mock.patch.dict(gallery.jobs.jobs, {"j1": job}, clear=True), \
                mock.patch.object(gallery, "find_item", lambda i: {"id": i}), \
                mock.patch.object(gallery, "flash"), mock.patch.object(gallery, "redraw_all"), \
                mock.patch.object(gallery.jobs, "start") as start:
            self.assertEqual(op.execute(None), {"FINISHED"})
        return start.call_args

    def test_keeps_model_settings_and_size_but_not_the_old_spot(self):
        params = {"model": "picked-model", "aspect_ratio": "9:16"}
        call = self.again(params=params, place={"height": 3.0, "location": [1, 2, 0]})
        self.assertEqual(call.args, ("ia.image", "a chair", [], None, params))
        self.assertEqual(call.kwargs, {"origin": "user", "place": {"height": 3.0}})

    def test_older_history_without_settings(self):
        call = self.again(place=False)
        self.assertEqual(call.args[4], None)
        self.assertEqual(call.kwargs["place"], None)


if __name__ == "__main__":
    unittest.main()
