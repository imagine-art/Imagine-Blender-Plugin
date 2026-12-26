import importlib.util
import json
import os
import sys
import unittest
from unittest import mock

PATH = os.path.join(os.path.dirname(__file__), "..", "imagineart_blender_bridge", "timeline.py")


class Scene(dict):
    frame_start = 1
    timeline_markers = []


def load():
    stubs = {n: mock.MagicMock() for n in ("bpy", "bpy_extras", "numpy")}
    with mock.patch.dict(sys.modules, stubs):
        spec = importlib.util.spec_from_file_location("timeline_under_test", PATH)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
    return m


class BeatsAfterFpsChange(unittest.TestCase):
    def rebeat(self, **args):
        m, sc, fps = load(), Scene(), [24.0]
        m.bpy.context.scene = sc

        def analyse(path, bpm=None):
            return {"times": [0.0, 0.5, 1.0], "bpm": float(bpm or 120), "confidence": 1.0,
                    "downbeat_phase": 0, "duration": 20.0}

        with mock.patch.multiple(m, analyse=analyse, _fps=lambda s: fps[0],
                                 _pick_strip=lambda s, name: (None, "/music.wav")):
            m.beats(dict(args, markers=False))
            fps[0] = 30.0
            first = m._beat_data(sc)
            fps[0] = 60.0
            second = m._beat_data(sc)
        return first, second

    def test_given_bpm_survives_fps_changes(self):
        for data in self.rebeat(bpm=90):
            self.assertEqual(data["bpm"], 90.0)
        self.assertEqual(data["period_frames"], 40.0)

    def test_estimated_bpm_is_estimated_again(self):
        first, second = self.rebeat()
        self.assertEqual(second["bpm"], 120.0)
        self.assertIsNone(second["fixed_bpm"])


if __name__ == "__main__":
    unittest.main()
