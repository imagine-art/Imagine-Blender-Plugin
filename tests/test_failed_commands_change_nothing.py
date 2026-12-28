"""An import or a delete that fails leaves the scene as it was.

Run: python3 -m unittest discover tests
"""
import os
import sys
import tempfile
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

from imagineart_blender_bridge import commands  # noqa: E402


class FailedCommands(unittest.TestCase):
    def test_a_failed_import_leaves_no_collection(self):
        bpy = mock.MagicMock()
        bpy.data.objects = []
        bpy.ops.import_scene.gltf.side_effect = RuntimeError("bad glTF")
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(commands, "bpy", bpy):
            for name, error in (("notes.txt", ValueError), ("broken.glb", RuntimeError)):
                path = os.path.join(folder, name)
                open(path, "w").close()
                with self.assertRaises(error):
                    commands.import_asset({"file": path})
        bpy.data.collections.new.assert_not_called()

    def delete(self, *names):
        bpy = mock.MagicMock()
        scene = {"A": "object A", "B": "object B"}

        def find(name):
            if name not in scene:
                raise KeyError(f"no object named {name!r}")
            return scene[name]
        with mock.patch.multiple(commands, bpy=bpy, _obj=find):
            try:
                result = commands.delete({"objects": list(names)})
            except KeyError as error:
                result = error
        return result, [call[0][0] for call in bpy.data.objects.remove.call_args_list]

    def test_delete_with_a_wrong_name_deletes_nothing(self):
        result, removed = self.delete("A", "Nope", "B")
        self.assertIsInstance(result, KeyError)
        self.assertEqual(removed, [])

    def test_delete(self):
        self.assertEqual(self.delete("A", "B"), ({"deleted": ["A", "B"]}, ["object A", "object B"]))
        self.assertEqual(self.delete("A", "A"), ({"deleted": ["A"]}, ["object A"]))


if __name__ == "__main__":
    unittest.main()
