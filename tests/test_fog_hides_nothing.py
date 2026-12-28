"""Fog banks and rain are see-through: they neither hide a subject nor carry one.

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


class P(float):
    """A point on the line from the camera."""
    x = y = 0.0
    z = property(float)
    length = property(abs)

    def __add__(self, o):
        return P(float(self) + float(o))

    def __sub__(self, o):
        return P(float(self) - float(o))

    def __mul__(self, k):
        return P(float(self) * k)

    def normalize(self):
        pass

    def copy(self):
        return self


class Scene:
    """Surfaces on the line from the camera: (distance, name)."""

    def __init__(self, *surfaces):
        self.surfaces = surfaces

    def ray_cast(self, _dg, origin, _way, distance):
        for d, name in sorted(self.surfaces):
            if origin <= d <= origin + distance:
                return True, P(d), None, 0, types.SimpleNamespace(name=name), None
        return False, None, None, -1, None, None


class FogHidesNothing(unittest.TestCase):
    def first(self, *surfaces):
        way = mock.MagicMock()
        with mock.patch.object(P, "__sub__", lambda a, b: Way(float(a) - float(b))):
            return cine._first_hit(Scene(*surfaces), way, P(0), P(10), {"Hero"})

    def test_a_subject_in_a_fog_bank_is_seen(self):
        self.assertIsNone(self.first((2, "IA FX fog_bank"), (5, "IA FX rain"), (6, "IA Look fog"), (9, "Hero")))

    def test_a_wall_in_the_fog_still_hides_it(self):
        self.assertEqual(self.first((2, "IA FX fog_bank"), (5, "Wall"), (9, "Hero"))[1], "Wall")

    def test_a_wall_without_fog(self):
        self.assertEqual(self.first((5, "Wall")), (5, "Wall"))


class Way(P):
    """A difference of two points: its length, and one step along it once normalized."""
    unit = False

    def normalize(self):
        self.unit = True

    def __mul__(self, k):
        return P(k)


if __name__ == "__main__":
    unittest.main()
