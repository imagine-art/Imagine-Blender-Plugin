"""gallery.place puts a model where it was asked to, also when a size or a height is given.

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

from imagineart_blender_bridge import gallery  # noqa: E402

ITEM = {"id": "20260101-000000-abcdef", "label": "Chair", "kind": "model", "mode": "model", "file": "chair.glb"}


class PlaceKeepsTheSpot(unittest.TestCase):
    def place(self, **options):
        """What moved the model, in order."""
        moves = []
        jobs = mock.MagicMock()
        jobs.import_media.return_value = ["Chair"]
        jobs._world_bounds.return_value = None
        jobs.place_beside_scene.side_effect = lambda objs: moves.append("beside the scene")
        with mock.patch.multiple(gallery, bpy=mock.MagicMock(), jobs=jobs, Vector=tuple,
                                 _set_size=lambda objs, size: size, _set_height=lambda objs, height: height,
                                 _ground_point=lambda loc, objs: loc,
                                 _move_to=lambda objs, loc: moves.append(loc)), \
                mock.patch.dict(sys.modules, {PKG + ".safety": mock.MagicMock()}), \
                mock.patch.object(sys.modules[PKG], "safety", mock.MagicMock(), create=True):
            gallery.bpy.context.selected_objects = []
            gallery.place(ITEM, **options)
        return moves

    def test_a_location_with_a_size_or_height(self):
        for option in ({}, {"size": 2}, {"height": 2}, {"size": 2, "name": "Seat"}):
            self.assertEqual(self.place(location=(10, 5, 0), **option), [(10, 5, 0)], option)

    def test_without_a_location_it_goes_beside_the_scene(self):
        for option in ({"size": 2}, {"height": 2}, {"size": 2, "name": "Seat"}):
            self.assertEqual(self.place(**option), ["beside the scene"], option)


if __name__ == "__main__":
    unittest.main()
