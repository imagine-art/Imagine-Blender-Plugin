"""Auto exposure can take its test picture in Blender 4.2 to 5.x, whatever output format is chosen.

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


class Render:
    def __init__(self, eevee, image_settings):
        self.__dict__.update(engines=(eevee, "CYCLES"), engine="CYCLES", image_settings=image_settings, filepath="//",
                             resolution_x=1920, resolution_y=1080, resolution_percentage=100, pixel_aspect_x=1,
                             pixel_aspect_y=1, use_motion_blur=False, use_compositing=True, use_sequencer=True,
                             use_border=False)

    def __setattr__(self, name, value):
        if name == "engine" and value not in self.engines:
            raise TypeError(f'enum "{value}" not found in {self.engines}')
        self.__dict__[name] = value


class ImageSettings5:
    """Blender 5 offers only the file formats of the chosen media type."""
    FORMATS = {"IMAGE": ("PNG", "OPEN_EXR"), "VIDEO": ("FFMPEG",)}

    def __init__(self, media_type, file_format):
        self.__dict__.update(media_type=media_type, file_format=file_format, color_depth="8", color_mode="RGB")

    def __setattr__(self, name, value):
        if name == "file_format" and value not in self.FORMATS[self.media_type]:
            raise TypeError(f'enum "{value}" not found in {self.FORMATS[self.media_type]}')
        self.__dict__[name] = value


class Rendered(Exception):
    pass


class ExposureMeter(unittest.TestCase):
    def meter(self, eevee, image_settings):
        """The engine and file format of the test picture; the settings must be back afterwards."""
        bpy, seen = mock.MagicMock(), []
        r = bpy.context.scene.render = Render(eevee, image_settings)

        def render(**_):
            seen.append((r.engine, image_settings.file_format))
            raise Rendered
        bpy.ops.render.render = render
        before = dict(r.__dict__), dict(image_settings.__dict__)
        with mock.patch.object(looks, "bpy", bpy), mock.patch.dict(sys.modules, {"numpy": mock.MagicMock()}):
            with self.assertRaises(Rendered):
                looks._meter_render()
        self.assertEqual((r.__dict__, image_settings.__dict__), before)
        return seen[0]

    def test_blender_4(self):
        settings = types.SimpleNamespace(file_format="PNG", color_depth="8", color_mode="RGB")
        self.assertEqual(self.meter("BLENDER_EEVEE_NEXT", settings), ("BLENDER_EEVEE_NEXT", "OPEN_EXR"))

    def test_blender_5(self):
        self.assertEqual(self.meter("BLENDER_EEVEE", ImageSettings5("IMAGE", "PNG")), ("BLENDER_EEVEE", "OPEN_EXR"))

    def test_blender_5_with_video_output(self):
        self.assertEqual(self.meter("BLENDER_EEVEE", ImageSettings5("VIDEO", "FFMPEG")), ("BLENDER_EEVEE", "OPEN_EXR"))


if __name__ == "__main__":
    unittest.main()
