"""Bar markers stay on the music's downbeats when the start of the sound strip is trimmed.

Run: python3 -m unittest discover tests
"""
import importlib.util
import json
import os
import sys
import types
import unittest
from unittest import mock

PATH = os.path.join(os.path.dirname(__file__), "..", "imagineart_blender_bridge", "timeline.py")


class Scene(dict):
    timeline_markers = []


def load():
    stubs = {n: mock.MagicMock() for n in ("bpy", "bpy_extras", "numpy")}
    with mock.patch.dict(sys.modules, stubs):
        spec = importlib.util.spec_from_file_location("timeline_under_test", PATH)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
    return m


class BarsOnTrimmedStrip(unittest.TestCase):
    def bars(self, trim, phase=0):
        """Which beats of the file get a bar marker: 16 beats, 12 frames apart, with `trim` frames cut off the front."""
        m, sc = load(), Scene()
        m.bpy.context.scene = sc
        strip = types.SimpleNamespace(name="music", frame_start=1, frame_final_start=1 + trim, frame_final_end=193)
        song = {"times": [i * 0.5 for i in range(16)], "bpm": 120.0, "confidence": 1.0, "downbeat_phase": phase,
                "duration": 8.0}
        with mock.patch.multiple(m, analyse=lambda path, bpm=None: song, _fps=lambda s: 24.0,
                                 _pick_strip=lambda s, name: (strip, "/music.wav")):
            m.beats({"markers": False})
        return [(f - 1) // 12 for f in json.loads(sc[m.BEATS_KEY])["bars"]]

    def test_untrimmed(self):
        self.assertEqual(self.bars(0), [0, 4, 8, 12])
        self.assertEqual(self.bars(0, phase=2), [2, 6, 10, 14])

    def test_trimmed_front_keeps_the_downbeats(self):
        for beats_cut in (1, 2, 3):
            with self.subTest(beats_cut):
                self.assertEqual(self.bars(beats_cut * 12), [4, 8, 12])
        self.assertEqual(self.bars(4 * 12), [4, 8, 12])
        self.assertEqual(self.bars(3 * 12, phase=2), [6, 10, 14])


if __name__ == "__main__":
    unittest.main()
