"""The strip of renders shows the newest ones when there are more than fit.

Run: python3 -m unittest discover tests
"""
import os
import sys
import types
import unittest
from unittest import mock

PKG = "imagineart_blender_bridge"


def stub(name, **attrs):
    """A stand-in for a Blender module; what another test already set stays."""
    module = sys.modules.setdefault(name, types.ModuleType(name))
    for key, value in attrs.items():
        if not hasattr(module, key):
            setattr(module, key, value)


stub("bpy", types=mock.MagicMock(), props=mock.MagicMock(), app=mock.MagicMock(version=(5, 1, 0)))
stub("mathutils", Vector=tuple, Euler=tuple, Matrix=tuple, Quaternion=tuple)
stub("gpu")
stub("blf")
stub("gpu_extras")
stub("gpu_extras.batch", batch_for_shader=None)
stub("bpy_extras", view3d_utils=None, anim_utils=None)
if PKG not in sys.modules:  # load the submodules without running the add-on's __init__
    pkg = types.ModuleType(PKG)
    pkg.__path__ = [os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), PKG)]
    sys.modules[PKG] = pkg

from imagineart_blender_bridge import studio  # noqa: E402


class StripShowsNewest(unittest.TestCase):
    def strip(self, renders, width):
        state = {"renders": renders, "stage": None, "shown": None, "hits": {}}
        nothing = lambda *a, **k: None  # noqa: E731
        with mock.patch.multiple(studio, S=state, _camera_aspect=lambda: 16 / 9, _chip=nothing, _rrect=nothing,
                                 _draw_file=nothing, _state=lambda jid: ("done", {"files": ["a.png"]})):
            studio._draw_strip((0, 0, width, 64), 1.0)
        return [key.split(":")[1] for key in state["hits"]]

    def test_the_newest_render_is_next_to_the_live_view(self):
        self.assertEqual(self.strip(["first", "second", "third"], 900), ["live", "third", "second", "first"])

    def test_what_does_not_fit_is_the_oldest(self):
        shown = self.strip([f"r{i}" for i in range(12)], 900)
        self.assertEqual(shown[:3], ["live", "r11", "r10"])
        self.assertNotIn("r0", shown)


if __name__ == "__main__":
    unittest.main()
