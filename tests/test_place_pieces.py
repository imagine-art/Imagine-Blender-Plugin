"""A green-screen video or a facade from the gallery is built the way it was when it was made.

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

from imagineart_blender_bridge import gallery, scene_kit  # noqa: E402


class PlacePieces(unittest.TestCase):
    def place(self, kind, mode, **options):
        """The arguments the scene kit was called with."""
        item = {"id": "x", "label": "Piece", "kind": kind, "mode": mode, "file": "piece.file"}
        bpy = mock.MagicMock()
        wall = mock.MagicMock(type="MESH")
        wall.name = "Wall"
        bpy.data.objects = {"Wall": wall}
        jobs = mock.MagicMock(jobs={})
        with mock.patch.multiple(gallery, bpy=bpy, jobs=jobs), \
                mock.patch.object(scene_kit, "build", return_value="built") as build, \
                mock.patch.dict(sys.modules, {PKG + ".safety": mock.MagicMock()}), \
                mock.patch.object(sys.modules[PKG], "safety", mock.MagicMock(), create=True):
            self.assertEqual(gallery.place(item, **options), "built")
        return build.call_args[0][:3]

    def test_a_green_screen_video_stands_up_at_the_spot_with_its_height(self):
        self.assertEqual(self.place("video", "cutout_video", location=(2, 3, 0), height=2),
                         ("cutout_video", "piece.file", {"location": [2, 3, 0], "height": 2}))

    def test_a_facade_dropped_on_a_building(self):
        self.assertEqual(self.place("image", "facade", target="Wall"),
                         ("facade", "piece.file", {"targets": ["Wall"], "tile": None}))

    def test_cutouts_and_materials_as_before(self):
        self.assertEqual(self.place("image", "cutout", location=(2, 3, 0)),
                         ("cutout", "piece.file", {"location": [2, 3, 0], "height": 1.7}))
        self.assertEqual(self.place("image", "material", target="Wall"),
                         ("material", "piece.file", {"targets": ["Wall"], "tile": 1.0}))


if __name__ == "__main__":
    unittest.main()
