"""Events that wait for the link all survive when it breaks again while they are sent.

Run: python3 -m unittest discover tests
"""
import json
import os
import socket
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

from imagineart_blender_bridge import link  # noqa: E402


class EventsSurviveABrokenLink(unittest.TestCase):
    def resend(self, works):
        """Five events wait, the bridge answers, and the link breaks after `works` of them: what still waits, in order."""
        ours, bridge = socket.socketpair()
        self.addCleanup(bridge.close)
        waiting = [{"n": n} for n in range(5)]
        sent = []

        def send(message):
            if "n" not in message:
                return True
            if len(sent) == works:
                return False
            sent.append(message["n"])
            return True
        bridge.sendall(json.dumps({"type": "welcome"}).encode() + b"\n")
        bridge.shutdown(socket.SHUT_WR)
        with mock.patch.multiple(link, send=send, _outbox=waiting), \
                mock.patch.object(link.socket, "create_connection", return_value=ours), \
                mock.patch.dict(sys.modules, {PKG + ".account": mock.MagicMock()}), \
                mock.patch.object(sys.modules[PKG], "account", mock.MagicMock(), create=True):
            link._reader(1, "token", {})
        return sent, [message["n"] for message in waiting]

    def test_none_is_lost(self):
        for works in range(6):
            with self.subTest(works=works):
                self.assertEqual(self.resend(works), (list(range(works)), list(range(works, 5))))


if __name__ == "__main__":
    unittest.main()
