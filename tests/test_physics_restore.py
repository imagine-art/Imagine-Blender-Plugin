"""Physics must leave parents and animation as it found them.
Run: blender -b --factory-startup --python tests/test_physics_restore.py"""
import os
import sys
import unittest

try:
    import bpy
except ImportError:
    raise unittest.SkipTest("needs Blender's bpy")

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from imagineart_blender_bridge import fx  # noqa: E402


def cube(name, at):
    bpy.ops.mesh.primitive_cube_add(size=1, location=at)
    o = bpy.context.object
    o.name = name
    return o


def animate(o, x0, x1):
    z = o.location.z
    for f, x in ((1, x0), (20, x1)):
        o.location = (x, 0, z)
        o.keyframe_insert("location", frame=f)
    bpy.context.scene.frame_set(1)


def at(o, frame):
    bpy.context.scene.frame_set(frame)
    bpy.context.view_layer.update()
    return [round(v, 2) for v in o.matrix_world.translation]


def physics(kind, **args):
    return fx.physics({"kind": kind, "objects": ["Box"], **args})


class PhysicsRestore(unittest.TestCase):
    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        sc = bpy.context.scene
        sc.frame_start, sc.frame_end = 1, 20

    def parented(self):
        root = bpy.data.objects.new("Root", None)
        bpy.context.scene.collection.objects.link(root)
        root.location = (5, 0, 3)
        box = cube("Box", (0, 0, 0))
        bpy.context.view_layer.update()
        box.parent = root
        box.matrix_parent_inverse.translation = (1, 0, 0)
        return box, root

    def test_clear_puts_a_child_back_under_its_parent(self):
        box, root = self.parented()
        for kind in ("rigid", "destruction"):
            physics(kind)
            physics("clear")
            self.assertEqual((box.parent, at(box, 1)), (root, [6, 0, 3]))

    def test_rerun_starts_from_the_parented_position(self):
        box, _root = self.parented()
        physics("rigid")
        physics("rigid")
        self.assertEqual(at(box, 1)[:2], [6, 0])

    def test_clear_keeps_the_animation_the_object_had(self):
        box = cube("Box", (0, 0, 3))
        animate(box, 0, 8)
        action = box.animation_data.action
        for args in ({}, {"impulse": [1, 0, 0]}, {"impulse": [1, 0, 0], "bake": False}):
            physics("rigid", **args)
            physics("rigid", **args)
            physics("clear")
            self.assertEqual(box.animation_data.action, action)
            self.assertEqual((at(box, 1), at(box, 20)), ([0, 0, 3], [8, 0, 3]))
        self.assertEqual(list(bpy.data.actions), [action])

    def test_cloth_leaves_an_animated_collider_animated(self):
        cube("Box", (0, 0, 2))
        ball = cube("Ball", (0, 0, 0))
        animate(ball, -1, 1)
        physics("cloth", collider=["Ball"], bake=False)
        fx.physics({"kind": "clear", "objects": ["Box"], "collider": ["Ball"]})
        self.assertEqual((at(ball, 1), at(ball, 20)), ([-1, 0, 0], [1, 0, 0]))

    def test_cloth_accepts_a_plain_number_for_drop(self):
        box = cube("Box", (0, 0, 2))
        physics("cloth", drop=3, bake=False)
        self.assertEqual(box.location.z, 5)


if __name__ == "__main__":
    result = unittest.main(argv=["physics"], exit=False).result
    sys.exit(not result.wasSuccessful())
