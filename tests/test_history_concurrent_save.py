"""history.json is saved by job workers and by the main thread: overlapping saves must leave a readable file.

Run: python3 -m unittest discover tests
"""
import json
import os
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock

PKG = "imagineart_blender_bridge"
sys.modules.setdefault("bpy", types.ModuleType("bpy"))
if PKG not in sys.modules:  # load the submodules without running the add-on's __init__
    pkg = types.ModuleType(PKG)
    pkg.__path__ = [os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), PKG)]
    sys.modules[PKG] = pkg

from imagineart_blender_bridge import jobs  # noqa: E402


class ConcurrentSave(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for p in (mock.patch.dict(os.environ, {"IAB_STATE_DIR": tmp.name}), mock.patch.dict(jobs.jobs, clear=True)):
            p.start()
            self.addCleanup(p.stop)

    def test_save_that_starts_while_another_is_writing(self):
        jobs.jobs["first"] = {"id": "first", "prompt": "castle " * 50, "status": "done"}
        writing, resume = threading.Event(), threading.Event()

        def paused_dump(obj, f, **kw):  # the "slow" save stops half way through its file
            text = json.dumps(obj, **kw)
            if threading.current_thread().name == "slow":
                f.write(text[:20])
                f.flush()
                writing.set()
                resume.wait(10)
                f.write(text[20:])
            else:
                f.write(text)

        with mock.patch.object(jobs.json, "dump", paused_dump):
            slow = threading.Thread(target=jobs._save_history, name="slow")
            slow.start()
            self.assertTrue(writing.wait(10))
            jobs.jobs["second"] = {"id": "second", "status": "queued"}
            other = threading.Thread(target=jobs._save_history)
            other.start()
            other.join(0.5)  # without a lock it finishes here; with one it waits for the slow save
            resume.set()
            slow.join(10)
            other.join(10)

        jobs.jobs.clear()
        jobs.load_history()  # what the next Blender session does
        self.assertEqual(sorted(jobs.jobs), ["first", "second"])


if __name__ == "__main__":
    unittest.main()
