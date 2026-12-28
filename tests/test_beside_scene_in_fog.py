"""New models go right beside the scene, also when fog or rain reaches far past it.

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
if PKG not in sys.modules:  # load the submodules without running the add-on's __init__
    pkg = types.ModuleType(PKG)
    pkg.__path__ = [os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), PKG)]
    sys.modules[PKG] = pkg

from imagineart_blender_bridge import jobs  # noqa: E402


class Vec:
    def __init__(self, v):
        self.x, self.y, self.z = v

    def __iter__(self):
        return iter((self.x, self.y, self.z))

    def __add__(self, o):
        return Vec(a + b for a, b in zip(self, o))

    def __sub__(self, o):
        return Vec(a - b for a, b in zip(self, o))


def thing(name, lo, hi):
    ob = mock.MagicMock(box=(lo, hi), location=Vec((0, 0, 0)), parent=None)
    ob.name = name
    return ob


def bounds(objects):
    if not objects:
        return None
    return tuple(Vec(pick(o.box[side][i] for o in objects) for i in range(3)) for side, pick in ((0, min), (1, max)))


class BesideSceneInFog(unittest.TestCase):
    def x(self, *others):
        """Where the left side of a new crate ends up."""
        crate = thing("Crate", (-0.5, -0.5, 0), (0.5, 0.5, 1))
        bpy = mock.MagicMock()
        bpy.data.objects = {"Crate": crate}
        bpy.context.scene.objects = [*others, crate]
        with mock.patch.multiple(jobs, bpy=bpy, _world_bounds=bounds):
            jobs.place_beside_scene(["Crate"])
        return crate.location.x - 0.5

    def test_fog_and_rain_do_not_push_it_away(self):
        street = thing("Street", (-10, -10, 0), (10, 10, 0))
        self.assertEqual(self.x(street), 10.5)
        for name in ("IA Look Fog", "IA FX fog_bank", "IA FX rain"):
            self.assertEqual(self.x(street, thing(name, (-30, -30, 0), (30, 30, 12))), 10.5, name)

    def test_the_first_thing_in_a_scene_goes_to_the_middle(self):
        self.assertEqual(self.x(), 0)


if __name__ == "__main__":
    unittest.main()
