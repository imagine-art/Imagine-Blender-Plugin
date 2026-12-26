"""The kind of a generated model comes from its prompt, punctuation and all.

Run: python3 -m unittest discover tests
"""
import os
import sys
import types
import unittest

PKG = "imagineart_blender_bridge"
sys.modules.setdefault("bpy", types.ModuleType("bpy"))
mathutils = sys.modules.setdefault("mathutils", types.ModuleType("mathutils"))
for name in ("Matrix", "Quaternion", "Vector"):
    if not hasattr(mathutils, name):
        setattr(mathutils, name, tuple)
if PKG not in sys.modules:  # load the submodules without running the add-on's __init__
    pkg = types.ModuleType(PKG)
    pkg.__path__ = [os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), PKG)]
    sys.modules[PKG] = pkg

from imagineart_blender_bridge.models import kind_from_text  # noqa: E402


class KindFromText(unittest.TestCase):
    def test_word_next_to_punctuation(self):
        for text, kind in (("A red sports car.", "car"), ("a wooden chair!", "chair"), ("old oak; mossy", "tree"),
                           ("city transport (bus)", "bus"), ('a park "bench"', "bench"), ("two dogs.", "animal"),
                           ("a street light:\ncast iron", "lamp_post")):
            with self.subTest(text=text):
                self.assertEqual(kind_from_text(text), kind)

    def test_words_inside_other_words_do_not_count(self):
        for text in ("a carpet", "you can't miss it", "a scarf.", "", None):
            with self.subTest(text=text):
                self.assertIsNone(kind_from_text(text))


if __name__ == "__main__":
    unittest.main()
