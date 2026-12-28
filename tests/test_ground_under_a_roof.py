"""Indoors and under bridges, things stand on the floor below them, not on the roof above.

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

from imagineart_blender_bridge import gallery, models, motion  # noqa: E402


class Vec:
    def __init__(self, v):
        self.x, self.y, self.z = v

    def __iter__(self):
        return iter((self.x, self.y, self.z))

    def __add__(self, o):
        return Vec(a + b for a, b in zip(self, o))

    def __sub__(self, o):
        return Vec(a - b for a, b in zip(self, o))

    def __mul__(self, k):
        return Vec(a * k for a in self)

    @property
    def length(self):
        return sum(a * a for a in self) ** 0.5


class Identity:
    def inverted_safe(self):
        return self

    def __matmul__(self, v):
        return v


class Thing:
    """An object made of level surfaces: (z, 1 when it faces up or -1 when it faces down)."""
    type, hide_render, matrix_world = "MESH", False, Identity()

    def __init__(self, name, *faces):
        self.name, self.faces, self.original = name, faces, self

    def visible_get(self):
        return True

    def evaluated_get(self, _dg):
        return self

    def ray_cast(self, start, way, distance):
        for z, up in sorted(self.faces, reverse=True):
            if start.z - distance <= z <= start.z:
                return True, Vec((start.x, start.y, z)), Vec((0, 0, up)), 0
        return False, None, None, -1


class Scene:
    def __init__(self, *things):
        self.objects = things

    def ray_cast(self, _dg, origin, _down, distance):
        hits = [(z, -i, up) for i, ob in enumerate(self.objects) for z, up in ob.faces if origin.z - distance <= z <= origin.z]
        if not hits:
            return False, None, None, -1, None, None
        z, i, up = max(hits)
        return True, Vec((origin.x, origin.y, z)), Vec((0, 0, up)), 0, self.objects[-i], None


ROOM = Thing("Room", (2.92, 1), (2.8, -1), (0.0, 1), (-0.12, -1))


class GroundUnderARoof(unittest.TestCase):
    def setUp(self):
        self.bpy = mock.MagicMock()
        for module in (gallery, models, motion):
            for name, value in (("Vector", Vec), ("bpy", self.bpy)):
                patch = mock.patch.object(module, name, value)
                patch.start()
                self.addCleanup(patch.stop)

    def ground(self, z, *things, skip=()):
        self.bpy.context.scene = Scene(*things)
        return motion._ground(skip, Vec((0, 0, z)), "nothing")

    def test_the_floor_of_a_room(self):
        self.assertEqual(self.ground(0.0, ROOM), 0.0)
        self.assertEqual(gallery._ground_point(Vec((1, 1, 0)), ["Chair"]).z, 0.0)

    def test_the_road_under_a_bridge(self):
        self.assertEqual(self.ground(0.0, Thing("Bridge", (6, 1), (5, -1)), Thing("Road", (0, 1))), 0)

    def test_a_point_inside_a_hill_goes_to_its_top(self):
        self.assertEqual(self.ground(0.0, Thing("Hill", (5, 1))), 5)
        self.assertEqual(self.ground(0.0, Thing("Hill", (5, 1), (-1, -1))), 5)

    def test_a_model_that_already_stands_on_the_floor_stays(self):
        lamp = Thing("Lamp", (1.0, 1), (0.0, -1))  # its underside hides the floor from the ray
        self.assertEqual(self.ground(0.0, lamp, ROOM, skip=(lamp,)), 0.0)
        lamp.children_recursive = []
        lamp.matrix_world = types.SimpleNamespace(translation=Vec((0, 0, 0.5)))
        self.assertEqual(models._surface_under(lamp, 0.0), (0.0, "Room"))

    def test_nothing_below(self):
        self.assertEqual(self.ground(0.0), "nothing")


if __name__ == "__main__":
    unittest.main()
