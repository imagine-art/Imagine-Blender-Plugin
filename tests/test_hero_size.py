"""A standing person is slim: frame_check judges a hero by its height or width too, not by area alone.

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
stub("bpy_extras")
stub("bpy_extras.object_utils", world_to_camera_view=None)
if PKG not in sys.modules:  # load the submodules without running the add-on's __init__
    pkg = types.ModuleType(PKG)
    pkg.__path__ = [os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), PKG)]
    sys.modules[PKG] = pkg

from imagineart_blender_bridge import cine  # noqa: E402


class HeroSize(unittest.TestCase):
    def test_a_standing_person_in_a_wide_frame(self):
        self.assertFalse(cine._hero_small(0.09, 0.45))  # 4% of the area, 45% of the height: a normal full shot

    def test_a_long_low_vehicle(self):
        self.assertFalse(cine._hero_small(0.5, 0.1))

    def test_a_small_figure_far_away(self):
        self.assertTrue(cine._hero_small(0.04, 0.2))

    def test_a_large_area_is_enough(self):
        self.assertFalse(cine._hero_small(0.3, 0.3))

    def test_an_area_that_was_asked_for_is_the_only_test(self):
        self.assertTrue(cine._hero_small(0.09, 0.45, 20))
        self.assertTrue(cine._hero_small(0.09, 0.45, 8))
        self.assertFalse(cine._hero_small(0.5, 0.5, 20))


if __name__ == "__main__":
    unittest.main()
