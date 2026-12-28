"""set_camera look_at turns the camera in every rotation mode and under a parent, and leaves its location alone.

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

from imagineart_blender_bridge import commands  # noqa: E402


class Vec:
    def __init__(self, v):
        self.x, self.y, self.z = v

    def __iter__(self):
        return iter((self.x, self.y, self.z))

    def __add__(self, o):
        return Vec(a + b for a, b in zip(self, o))

    def __sub__(self, o):
        return Vec(a - b for a, b in zip(self, o))

    def to_track_quat(self, track, up):
        return "turned to", track, up, tuple(self)

    def copy(self):
        return Vec(self)


class World:
    def __init__(self, place):
        self.place = place

    def decompose(self):
        return self.place, "old turn", "scale"


class SetCameraLookAt(unittest.TestCase):
    def test_the_camera_is_turned_in_the_world_and_keeps_its_location(self):
        camera = types.SimpleNamespace(location=Vec((0, -10, 2)), matrix_world=World(Vec((12, -4, 2))))  # under a parent
        matrix = types.SimpleNamespace(LocRotScale=lambda place, turn, scale: (tuple(place), turn, scale))
        bpy = mock.MagicMock()
        with mock.patch.object(commands, "bpy", bpy), mock.patch.object(sys.modules["mathutils"], "Vector", Vec), \
                mock.patch.object(sys.modules["mathutils"], "Matrix", matrix):
            commands._aim(camera, [0, 0, 1])
        bpy.context.view_layer.update.assert_called_once()
        self.assertEqual(camera.matrix_world, ((12, -4, 2), ("turned to", "-Z", "Y", (-12, 4, -1)), "scale"))
        self.assertEqual(tuple(camera.location), (0, -10, 2))
        self.assertFalse(hasattr(camera, "rotation_euler"))  # Blender ignores it in the other rotation modes


if __name__ == "__main__":
    unittest.main()
