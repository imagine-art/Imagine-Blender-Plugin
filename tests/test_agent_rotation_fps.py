"""Agent commands report the rotation an object really has, and set the frame rate that was asked for.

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
for name in ("Vector", "Quaternion", "Matrix"):
    if not hasattr(mathutils, name):
        setattr(mathutils, name, object)
if PKG not in sys.modules:  # load the submodules without running the add-on's __init__
    pkg = types.ModuleType(PKG)
    pkg.__path__ = [os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), PKG)]
    sys.modules[PKG] = pkg

from imagineart_blender_bridge import commands  # noqa: E402

QUARTER_TURN = (0.0, 0.0, math.pi / 2)


def quaternion(*_):
    return types.SimpleNamespace(to_euler=lambda: QUARTER_TURN)


def turned(mode):
    """An object turned 90 degrees about Z in `mode`; like Blender, rotation_euler stays zero outside Euler modes."""
    return types.SimpleNamespace(
        name="Model", rotation_mode=mode, rotation_euler=QUARTER_TURN if mode == "XYZ" else (0.0, 0.0, 0.0),
        rotation_quaternion=quaternion(), rotation_axis_angle=(math.pi / 2, 0.0, 0.0, 1.0),
        location=(0.0, 0.0, 0.0), scale=(1.0, 1.0, 1.0))


class Rotation(unittest.TestCase):
    def test_transform_reports_the_rotation_in_every_mode(self):
        for mode in ("XYZ", "QUATERNION", "AXIS_ANGLE"):
            with self.subTest(mode), mock.patch.object(commands, "_obj", lambda name: turned(mode)), \
                    mock.patch.object(commands, "Quaternion", quaternion, create=True):
                out = commands.transform({"objects": ["Model"], "location": [1, 0, 0]})
                self.assertEqual(out["objects"][0]["rotation_deg"], [0.0, 0.0, 90.0])


class FrameRate(unittest.TestCase):
    def set_fps(self, fps):
        scene = types.SimpleNamespace(frame_start=1, frame_end=250, frame_current=1,
                                      render=types.SimpleNamespace(fps=30, fps_base=1.001))  # a 29.97 file
        with mock.patch.object(commands, "bpy", types.SimpleNamespace(context=types.SimpleNamespace(scene=scene))):
            out = commands.set_frame_range({"fps": fps})
        return out["fps"], scene.render.fps / scene.render.fps_base

    def test_whole_and_fractional_rates(self):
        for fps in (24, 23.976, 29.97, 60):
            with self.subTest(fps=fps):
                reported, real = self.set_fps(fps)
                self.assertAlmostEqual(real, fps, places=6)
                self.assertEqual(reported, fps)

    def test_zero_is_refused(self):
        with self.assertRaisesRegex(ValueError, "fps must be above 0"):
            self.set_fps(0)


if __name__ == "__main__":
    unittest.main()
