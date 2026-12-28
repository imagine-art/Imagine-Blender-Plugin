"""An external job whose file cannot be imported ends as failed, and does not stay "generating" for good.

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

from imagineart_blender_bridge import jobs  # noqa: E402


class ExternalImportFails(unittest.TestCase):
    def setUp(self):
        self.job = {"id": "x-1", "label": "Chair", "endpoint": "external", "status": "generating", "created": 0}
        self.link, self.save = mock.MagicMock(), mock.MagicMock()
        for patch in (mock.patch.multiple(jobs, link=self.link, _save_history=self.save, adopt=lambda f, group: f),
                      mock.patch.dict(jobs.jobs, {"x-1": self.job})):
            patch.start()
            self.addCleanup(patch.stop)

    def finish(self, **result):
        with mock.patch.object(jobs, "import_media", **result):
            return jobs.finish_external("x-1", ["chair.glb"], "model")

    def test_a_broken_file_ends_the_job_and_is_still_reported(self):
        with self.assertRaisesRegex(RuntimeError, "bad glTF"):
            self.finish(side_effect=RuntimeError("bad glTF"))
        self.assertEqual(self.job["status"], "import failed")
        self.assertIn(self.job["status"], jobs.TERMINAL)
        self.assertEqual(self.job["error"], "RuntimeError: bad glTF")
        self.assertEqual(self.job["files"], ["chair.glb"])
        self.assertEqual(self.link.event.call_args[0][0], "job_failed")
        self.save.assert_called()

    def test_a_good_file_is_done(self):
        self.finish(return_value=["Chair"])
        self.assertEqual((self.job["status"], self.job["imported"]), ("done", ["Chair"]))


if __name__ == "__main__":
    unittest.main()
