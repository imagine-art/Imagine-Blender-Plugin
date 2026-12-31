"""Runs where Blender's Python is: `pip install bpy`, then `python -m unittest discover tests`."""
import importlib.util
import os
import tempfile
import unittest

try:
    import bpy
except ImportError:
    bpy = None

PATH = os.path.join(os.path.dirname(__file__), "..", "imagineart_blender_bridge", "export.py")


@unittest.skipUnless(bpy, "needs bpy")
class LeftOut(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location("export", PATH)
        self.export = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.export)
        bpy.ops.wm.read_factory_settings(use_empty=True)
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        for name in ("Shown", "Off", "Closed eye", "Wheel"):
            bpy.ops.mesh.primitive_cube_add()
            bpy.context.object.name = name
        bpy.data.objects["Off"].hide_viewport = True
        bpy.data.objects["Closed eye"].hide_set(True)
        rig = bpy.data.objects.new("Rig", None)
        bpy.context.scene.collection.objects.link(rig)
        bpy.data.objects["Wheel"].parent = rig
        bpy.data.objects.new("Loose", bpy.data.objects["Shown"].data)

    def run_export(self, *names):
        res = self.export.export_scene({"file": os.path.join(self.folder.name, "out.glb"), "preset": "gltf",
                                        "objects": list(names), "verify": False})
        return [o["name"] for o in res["objects"]], [w for w in res["warnings"] if w.startswith("not exported")]

    def test_everything_exported_gives_no_warning(self):
        self.assertEqual(self.run_export("Shown", "Wheel"), (["Shown", "Wheel"], []))

    def test_each_object_left_out_is_named_with_the_reason(self):
        done, warnings = self.run_export("Shown", "Off", "Closed eye", "Rig", "Loose")
        self.assertEqual(done, ["Shown"])
        self.assertEqual(len(warnings), 4)
        for name, why in (("Off", "hidden"), ("Closed eye", "hidden"), ("Rig", "children"), ("Loose", "view layer")):
            self.assertTrue(any(f": {name} " in w and why in w for w in warnings), (name, warnings))

    def test_nothing_left_says_why(self):
        with self.assertRaisesRegex(RuntimeError, "Off is hidden"):
            self.run_export("Off")


if __name__ == "__main__":
    unittest.main()
