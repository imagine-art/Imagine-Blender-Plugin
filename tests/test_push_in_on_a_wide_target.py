"""A push-in moves the camera also when the target is held by the width of the frame, as in a vertical video.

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


def project(size, distance, _aim, th, tv):
    """Where the edges of a target of this width and height land, from this far away."""
    w, h = size[0] / 2 / (distance * th), size[1] / 2 / (distance * tv)
    return [-w, w], [-h, h]


class PushInOnAWideTarget(unittest.TestCase):
    CAR, PERSON = (4.5, 1.5), (0.5, 1.8)

    def distances(self, size, far=0.36, near=0.562, th=0.2, tv=0.36):
        with mock.patch.object(cine, "_project", project):
            return [cine._solve(size, None, lambda d: d, th, tv, fill, fill / near) for fill in (far, near)]

    def test_a_car_in_a_vertical_video_gets_closer(self):
        far, near = self.distances(self.CAR)
        self.assertAlmostEqual(far / near, 0.562 / 0.36, places=3)

    def test_the_closest_point_is_as_close_as_before(self):
        self.assertAlmostEqual(self.distances(self.CAR)[1], 4.5 / 2 / (0.2 * 0.9), places=3)

    def test_a_person_still_goes_by_height(self):
        far, near = self.distances(self.PERSON)
        self.assertAlmostEqual(far, 1.8 / 2 / (0.36 * 0.36), places=3)
        self.assertAlmostEqual(near, 1.8 / 2 / (0.36 * 0.562), places=3)


if __name__ == "__main__":
    unittest.main()
