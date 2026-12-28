"""A hollow collider keeps its real shape when a body starts in it or falls into it.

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
stub("mathutils.bvhtree", BVHTree=None)
stub("bmesh")
if PKG not in sys.modules:  # load the submodules without running the add-on's __init__
    pkg = types.ModuleType(PKG)
    pkg.__path__ = [os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), PKG)]
    sys.modules[PKG] = pkg

from imagineart_blender_bridge import fx  # noqa: E402


class Vec(tuple):
    def __new__(cls, v=(0, 0, 0)):
        return tuple.__new__(cls, v)

    z = property(lambda self: self[2])

    def __add__(self, o):
        return Vec(a + b for a, b in zip(self, o))

    def __sub__(self, o):
        return Vec(a - b for a, b in zip(self, o))

    def __mul__(self, k):
        return Vec(a * k for a in self)

    def __truediv__(self, k):
        return self * (1 / k)


class Surfaces:
    """Level surfaces at these heights."""

    def __init__(self, *heights):
        self.heights = heights

    def ray_cast(self, p, way):
        ahead = [z for z in self.heights if (z - p.z) * way.z > 0]
        return (Vec((p[0], p[1], min(ahead, key=lambda z: abs(z - p.z)))) if ahead else None, None, None, None)


class Place:
    def __init__(self, z):
        self.z = z

    def __matmul__(self, v):
        return v + Vec((0, 0, self.z))


def crate(z):
    corners = [(x, y, h) for x in (-0.25, 0.25) for y in (-0.25, 0.25) for h in (-0.25, 0.25)]
    return types.SimpleNamespace(matrix_world=Place(z), bound_box=corners, dimensions=(0.5, 0.5, 0.5))


class ColliderShape(unittest.TestCase):
    def shape(self, real, hull, *bodies):
        collider = mock.MagicMock(dimensions=(4, 4, 3))
        collider.data.vertices.__len__.return_value = 100
        mesh = mock.MagicMock()
        mesh.new.return_value.verts = [None] * 8
        trees = mock.Mock()
        trees.FromBMesh.side_effect = [Surfaces(*real), Surfaces(*hull)]
        with mock.patch.multiple(fx, bpy=mock.MagicMock(), bmesh=mesh, Vector=Vec, BVHTree=trees, create=True):
            return fx._collider_shape(collider, bodies)

    def test_a_crate_inside_a_room(self):
        self.assertEqual(self.shape((0, 2.8), (0, 2.8), crate(1.5)), "MESH")

    def test_a_crate_above_a_valley(self):
        self.assertEqual(self.shape((0, -10), (5, -10), crate(8)), "MESH")

    def test_a_crate_above_a_table_or_on_it(self):
        self.assertEqual(self.shape((1, 0), (1, 0), crate(3)), "CONVEX_HULL")
        self.assertEqual(self.shape((1, 0), (1, 0), crate(1.25)), "CONVEX_HULL")

    def test_one_crate_inside_is_enough(self):
        self.assertEqual(self.shape((0, 2.8), (0, 2.8), crate(9), crate(1.5)), "MESH")


if __name__ == "__main__":
    unittest.main()
