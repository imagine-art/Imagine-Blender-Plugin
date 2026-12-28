"""The fog of a look has a material with nodes, also in Blender 4.x where a new material starts without them.

Run: python3 -m unittest discover tests
"""
import os
import sys
import types
import unittest
from unittest import mock

PKG = "imagineart_blender_bridge"
sys.modules.setdefault("bpy", types.ModuleType("bpy"))
mathutils = sys.modules.setdefault("mathutils", types.ModuleType("mathutils"))
for name in ("Vector", "Euler", "Matrix", "Quaternion"):
    if not hasattr(mathutils, name):
        setattr(mathutils, name, tuple)
if PKG not in sys.modules:  # load the submodules without running the add-on's __init__
    pkg = types.ModuleType(PKG)
    pkg.__path__ = [os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), PKG)]
    sys.modules[PKG] = pkg

from imagineart_blender_bridge import looks  # noqa: E402


class Vec:
    def __init__(self, xyz):
        self.x, self.y, self.z = xyz

    def copy(self):
        return Vec((self.x, self.y, self.z))


class Material:
    """What bpy.data.materials.new returns: 4.x makes the node tree when use_nodes is set, 5.x right away."""

    def __init__(self, nodes_at_first):
        self.node_tree = mock.MagicMock() if nodes_at_first else None

    def __setattr__(self, name, value):
        super().__setattr__(name, value)
        if name == "use_nodes" and value and self.node_tree is None:
            self.node_tree = mock.MagicMock()


class LookFog(unittest.TestCase):
    def fog(self, density, nodes_at_first):
        bpy, coll, mat = mock.MagicMock(), mock.MagicMock(), Material(nodes_at_first)
        bpy.context.scene.camera = None
        bpy.data.materials.new.return_value = mat
        m = {"lo": Vec((-1, -1, 0)), "hi": Vec((1, 1, 2)), "extent": 2.0, "ground_z": 0.0}
        with mock.patch.object(looks, "bpy", bpy), mock.patch.object(looks, "Vector", Vec):
            return looks._fog(None, density, (1, 1, 1), 0.3, m, coll), mat, coll

    def test_fog_gets_a_volume_in_every_version(self):
        for version, nodes_at_first in (("4.x", False), ("5.x", True)):
            with self.subTest(version):
                box, mat, coll = self.fog(0.02, nodes_at_first)
                coll.objects.link.assert_called_once_with(box)
                made = [c.args[0] for c in mat.node_tree.nodes.new.call_args_list]
                self.assertEqual(made, ["ShaderNodeOutputMaterial", "ShaderNodeVolumePrincipled"])
                mat.node_tree.links.new.assert_called_once()

    def test_no_fog_makes_nothing(self):
        box, mat, coll = self.fog(0, False)
        self.assertIsNone(box)
        coll.objects.link.assert_not_called()


if __name__ == "__main__":
    unittest.main()
