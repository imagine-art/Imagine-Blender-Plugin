"""Rendering a video, a review or a playblast leaves the scene's output settings as they were.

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
stub("bpy_extras.object_utils", world_to_camera_view=None)
if PKG not in sys.modules:  # load the submodules without running the add-on's __init__
    pkg = types.ModuleType(PKG)
    pkg.__path__ = [os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), PKG)]
    sys.modules[PKG] = pkg

from imagineart_blender_bridge import cine, studio  # noqa: E402


class ImageSettings:
    """As in Blender: another file type also changes the colour mode and depth."""

    def __init__(self, fmt, mode, depth):
        self.__dict__.update(file_format=fmt, color_mode=mode, color_depth=depth, exr_codec="ZIP")

    def __setattr__(self, name, value):
        self.__dict__[name] = value
        if name == "file_format":
            self.__dict__["color_depth"] = "16" if value == "OPEN_EXR" else "8"
            if value == "FFMPEG":
                self.__dict__["color_mode"] = "RGB"

    def now(self):
        return self.file_format, self.color_mode, self.color_depth


FORMATS = [("OPEN_EXR", "RGBA", "32"), ("PNG", "RGBA", "16")]


class OutputSettingsKept(unittest.TestCase):
    def scene(self, fmt):
        ff = types.SimpleNamespace(format="MKV", codec="H264", constant_rate_factor="MEDIUM", audio_codec="NONE")
        return types.SimpleNamespace(render=types.SimpleNamespace(image_settings=ImageSettings(*fmt), ffmpeg=ff,
                                                                  use_file_extension=True))

    def test_a_video_render(self):
        for fmt in FORMATS:
            sc, keep = self.scene(fmt), cine._Keep()
            im = sc.render.image_settings
            keep.keep_output(sc)
            keep.set(im, "file_format", "FFMPEG")
            self.assertEqual(im.now(), ("FFMPEG", "RGB", "8"))
            keep.restore()
            self.assertEqual(im.now(), fmt)

    def test_a_review_still(self):
        for fmt in FORMATS:
            sc, keep = self.scene(fmt), cine._Keep()
            cine._still_png(keep, sc)
            keep.restore()
            self.assertEqual(sc.render.image_settings.now(), fmt)

    def test_a_playblast(self):
        for fmt in FORMATS:
            bpy, commands = mock.MagicMock(), mock.MagicMock()
            commands._view3d.return_value = (None, None, None)
            im = bpy.context.scene.render.image_settings = ImageSettings(*fmt)
            files = mock.MagicMock()
            files.glob.return_value = []
            with mock.patch.multiple(studio, bpy=bpy, commands=commands, glob=files, os=mock.MagicMock()):
                with self.assertRaises(RuntimeError):  # there is no video here: only the settings count
                    studio.playblast()
            self.assertEqual(im.now(), fmt)


if __name__ == "__main__":
    unittest.main()
