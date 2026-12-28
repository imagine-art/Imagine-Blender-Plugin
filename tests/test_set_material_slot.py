"""set_material puts the material in the slot it was asked for, or says that the slot does not exist.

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
if not hasattr(mathutils, "Vector"):
    mathutils.Vector = tuple
if PKG not in sys.modules:  # load the submodules without running the add-on's __init__
    pkg = types.ModuleType(PKG)
    pkg.__path__ = [os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), PKG)]
    sys.modules[PKG] = pkg

from imagineart_blender_bridge import commands  # noqa: E402


class Mesh:
    """An object as far as slots go: appending a material to its data adds a slot."""

    def __init__(self, name, *materials):
        self.name, self.type = name, "MESH"
        self.material_slots = [types.SimpleNamespace(material=m) for m in materials]
        self.data = types.SimpleNamespace(materials=types.SimpleNamespace(
            append=lambda m: self.material_slots.append(types.SimpleNamespace(material=m))))

    def materials(self):
        return [getattr(s.material, "name", s.material) for s in self.material_slots]


class SetMaterialSlot(unittest.TestCase):
    def setUp(self):
        self.car = Mesh("Car", "paint", "tyres", "glass")
        self.bare = Mesh("Bare")
        obs = {o.name: o for o in (self.car, self.bare)}
        self.bpy = mock.MagicMock()
        self.bpy.data.materials.new.side_effect = lambda name: types.SimpleNamespace(name=name, use_nodes=False,
                                                                                     node_tree=mock.MagicMock(nodes=[]))
        for p in (mock.patch.object(commands, "bpy", self.bpy), mock.patch.object(commands, "_obj", obs.__getitem__)):
            p.start()
            self.addCleanup(p.stop)

    def assign(self, *names, **args):
        return commands.set_material({"objects": list(names), "name": "Blue", **args})

    def test_missing_slot_is_an_error_and_changes_nothing(self):
        for slot in (3, 7, -4):
            with self.subTest(slot), self.assertRaisesRegex(ValueError, f"Car has no material slot {slot}: it has 3"):
                self.assign("Car", slot=slot)
        self.assertEqual(self.car.materials(), ["paint", "tyres", "glass"])
        self.bpy.data.materials.new.assert_not_called()

    def test_one_object_without_the_slot_stops_all(self):
        with self.assertRaisesRegex(ValueError, "Bare has no material slot 2: it has 0"):
            self.assign("Car", "Bare", slot=2)
        self.assertEqual((self.car.materials(), self.bare.materials()), (["paint", "tyres", "glass"], []))

    def test_existing_slots_are_replaced(self):
        for slot, at in ((0, 0), (1, 1), (2, 2), (-1, 2), (None, 0)):
            with self.subTest(slot):
                self.setUp()
                self.assign("Car", slot=slot)
                self.assertEqual([i for i, m in enumerate(self.car.materials()) if m == "Blue"], [at])

    def test_first_slot_is_added_to_an_object_without_slots(self):
        for args in ({}, {"slot": 0}):
            with self.subTest(args):
                self.setUp()
                self.assign("Bare", **args)
                self.assertEqual(self.bare.materials(), ["Blue"])


if __name__ == "__main__":
    unittest.main()
