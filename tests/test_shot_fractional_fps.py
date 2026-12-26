"""shot and sequence set the frame rate that was asked for, including NTSC rates like 29.97.

Run: python3 -m unittest discover tests
"""
import os
import sys
import types
import unittest
from unittest import mock

PKG = "imagineart_blender_bridge"
sys.modules.setdefault("bpy", types.ModuleType("bpy"))
for stub, names in (("numpy", ()), ("mathutils", ("Vector", "Quaternion", "Matrix")), ("bpy_extras", ()),
                    ("bpy_extras.object_utils", ("world_to_camera_view",))):
    try:
        __import__(stub)
    except ImportError:
        sys.modules[stub] = types.ModuleType(stub)
    module = sys.modules[stub]
    for name in names:
        if not hasattr(module, name):
            setattr(module, name, lambda *a: None)
if PKG not in sys.modules:  # load the submodules without running the add-on's __init__
    pkg = types.ModuleType(PKG)
    pkg.__path__ = [os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), PKG)]
    sys.modules[PKG] = pkg

from imagineart_blender_bridge import cine, timeline  # noqa: E402


class Applied(Exception):
    """Raised by the first step after the frame rate is set, to stop there."""


def stop(*_, **__):
    raise Applied


def scene():
    return types.SimpleNamespace(frame_start=1, frame_end=250, frame_current=1,
                                 render=types.SimpleNamespace(fps=24, fps_base=1.0))


class FrameRate(unittest.TestCase):
    def rate_after(self, module, call, patches, fps):
        sc = scene()
        bpy = types.SimpleNamespace(context=types.SimpleNamespace(scene=sc))
        with mock.patch.object(module, "bpy", bpy), mock.patch.multiple(**patches):
            with self.assertRaises(Applied):
                call(fps)
        return sc.render.fps / sc.render.fps_base

    def shot(self, fps):
        patches = dict(target=cine, _target=lambda t: ([], None), _keep_items=lambda k: [], _camera=stop)
        return self.rate_after(cine, lambda f: cine.shot({"target": "Cube", "fps": f}), patches, fps)

    def sequence(self, fps):
        patches = dict(target=timeline, _fps=stop)
        return self.rate_after(timeline, lambda f: timeline.sequence({"shots": [{"target": "Cube"}], "fps": f}),
                               patches, fps)

    def test_whole_and_fractional_rates(self):
        for command in (self.shot, self.sequence):
            for fps in (23.976, 29.97, 30, 59.94):
                with self.subTest(command=command.__name__, fps=fps):
                    self.assertAlmostEqual(command(fps), fps, places=6)

    def test_negative_rate_is_refused(self):
        sc = scene()
        with self.assertRaisesRegex(ValueError, "fps must be above 0"):
            cine._set_fps(sc, -5)
        self.assertEqual((sc.render.fps, sc.render.fps_base), (24, 1.0))


if __name__ == "__main__":
    unittest.main()
