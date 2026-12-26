import importlib.util
import os
import sys
import unittest
from types import SimpleNamespace as NS
from unittest import mock

PATH = os.path.join(os.path.dirname(__file__), "..", "imagineart_blender_bridge", "motion.py")


def load():
    stubs = {n: mock.MagicMock() for n in ("bpy", "bpy_extras", "mathutils")}
    with mock.patch.dict(sys.modules, stubs):
        spec = importlib.util.spec_from_file_location("motion_under_test", PATH)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
    return m


class Rotation:
    """Behaves like a mathutils.Matrix for the calls _walk_one makes."""

    def __matmul__(self, other):
        return self

    x, y = 0.0, -1.0

    def to_euler(self, order, compat=None):
        if order not in ("XYZ", "XZY", "YXZ", "YZX", "ZXY", "ZYX"):
            raise ValueError(f"Matrix.to_euler(): invalid euler order '{order}'")
        return (0.0, 0.0, 0.0)


class Path:
    length = 1.0

    def __init__(self, pts):
        pass

    def pos(self, s):
        return NS(x=0.0, y=s, z=0.0)

    def tangent(self, s, d):
        return NS(x=0.0, y=1.0)


class Obj(dict):
    name = "Person"
    __hash__ = object.__hash__

    def __init__(self, mode):
        super().__init__()
        self.rotation_mode, self.rotation_euler = mode, (0.0, 0.0, 0.0)


class WalkRotationMode(unittest.TestCase):
    def walk(self, mode, card=False):
        m, keys, obj = load(), [], Obj(mode)
        matrix = mock.MagicMock()
        matrix.Rotation.return_value = Rotation()
        with mock.patch.multiple(
                m, Path=Path, Matrix=matrix, _fps=lambda: 24.0, _fillet=mock.MagicMock(),
                _densify=mock.MagicMock(), _rest=lambda o: (None, Rotation(), 0.0), _is_card=lambda o: card,
                _clear=mock.MagicMock(), _key_vec=lambda o, path, frames, vecs: keys.append(path)):
            m._walk_one(obj, [], 1.0, 1, 0.0, ground=False)
        return obj, keys

    def test_gltf_model_walks_and_turns(self):
        for mode in ("QUATERNION", "AXIS_ANGLE"):
            obj, keys = self.walk(mode)
            self.assertEqual(obj.rotation_mode, "XYZ")
            self.assertEqual(keys, ["location", "rotation_euler"])

    def test_euler_order_is_kept(self):
        self.assertEqual(self.walk("ZXY")[0].rotation_mode, "ZXY")

    def test_card_rotation_is_left_alone(self):
        obj, keys = self.walk("QUATERNION", card=True)
        self.assertEqual(obj.rotation_mode, "QUATERNION")
        self.assertEqual(keys, ["location"])


if __name__ == "__main__":
    unittest.main()
