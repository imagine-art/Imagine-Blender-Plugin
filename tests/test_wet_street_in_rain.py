"""Rain that is already falling is no part of the set: the look still finds the street to make wet.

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

from imagineart_blender_bridge import looks  # noqa: E402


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
    ob = mock.MagicMock(type="MESH", hide_render=False, box=(Vec(lo), Vec(hi)))
    ob.name = name
    return ob


STREET = thing("Street", (-20, -20, 0), (20, 20, 0))
CAR = thing("Car", (-1, -2, 0), (1, 2, 1.5))
RAIN = thing("IA FX rain", (-10, -10, -9), (10, 10, 14))


class WetStreetInRain(unittest.TestCase):
    def measure(self, *objects):
        bpy = mock.MagicMock()
        bpy.context.scene.objects = objects
        with mock.patch.multiple(looks, bpy=bpy, Vector=Vec, _wbounds=lambda o: o.box, _is_ours=lambda o: False,
                                 _all_emissive=lambda o: False, _cover=lambda o, area: 1.0, _not_facade=lambda o: False):
            return looks._measure()

    def test_the_street_is_the_ground_with_or_without_rain(self):
        for objects in ((STREET, CAR), (STREET, CAR, RAIN)):
            self.assertEqual(self.measure(*objects)["ground"], [STREET])

    def test_rain_does_not_change_the_size_of_the_set(self):
        dry, wet = self.measure(STREET, CAR), self.measure(STREET, CAR, RAIN)
        self.assertEqual((dry["extent"], dry["ground_z"], dry["meshes"]), (wet["extent"], wet["ground_z"], wet["meshes"]))


if __name__ == "__main__":
    unittest.main()
