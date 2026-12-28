"""A weather area given as [x, y] keeps the usual height, and is not flat.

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
stub("bmesh")
if PKG not in sys.modules:  # load the submodules without running the add-on's __init__
    pkg = types.ModuleType(PKG)
    pkg.__path__ = [os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), PKG)]
    sys.modules[PKG] = pkg

from imagineart_blender_bridge import fx  # noqa: E402


class WeatherAreaSize(unittest.TestCase):
    def size(self, value):
        with mock.patch.object(fx, "Vector", list):
            return fx._area_size(value, [6.0, 6.0, 4.0])

    def test_two_numbers_keep_the_height(self):
        self.assertEqual(self.size([20, 30]), [20, 30, 4])

    def test_the_other_forms_work_as_before(self):
        self.assertEqual(self.size([20, 30, 10]), [20, 30, 10])
        self.assertEqual(self.size(20), [20, 20, 20])
        self.assertEqual(self.size(None), [6, 6, 4])

    def test_a_wrong_size_is_refused(self):
        for value in ([1], [1, 2, 3, 4], "big"):
            with self.assertRaisesRegex(ValueError, "area.size"):
                self.size(value)


if __name__ == "__main__":
    unittest.main()
