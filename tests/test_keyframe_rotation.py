"""keyframe takes rotation_euler in degrees and must animate what the object actually uses.

Run: python3 -m unittest discover tests
"""
import math
import os
import sys
import types
import unittest
from unittest import mock

PKG = "imagineart_blender_bridge"
sys.modules.setdefault("bpy", types.ModuleType("bpy"))
mathutils = sys.modules.setdefault("mathutils", types.ModuleType("mathutils"))
if not hasattr(mathutils, "Vector"):
    mathutils.Vector = tuple
if PKG not in sys.modules:  # load the submodules without running the add-on's __init__
    pkg = types.ModuleType(PKG)
    pkg.__path__ = [os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), PKG)]
    sys.modules[PKG] = pkg

from imagineart_blender_bridge import commands  # noqa: E402


class Obj:
    def __init__(self, mode):
        self.name, self.rotation_mode = "Car", mode
        self.location, self.rotation_euler = [0.0] * 3, [0.0] * 3
        self.keys = []

    def path_resolve(self, path):
        return getattr(self, path)

    def keyframe_insert(self, data_path, frame, index):
        self.keys.append((data_path, frame, index))
        return True


class Keyframe(unittest.TestCase):
    def key(self, mode="XYZ", **args):
        o = Obj(mode)
        bpy = types.SimpleNamespace(data=types.SimpleNamespace(objects={"Car": o}))
        with mock.patch.object(commands, "bpy", bpy):
            commands.keyframe({"object": "Car", "frame": 10, **args})
        return o

    def test_single_axis_value_is_degrees(self):
        o = self.key(property="rotation_euler", value=90, index=2)
        self.assertAlmostEqual(o.rotation_euler[2], math.pi / 2)

    def test_quaternion_object_is_switched_to_euler(self):
        for mode in ("QUATERNION", "AXIS_ANGLE"):
            o = self.key(mode, property="rotation_euler", value=[0, 0, 90])
            self.assertEqual(o.rotation_mode, "XYZ")
            self.assertAlmostEqual(o.rotation_euler[2], math.pi / 2)

    def test_euler_order_is_kept(self):
        o = self.key("ZYX", property="rotation_euler", value=[0, 0, 90])
        self.assertEqual(o.rotation_mode, "ZYX")

    def test_location_is_not_converted(self):
        o = self.key("QUATERNION", property="location", value=90, index=0)
        self.assertEqual((o.location[0], o.rotation_mode), (90, "QUATERNION"))


if __name__ == "__main__":
    unittest.main()
