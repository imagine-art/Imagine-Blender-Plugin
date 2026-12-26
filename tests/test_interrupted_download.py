"""A download that stops short is not a result, and a resumed job reuses the files it already has.

Run: python3 -m unittest discover tests
"""
import io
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

from imagineart_blender_bridge import jobs, providers  # noqa: E402


class Response(io.BytesIO):
    def __init__(self, body, length):
        super().__init__(body)
        self.headers = {} if length is None else {"Content-Length": str(length)}


class Download(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def fetch(self, body, length):
        with mock.patch.object(providers.urllib.request, "urlopen", lambda *a, **k: Response(body, length)):
            return providers.download("http://host/a.mp4?sig=secret", str(self.dir / "a.mp4"))

    def test_cut_off_download_leaves_no_file(self):
        with self.assertRaises(providers.ProviderError) as e:
            self.fetch(b"half", 10)
        self.assertNotIn("secret", str(e.exception))
        self.assertEqual(os.listdir(self.dir), [])

    def test_complete_or_unsized_download_is_kept(self):
        for length in (4, None):
            path = Path(self.fetch(b"data", length))
            self.assertEqual(path.read_bytes(), b"data")
            path.unlink()


class Resume(unittest.TestCase):
    def test_collect_again_after_one_of_two_files_landed(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        first, second = Path(tmp.name) / "1.png", Path(tmp.name) / "2.png"
        first.write_bytes(b"one")
        feature = {"id": "ia.image", "group": "image", "output": {"path": "url"}}
        job = {"id": "j1", "outdir": os.path.join(tmp.name, "out"), "files": [], "created": 0.0}
        out = {"_urls": [first.as_uri(), second.as_uri()]}
        with self.assertRaises(OSError):  # Blender goes away before the second file arrives
            jobs._collect(job, feature, out)
        second.write_bytes(b"two")
        jobs._collect(job, feature, out)
        self.assertEqual(job["status"], "downloaded")
        self.assertEqual([Path(f).read_bytes() for f in job["files"]], [b"one", b"two"])


if __name__ == "__main__":
    unittest.main()
