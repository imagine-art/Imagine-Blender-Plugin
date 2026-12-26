"""Applying a look again must not cut weathering off from the material's own texture or colour.
Run: blender -b --factory-startup --python tests/test_look_after_weathering.py"""
import os
import sys
import unittest

try:
    import bpy
except ImportError:
    raise unittest.SkipTest("needs Blender's bpy")

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from imagineart_blender_bridge import looks, scene_kit  # noqa: E402


def upstream(sock, seen=None):
    """Names of every node feeding a socket."""
    seen = set() if seen is None else seen
    for link in sock.links:
        node = link.from_node
        if node.name not in seen:
            seen.add(node.name)
            for i in node.inputs:
                upstream(i, seen)
    return seen


def look(wet=True):
    looks.look_apply({"preset": "storm", "wet": ["street"] if wet else False, "windows": False,
                      "lamps": False, "hero": False, "auto_exposure": False})


class LookAfterWeathering(unittest.TestCase):
    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        bpy.ops.mesh.primitive_plane_add(size=20)
        street = bpy.context.object
        street.name = "street"
        self.mat = bpy.data.materials.new("asphalt")
        self.mat.use_nodes = True
        street.data.materials.append(self.mat)
        self.nt = self.mat.node_tree
        self.bsdf = looks._principled(self.mat)

    def texture(self):
        tex = self.nt.nodes.new("ShaderNodeTexImage")
        tex.name = "TEX"
        tex.image = bpy.data.images.new("t", 8, 8)
        self.nt.links.new(tex.outputs["Color"], self.bsdf.inputs["Base Color"])

    def feeds(self, socket="Base Color"):
        return upstream(self.bsdf.inputs[socket])

    def weather(self, **args):
        scene_kit.weathering("asphalt", args)

    def test_same_look_again_keeps_texture_weathering_and_wet(self):
        self.texture()
        look()
        self.weather()
        for _ in range(2):
            look()
            names = self.feeds()
            self.assertIn("TEX", names)
            self.assertTrue(any(n.startswith("IA Weather") for n in names))
            self.assertTrue(any(n.startswith("IA Look wet") for n in names))

    def test_dry_look_keeps_texture(self):
        self.texture()
        look()
        self.weather()
        look(wet=False)
        names = self.feeds()
        self.assertIn("TEX", names)
        self.assertFalse(any(n.startswith("IA Look wet") for n in names))

    def test_removing_weathering_afterwards_restores_the_texture(self):
        self.texture()
        look()
        self.weather()
        look(wet=False)
        self.weather(remove=True)
        self.assertEqual(self.feeds(), {"TEX"})
        self.assertFalse(self.bsdf.inputs["Roughness"].is_linked)

    def test_plain_colour_material_keeps_its_colour_and_roughness(self):
        red = (0.8, 0.1, 0.1, 1.0)
        self.bsdf.inputs["Base Color"].default_value = red
        self.bsdf.inputs["Roughness"].default_value = 0.9
        look()
        self.weather(dirt=0.5, edges=0, wet=0, streaks=0, kerb=0)
        look(wet=False)
        dirt = self.nt.nodes["IA Weather dirt"]
        colour = next(s for s in dirt.inputs if s.identifier == "A_Color")
        self.assertFalse(colour.is_linked)
        for got, want in zip(colour.default_value, red):
            self.assertAlmostEqual(got, want, places=5)
        rough = self.nt.nodes["IA Weather dirt roughness"].inputs[2]
        self.assertFalse(rough.is_linked)
        self.assertAlmostEqual(rough.default_value, 0.9, places=5)


if __name__ == "__main__":
    unittest.main(argv=["look"])
