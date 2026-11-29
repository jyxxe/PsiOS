"""Check that --preview-layout reports the shared new-disk geometry without building."""
from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

INSTALLER = Path(__file__).resolve().parents[1] / "images" / "native" / "create.py"
MIB = 1024 * 1024


def load_installer():
    spec = spec_from_file_location("native_create_preview", INSTALLER)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class LayoutPreviewTest(unittest.TestCase):
    def preview(self, *options):
        with tempfile.TemporaryDirectory(prefix="psios-layout-preview-") as directory:
            work = Path(directory)
            result = subprocess.run([sys.executable, str(INSTALLER), "--preview-layout", *options],
                                    cwd=work, capture_output=True, text=True, timeout=60)
            return result, sorted(path.name for path in work.iterdir())

    def test_default_layout_matches_the_shared_calculation(self):
        installer = load_installer()
        expected = installer.layout_preview()
        result, leftovers = self.preview()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), expected)
        self.assertEqual(expected["total_mib"], installer.Layout().image_mib)
        self.assertEqual(expected["total_mib"], 323)
        self.assertEqual(expected["total_bytes"], 323 * MIB)
        self.assertEqual(leftovers, [], "previewing must not create files")

    def test_custom_layout_uses_the_build_geometry(self):
        installer = load_installer()
        expected = installer.layout_preview(256, 96)
        result, leftovers = self.preview("--state-mib", "256", "--home-mib", "96")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), expected)
        self.assertEqual(expected["total_mib"], installer.Layout(256, 96).receipt()["image_mib"])
        self.assertEqual(expected["total_mib"], 419)
        self.assertEqual([(item["start_mib"], item["size_mib"]) for item in expected["partitions"].values()],
                         [(1, 64), (65, 256), (321, 96)])
        self.assertEqual(expected["partitions"]["efi"]["start_bytes"], MIB)
        self.assertEqual(leftovers, [])

    def test_out_of_range_capacity_fails_with_the_build_message(self):
        for options in (("--state-mib", "191"), ("--home-mib", "63")):
            result, leftovers = self.preview(*options)
            self.assertNotEqual(result.returncode, 0, options)
            self.assertIn("raw image", result.stderr)
            self.assertEqual(result.stdout, "")
            self.assertEqual(leftovers, [], "a rejected preview must not create files")

    def test_preview_rejects_upgrade_only_options(self):
        result, leftovers = self.preview("--upgrade-from", "previous.raw")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("--preview-layout", result.stderr)
        self.assertEqual(leftovers, [])


if __name__ == "__main__":
    unittest.main()
