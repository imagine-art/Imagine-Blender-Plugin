"""A 3D address can serve the preview PNG for a while: the file is fetched again until it is glTF.

Run: python3 -m unittest discover tests
"""
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

PKG = "imagineart_blender_bridge"
sys.modules.setdefault("bpy", types.ModuleType("bpy"))
if PKG not in sys.modules:  # load the submodules without running the add-on's __init__
    pkg = types.ModuleType(PKG)
    pkg.__path__ = [os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), PKG)]
    sys.modules[PKG] = pkg

from imagineart_blender_bridge import jobs  # noqa: E402

PNG, GLB = b"\x89PNG preview", b"glTF model"


class ModelRedownload(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.source = Path(tmp.name) / "served.glb"
        self.job = {"id": "j1", "outdir": os.path.join(tmp.name, "out"), "files": [], "created": 0.0}
        self.feature = {"id": "ia.model3d", "group": "model3d", "output": {"path": "url", "ext": ".glb"}}

    def collect(self, served, later):
        """Serve `served` first, then each of `later` after one wait."""
        self.source.write_bytes(served)
        later = iter(later)
        with mock.patch.object(jobs.time, "sleep", lambda s: self.source.write_bytes(next(later))):
            jobs._collect(self.job, self.feature, {"_urls": [self.source.as_uri()]})
        self.assertEqual(self.job["status"], "downloaded")
        self.assertEqual(len(self.job["files"]), 1)
        return Path(self.job["files"][0]).read_bytes()

    def test_preview_first_then_model(self):
        self.assertEqual(self.collect(PNG, [PNG, GLB]), GLB)

    def test_model_at_once_is_not_fetched_again(self):
        self.assertEqual(self.collect(GLB, []), GLB)


if __name__ == "__main__":
    unittest.main()
