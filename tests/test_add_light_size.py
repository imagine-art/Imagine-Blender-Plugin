"""add_light applies size to every type of light, not only area lights.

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

DEFAULTS = {"POINT": {"shadow_soft_size": 0.0}, "SPOT": {"shadow_soft_size": 0.0, "spot_size": 0.785},
            "SUN": {"shadow_soft_size": 0.0, "angle": 0.009}, "AREA": {"shadow_soft_size": 0.0, "size": 0.25}}


class LightSize(unittest.TestCase):
    def add(self, kind, **args):
        """The new light's settings that differ from Blender's defaults."""
        light = types.SimpleNamespace(name="L", energy=10.0, **DEFAULTS[kind.upper()])
        bpy = mock.MagicMock()
        bpy.data.lights.new.return_value = light
        with mock.patch.object(commands, "bpy", bpy), mock.patch.object(commands, "_vec3", lambda v, what: v):
            commands.add_light({"type": kind, **args})
        return {k: v for k, v in vars(light).items() if k in DEFAULTS[kind.upper()] and v != DEFAULTS[kind.upper()][k]}

    def test_size_is_metres_across(self):
        self.assertEqual(self.add("area", size=2), {"size": 2.0})
        for kind in ("point", "spot"):
            self.assertEqual(self.add(kind, size=2), {"shadow_soft_size": 1.0})

    def test_sun_size_is_an_angle_in_degrees(self):
        self.assertEqual(self.add("sun", size=5), {"angle": math.radians(5)})

    def test_zero_gives_hard_shadows(self):
        self.assertEqual(self.add("sun", size=0), {"angle": 0.0})

    def test_without_size_blender_decides(self):
        for kind in ("point", "spot", "sun", "area"):
            self.assertEqual(self.add(kind), {})


if __name__ == "__main__":
    unittest.main()
