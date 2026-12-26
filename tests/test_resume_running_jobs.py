"""resume() picks up jobs left over from a closed Blender; jobs running in this session are not its business.

Run: python3 -m unittest discover tests
"""
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

PKG = "imagineart_blender_bridge"
sys.modules.setdefault("bpy", types.ModuleType("bpy"))
if PKG not in sys.modules:  # load the submodules without running the add-on's __init__
    pkg = types.ModuleType(PKG)
    pkg.__path__ = [os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), PKG)]
    sys.modules[PKG] = pkg

from imagineart_blender_bridge import jobs, link  # noqa: E402


class Thread:
    """Records workers instead of running them."""
    started = []

    def __init__(self, target, args, daemon):
        self.target = target

    def start(self):
        self.started.append(self.target.__name__)


class Resume(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        bpy = types.SimpleNamespace(app=types.SimpleNamespace(online_access=True),
                                    data=types.SimpleNamespace(filepath=""))
        for p in (mock.patch.dict(os.environ, {"IAB_STATE_DIR": tmp.name}), mock.patch.object(jobs, "bpy", bpy),
                  mock.patch.object(jobs.threading, "Thread", Thread), mock.patch.object(Thread, "started", []),
                  mock.patch.dict(link.state, {"status": "connected"}), mock.patch.dict(jobs.jobs, clear=True)):
            p.start()
            self.addCleanup(p.stop)

    def start(self):
        return jobs.start("ia.image", "a chair")

    def test_job_still_uploading_is_not_failed(self):
        jid = self.start()
        self.assertEqual(jobs.resume(), [])
        self.assertEqual(jobs.jobs[jid]["status"], "queued")

    def test_submitted_job_gets_no_second_worker(self):
        jid = self.start()
        jobs.jobs[jid]["sub"] = {"provider": "imagineart", "ids": ["a"]}
        self.assertEqual(jobs.resume(jid), [])
        self.assertEqual(Thread.started, ["_ia_worker"])

    def test_external_job_is_not_failed(self):
        jid = jobs.start_external("Video")
        jobs.resume()
        self.assertEqual(jobs.jobs[jid]["status"], "generating")

    def test_job_from_a_closed_blender_is_still_resumed(self):
        jid = self.start()
        jobs.jobs[jid]["sub"] = {"provider": "imagineart", "ids": ["a"]}
        jobs._save_history()
        jobs.jobs.clear()
        jobs.load_history()
        self.assertEqual(jobs.resume(), [jid])
        self.assertEqual(Thread.started, ["_ia_worker", "_ia_resume_worker"])


if __name__ == "__main__":
    unittest.main()
