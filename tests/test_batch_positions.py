"""A call in a batch sees where the calls before it put things.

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

from imagineart_blender_bridge import batch, commands  # noqa: E402


class BatchPositions(unittest.TestCase):
    """As in Blender, a move changes the object at once, but its world position only with the next update."""

    def setUp(self):
        self.location = self.world = 0
        self.seen = []
        bpy = mock.MagicMock()
        bpy.context.view_layer.update.side_effect = self.update
        known = {"move": (self.move, "edit"), "look": (self.look, "edit"), "fail": (self.fail_call, "edit")}
        for p in (mock.patch.object(batch, "bpy", bpy), mock.patch.object(commands, "COMMANDS", known),
                  mock.patch.object(batch, "snapshot", return_value={}), mock.patch.object(batch, "diff", return_value={}),
                  mock.patch.object(batch, "undo_push", return_value=True),
                  mock.patch.object(batch, "rollback", return_value={"complete": True})):
            p.start()
            self.addCleanup(p.stop)

    def update(self):
        self.world = self.location

    def move(self, args):
        self.location = args["to"]

    def look(self, args):
        self.seen.append(self.world)

    def fail_call(self, args):
        self.location = 99
        raise ValueError("no")

    def run_calls(self, *calls, **args):
        return batch.batch({"calls": [{"cmd": cmd, "args": a} for cmd, a in calls], **args})

    def test_every_call_reads_fresh_positions(self):
        out = self.run_calls(("move", {"to": 5}), ("look", {}), ("move", {"to": 8}), ("move", {"to": 9}), ("look", {}))
        self.assertTrue(out["ok"])
        self.assertEqual(self.seen, [5, 9])

    def test_the_first_call_sees_changes_from_before_the_batch(self):
        self.location = 3
        self.run_calls(("look", {}))
        self.assertEqual(self.seen, [3])

    def test_after_a_failed_call_that_is_allowed(self):
        out = self.run_calls(("fail", {}), ("look", {}), all_or_nothing=False)
        self.assertEqual((out["ok"], out["failed_at"], self.seen), (False, 0, [99]))


if __name__ == "__main__":
    unittest.main()
