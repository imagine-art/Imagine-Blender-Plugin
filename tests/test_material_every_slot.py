"""A generated material or facade goes on the whole mesh, not only the faces in its first material slot.

Run: python3 -m unittest discover tests
"""
import os
import sys
import types
import unittest
from unittest import mock

PKG = "imagineart_blender_bridge"
sys.modules.setdefault("bpy", types.ModuleType("bpy"))
if PKG not in sys.modules:  # load the submodules without running the add-on's __init__
    pkg = types.ModuleType(PKG)
    pkg.__path__ = [os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), PKG)]
    sys.modules[PKG] = pkg

with mock.patch.dict(sys.modules, {"mathutils": mock.MagicMock()}):
    from imagineart_blender_bridge import scene_kit  # noqa: E402


class Mesh:
    """An object as far as slots go: appending a material to its data adds a slot."""

    def __init__(self, *materials):
        self.name, self.type = "Wall", "MESH"
        self.material_slots = [types.SimpleNamespace(material=m) for m in materials]
        self.data = types.SimpleNamespace(materials=types.SimpleNamespace(
            append=lambda m: self.material_slots.append(types.SimpleNamespace(material=m))))

    def materials(self):
        return [s.material for s in self.material_slots]


class EverySlot(unittest.TestCase):
    def apply(self, make, ob):
        bpy = mock.MagicMock()
        bpy.data.objects.get.return_value = ob
        bpy.data.materials.__iter__.return_value = iter([])
        image = mock.MagicMock(size=[8, 8])
        image.name = "brick.png"
        with mock.patch.object(scene_kit, "bpy", bpy), mock.patch.object(scene_kit, "_image", lambda p: image), \
                mock.patch.object(scene_kit, "_sock"):  # sockets of nodes that are stand-ins here
            make("brick.png", [ob.name])
        return bpy.data.materials.new.return_value

    def test_material_and_facade_replace_all_slots(self):
        for make in (scene_kit.make_material, scene_kit.make_facade):
            with self.subTest(make.__name__):
                ob = Mesh("paint", None, "trim")
                made = self.apply(make, ob)
                self.assertEqual(ob.materials(), [made] * 3)

    def test_mesh_without_slots_gets_one(self):
        ob = Mesh()
        made = self.apply(scene_kit.make_material, ob)
        self.assertEqual(ob.materials(), [made])


if __name__ == "__main__":
    unittest.main()
