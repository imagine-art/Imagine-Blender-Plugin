"""Building a second kind of environment keeps the anchors of the first.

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
stub("mathutils", Vector=tuple, Euler=tuple, Matrix=tuple, Quaternion=tuple, noise=None)
stub("bmesh")
stub("bpy_extras")
if PKG not in sys.modules:  # load the submodules without running the add-on's __init__
    pkg = types.ModuleType(PKG)
    pkg.__path__ = [os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), PKG)]
    sys.modules[PKG] = pkg

from imagineart_blender_bridge import envgen  # noqa: E402


class Empty(dict):
    def __init__(self, name):
        super().__init__()
        self.name = name


class Objects(dict):
    def new(self, name, _data):
        self[name] = Empty(name)
        return self[name]

    def remove(self, ob, **_):
        del self[ob.name]

    def __iter__(self):
        return iter(self.values())


class AnchorsOfTwoKinds(unittest.TestCase):
    def setUp(self):
        self.bpy = mock.MagicMock()
        self.bpy.data.objects = Objects()
        for name, value in (("bpy", self.bpy), ("Vector", list), ("_anchor_info", lambda e: e["ia_env"])):
            patch = mock.patch.object(envgen, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        for kind, name in (("street", "camera_spot"), ("street", "crossing"), ("interior", "camera_spot"), ("interior", "door")):
            envgen._anchor(mock.MagicMock(), kind, name, (0, 0, 0))

    def test_both_kinds_keep_all_their_anchors(self):
        self.assertEqual(envgen.env_anchors({"kind": "street"})["anchors"], {"camera_spot": "street", "crossing": "street"})
        self.assertEqual(envgen.env_anchors({"kind": "interior"})["anchors"], {"camera_spot": "interior", "door": "interior"})

    def test_the_full_list_shows_both(self):
        self.assertEqual(envgen.env_anchors({})["anchors"], {"camera_spot": "street", "crossing": "street",
                                                             "interior camera_spot": "interior", "door": "interior"})


if __name__ == "__main__":
    unittest.main()
