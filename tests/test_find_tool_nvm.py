"""find_tool picks the newest Node that nvm installed, not the one that sorts last as text.

Run: python3 -m unittest discover tests
"""
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

PKG = "imagineart_blender_bridge"
if PKG not in sys.modules:  # load the submodules without running the add-on's __init__
    pkg = types.ModuleType(PKG)
    pkg.__path__ = [os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), PKG)]
    sys.modules[PKG] = pkg

from imagineart_blender_bridge import platform_util  # noqa: E402


@unittest.skipIf(os.name == "nt", "nvm's folder layout is macOS and Linux")
class Nvm(unittest.TestCase):
    def found(self, *versions):
        with tempfile.TemporaryDirectory() as home:
            root = os.path.join(home, ".nvm", "versions", "node")
            for v in versions:
                os.makedirs(os.path.join(root, v, "bin"))
                open(os.path.join(root, v, "bin", "npx"), "w").close()
            real = os.path.isfile
            # nothing on PATH and nothing in the system folders: only this home's nvm
            with mock.patch("shutil.which", lambda exe: None), mock.patch.dict(os.environ, {"HOME": home}), \
                    mock.patch("os.path.isfile", lambda f: f.startswith(home) and real(f)):
                got = platform_util.find_tool("npx")
            return got and os.path.relpath(got, root).split(os.sep)[0]

    def test_newest_version_wins(self):
        self.assertEqual(self.found("v8.17.0", "v22.3.0", "v18.20.4"), "v22.3.0")
        self.assertEqual(self.found("v20.9.0", "v20.11.1"), "v20.11.1")

    def test_stray_folder_is_not_preferred(self):
        self.assertEqual(self.found("system", "v18.20.4"), "v18.20.4")


if __name__ == "__main__":
    unittest.main()
