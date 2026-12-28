"""A small city gets smaller blocks, and one that is too small says so.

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
stub("mathutils", Vector=tuple, Euler=tuple, Matrix=tuple, Quaternion=tuple, noise=None)
stub("bmesh")
stub("bpy_extras")
if PKG not in sys.modules:  # load the submodules without running the add-on's __init__
    pkg = types.ModuleType(PKG)
    pkg.__path__ = [os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), PKG)]
    sys.modules[PKG] = pkg

from imagineart_blender_bridge import envgen  # noqa: E402


class SmallCity(unittest.TestCase):
    def test_a_normal_city_keeps_its_blocks(self):
        for size in (80, 120, 320):
            self.assertEqual(envgen._block_width(size, 18, 60, 3.5), 60)

    def test_a_small_city_gets_the_blocks_that_fit(self):
        self.assertEqual(envgen._block_width(60, 18, 60, 3.5), 21)
        self.assertEqual(envgen._block_width(50, 18, 60, 3.5), 16)

    def test_a_city_without_room_for_a_lot_is_refused(self):
        with self.assertRaisesRegex(ValueError, "at least 50 m wide .got 40."):
            envgen._block_width(40, 18, 60, 3.5)


if __name__ == "__main__":
    unittest.main()
