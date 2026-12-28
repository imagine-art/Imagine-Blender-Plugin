"""Fog boxes and rain are nothing to stand on: models, walkers and vehicles stay on the ground below them.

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

from imagineart_blender_bridge import gallery, motion  # noqa: E402


class Vec:
    def __init__(self, v):
        self.x, self.y, self.z = v

    def __iter__(self):
        return iter((self.x, self.y, self.z))

    def __add__(self, o):
        return Vec(a + b for a, b in zip(self, o))

    def __sub__(self, o):
        return Vec(a - b for a, b in zip(self, o))


class Scene:
    """Level surfaces, given as (name, z)."""

    def __init__(self, *surfaces):
        self.objects = [types.SimpleNamespace(name=n, z=z) for n, z in surfaces]
        for ob in self.objects:
            ob.original = ob

    def ray_cast(self, _dg, origin, _down, distance):
        below = [ob for ob in self.objects if origin.z - distance <= ob.z <= origin.z]
        if not below:
            return False, None, None, -1, None, None
        ob = max(below, key=lambda ob: ob.z)
        return True, Vec((origin.x, origin.y, ob.z)), Vec((0, 0, 1)), 0, ob, None


FOG = [("IA Look fog", 12.8), ("IA FX fog_bank", 4.6), ("Street", 0.0)]
RAIN = [("IA FX rain", 9 - 0.5 * i) for i in range(16)] + [("Street", 0.0)]


class GroundSkipsFog(unittest.TestCase):
    def on(self, module, *surfaces):
        for name, value in (("Vector", Vec), ("bpy", mock.MagicMock())):
            patch = mock.patch.object(module, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        module.bpy.context.scene = Scene(*surfaces)

    def test_a_walker_stays_on_the_street(self):
        self.on(motion, *FOG)
        self.assertEqual(motion._ground((), Vec((1, 2, 0)), None), 0.0)

    def test_a_placed_model_stands_on_the_street(self):
        for surfaces in (FOG, RAIN):
            self.on(gallery, *surfaces)
            self.assertEqual(gallery._ground_point(Vec((1, 2, 0)), ["Chair"]).z, 0.0)

    def test_other_surfaces_still_count(self):
        self.on(motion, ("Kerb", 0.15), ("Street", 0.0))
        self.assertEqual(motion._ground((), Vec((1, 2, 0)), None), 0.15)
        self.on(gallery, ("Kerb", 0.15), ("Street", 0.0))
        self.assertEqual(gallery._ground_point(Vec((1, 2, 0)), []).z, 0.15)


if __name__ == "__main__":
    unittest.main()
