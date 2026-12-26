import importlib.util
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

PATH = os.path.join(os.path.dirname(__file__), "..", "imagineart_blender_bridge", "thumb_worker.py")


def load():
    """The worker runs main() on import: give it an empty job list."""
    bpy = mock.MagicMock()
    with tempfile.TemporaryDirectory() as d:
        spec_file = os.path.join(d, "spec.json")
        with open(spec_file, "w") as f:
            json.dump([], f)
        with mock.patch.dict(sys.modules, {"bpy": bpy, "mathutils": mock.MagicMock()}), \
                mock.patch.object(sys, "argv", ["blender", "--", spec_file]):
            spec = importlib.util.spec_from_file_location("thumb_worker_under_test", PATH)
            m = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(m)
    return m


class Strips(list):
    def __init__(self, render):
        super().__init__()
        self.render, self.added = render, []

    def __bool__(self):
        return False

    def new_movie(self, name, path, channel, start, fit_method="ORIGINAL"):
        # Blender works out the fit from the render size at the moment the strip is added
        self.added.append((fit_method, self.render.resolution_x, self.render.resolution_y))
        strip = mock.MagicMock(frame_final_duration=48)
        self.append(strip)
        return strip


class VideoThumbnail(unittest.TestCase):
    def test_whole_frame_fits_and_no_strip_is_left_behind(self):
        m = load()
        scene = m.bpy.context.scene
        strips = Strips(scene.render)
        scene.sequence_editor_create.return_value.strips = strips
        for size, expected in (((1920, 1080), (256, 144)), ((480, 854), (144, 256))):
            m.bpy.data.movieclips.load.return_value.size = size
            m._video({"src": "v.mp4", "out": "v.png"})
            self.assertEqual(strips.added[-1], ("FIT",) + expected)
            self.assertEqual(list(strips), [])


if __name__ == "__main__":
    unittest.main()
