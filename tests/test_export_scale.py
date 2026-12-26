import importlib.util
import os
import sys
import tempfile
import unittest
from unittest import mock

PATH = os.path.join(os.path.dirname(__file__), "..", "imagineart_blender_bridge", "export.py")


class Matrix:
    """Only the uniform scale factor of a transform."""

    def __init__(self, s=1.0):
        self.s = s

    def __matmul__(self, other):
        return Matrix(self.s * other.s)

    @classmethod
    def Scale(cls, s, size):
        return cls(s)


class Objects(dict):
    def new(self, name, mesh):
        o = self[name] = mock.MagicMock()
        o.data = mesh
        return o

    def remove(self, o, do_unlink=False):
        pass


def load():
    bpy = mock.MagicMock()
    bpy.data.objects = Objects()
    with mock.patch.dict(sys.modules, {"bpy": bpy, "mathutils": mock.MagicMock(Matrix=Matrix)}):
        spec = importlib.util.spec_from_file_location("export_under_test", PATH)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
    return m


class ExportScale(unittest.TestCase):
    def export(self, preset, ext, **args):
        m, seen = load(), {}
        mesh = mock.MagicMock(materials=[])

        def run(p, fmt, path, tmp, objs, compression):
            seen["object_scale"] = [o.matrix_world.s for o in objs]
            seen["global_scale"] = p.get("fbx", {}).get("global_scale")
            open(path, "w").close()
            return []

        with tempfile.TemporaryDirectory() as d, mock.patch.multiple(
                m, _pick=lambda a: (["P"], "named"), _copy_geometry=lambda *a: [("P", mesh, Matrix(), [])],
                _Holds=mock.MagicMock(), _tris=lambda me: 12, _bbox=lambda objs: [2.0, 2.0, 2.0],
                _run_exporter=run, _non_manifold=lambda me: 0):
            m.export_scene(dict(file=os.path.join(d, "a" + ext), preset=preset, verify=False, **args))
        return seen

    def test_gltf_family_and_usd_are_scaled(self):
        for preset, ext in (("gltf", ".glb"), ("godot", ".glb"), ("web", ".glb"), ("usd", ".usdc")):
            with self.subTest(preset):
                self.assertEqual(self.export(preset, ext, scale=3)["object_scale"], [3.0])

    def test_no_scale_leaves_objects_alone(self):
        self.assertEqual(self.export("gltf", ".glb")["object_scale"], [1.0])

    def test_fbx_is_scaled_once_by_the_exporter(self):
        seen = self.export("unity", ".fbx", scale=3)
        self.assertEqual(seen["object_scale"], [1.0])
        self.assertEqual(seen["global_scale"], 3.0)


if __name__ == "__main__":
    unittest.main()
