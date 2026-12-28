import importlib.util
import math
import os
import sys
import unittest
from unittest import mock

PATH = os.path.join(os.path.dirname(__file__), "..", "imagineart_blender_bridge", "motion.py")
RECT = [(0, 0, 0), (20, 0, 0), (20, 10, 0), (0, 10, 0)]


class Vec:
    """Behaves like a mathutils.Vector for the calls drive and Path make."""

    def __init__(self, c):
        self.x, self.y, self.z = (float(v) for v in c)

    def __sub__(self, o):
        return Vec((self.x - o.x, self.y - o.y, self.z - o.z))

    @property
    def length(self):
        return math.sqrt(self.x ** 2 + self.y ** 2 + self.z ** 2)

    def normalized(self):
        n = self.length
        return Vec((self.x / n, self.y / n, self.z / n))

    def lerp(self, o, u):
        return Vec((self.x + (o.x - self.x) * u, self.y + (o.y - self.y) * u, self.z + (o.z - self.z) * u))

    def copy(self):
        return Vec((self.x, self.y, self.z))


def load():
    stubs = {n: mock.MagicMock() for n in ("bpy", "bpy_extras", "mathutils")}
    stubs["mathutils"].Vector = Vec
    with mock.patch.dict(sys.modules, stubs):
        spec = importlib.util.spec_from_file_location("motion_under_test", PATH)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
    return m


class DriveClosedCurve(unittest.TestCase):
    def drive(self, points, closed, **args):
        m, keys, car = load(), {}, mock.MagicMock()
        car.name, car.rotation_mode, car.children_recursive = "Car", "XYZ", []
        rot = mock.MagicMock()
        rot.__matmul__.return_value = Vec((0, 1, 0))
        with mock.patch.multiple(
                m, _obj=lambda n: car, _fps=lambda: 24.0, _extend_end=lambda end: False, _clear=mock.MagicMock(),
                _curve_points=lambda n: ([Vec(p) for p in points], closed),
                _rest=lambda o: (None, rot, 0.0), _forward_local=lambda o, axis: (Vec((0, 1, 0)), "Y"),
                _key_vec=lambda o, path, frames, vecs, cycle=False: keys.update({path: vecs})):
            out = m.drive({"object": "Car", "path": "Track", "speed_kmh": 36, "start": 1,
                           "ground": False, "body": False, **args})
        locs = keys["location"]
        return out, locs, max((b - a).length for a, b in zip(locs, locs[1:]))

    def test_closing_side_is_driven(self):
        out, locs, step = self.drive(RECT, True)
        self.assertEqual((out["length_m"], out["frames"], out["loop"]), (60.0, [1, 145], True))
        self.assertLess(step, 0.42)  # 36 km/h at 24 fps is 0.417 m a frame
        self.assertTrue(any(p.x < 1e-6 and 4 < p.y < 6 for p in locs))  # half-way down the closing side

    def test_loop_on_an_open_curve_returns_to_the_start(self):
        out, _, step = self.drive(RECT, False, loop=True)
        self.assertEqual(out["length_m"], 60.0)
        self.assertLess(step, 0.42)

    def test_repeated_first_point_is_not_added_twice(self):
        self.assertEqual(self.drive(RECT + RECT[:1], True)[0]["length_m"], 60.0)

    def test_open_curve_is_unchanged(self):
        out, locs, _ = self.drive(RECT, False)
        self.assertEqual((out["length_m"], out["loop"]), (50.0, False))
        self.assertEqual((locs[-1].x, locs[-1].y), (0.0, 10.0))


if __name__ == "__main__":
    unittest.main()
