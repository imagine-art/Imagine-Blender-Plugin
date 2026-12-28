"""Changing a pulse on the beat leaves the object where the user has moved it since.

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

from imagineart_blender_bridge import timeline  # noqa: E402


class Drum(dict):
    """An object with custom properties whose keyed values are only remembered as curves."""
    name, rotation_mode = "Drum", "XYZ"

    def __init__(self):
        super().__init__()
        self.location, self.rotation_euler, self.scale = [0.0, 0.0, 1.0], [0.0, 0.0, 0.0], [1.0, 1.0, 1.0]
        self.curves = []

    def keyframe_insert(self, prop, index, frame):
        for i in (range(3) if index == -1 else [index]):
            if (prop, i) not in [(c.data_path, c.array_index) for c in self.curves]:
                self.curves.append(mock.MagicMock(data_path=prop, array_index=i, keyframe_points=[]))


class OnBeatsRerun(unittest.TestCase):
    def pulse(self, drum, **args):
        find = lambda _idb, path: (types.SimpleNamespace(fcurves=drum.curves),  # noqa: E731
                                   [c for c in drum.curves if c.data_path == path])
        numbers = types.SimpleNamespace(median=lambda v: v[0], diff=lambda v: [b - a for a, b in zip(v, v[1:])])
        with mock.patch.multiple(timeline, bpy=mock.MagicMock(), _obj=lambda name: drum, _fcurves_for=find, np=numbers):
            return timeline.on_beats({"object": "Drum", "beats": [1, 13, 25], **args})

    def test_a_moved_object_stays_and_only_the_pulsed_axis_rests(self):
        drum = Drum()
        self.pulse(drum, property="location", amount=0.3)
        drum.location = [5.0, 2.0, 1.3]  # moved by the user; z is wherever the pulse was
        self.assertEqual(self.pulse(drum, property="location", amount=0.5)["rest"], [5.0, 2.0, 1.0])
        self.assertEqual(drum.location, [5.0, 2.0, 1.0])

    def test_a_turned_object_keeps_its_heading(self):
        drum = Drum()
        self.pulse(drum, property="rotation_euler", axis="X")
        drum.rotation_euler = [0.2, 0.0, 1.0]
        self.assertEqual(self.pulse(drum, property="rotation_euler", axis="X")["rest"], [0.0, 0.0, 1.0])

    def test_a_scale_pulse_does_not_grow_with_every_rerun(self):
        drum = Drum()
        self.pulse(drum, property="scale", amount=0.5)
        drum.scale = [1.5, 1.5, 1.5]  # in the middle of a pulse
        self.assertEqual(self.pulse(drum, property="scale", amount=0.1)["rest"], [1.0, 1.0, 1.0])


if __name__ == "__main__":
    unittest.main()
