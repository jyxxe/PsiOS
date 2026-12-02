"""Check that --preview-layout reports the shared new-disk geometry without building."""
from importlib.util import module_from_spec, spec_from_file_location
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[1]
INSTALLER = REPO / "images" / "native" / "create.py"
MIB = 1024 * 1024
# The module under test imports images/rescue/boot_media.py, so keep both this
# process and the child from writing bytecode into the checkout.
sys.dont_write_bytecode = True
ENVIRONMENT = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")


def load_installer():
    spec = spec_from_file_location("native_create_preview", INSTALLER)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def image_tree():
    return {path.relative_to(REPO) for path in (REPO / "images").rglob("*") if path.is_file()}


class LayoutPreviewTest(unittest.TestCase):
    def preview(self, *options):
        with tempfile.TemporaryDirectory(prefix="psios-layout-preview-") as directory:
            work = Path(directory)
            before = image_tree()
            result = subprocess.run([sys.executable, str(INSTALLER), "--preview-layout", *options],
                                    cwd=work, capture_output=True, text=True, timeout=60, env=ENVIRONMENT)
            created = sorted(path.name for path in work.iterdir())
            return result, created, image_tree() - before

    def build(self, *options):
        with tempfile.TemporaryDirectory(prefix="psios-layout-build-") as directory:
            work = Path(directory)
            result = subprocess.run([sys.executable, str(INSTALLER), *options],
                                    cwd=work, capture_output=True, text=True, timeout=60, env=ENVIRONMENT)
            return result, sorted(path.name for path in work.iterdir())

    def test_default_layout_matches_the_shared_calculation(self):
        installer = load_installer()
        expected = installer.layout_preview()
        result, created, touched = self.preview()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), expected)
        self.assertEqual(expected["total_mib"], installer.Layout().image_mib)
        self.assertEqual(expected["total_mib"], 323)
        self.assertEqual(expected["total_bytes"], 323 * MIB)
        self.assertEqual(created, [], "previewing must not write to the working directory")
        self.assertEqual(touched, set(), "previewing must not write into the checkout")

    def test_custom_layout_uses_the_build_geometry(self):
        installer = load_installer()
        expected = installer.layout_preview(256, 96)
        result, created, touched = self.preview("--state-mib", "256", "--home-mib", "96")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), expected)
        self.assertEqual(expected["total_mib"], installer.Layout(256, 96).receipt()["image_mib"])
        self.assertEqual(expected["total_mib"], 419)
        self.assertEqual([(item["start_mib"], item["size_mib"]) for item in expected["partitions"].values()],
                         [(1, 64), (65, 256), (321, 96)])
        self.assertEqual(expected["partitions"]["efi"]["start_bytes"], MIB)
        self.assertEqual(created, [])
        self.assertEqual(touched, set())

    def test_out_of_range_capacity_fails_with_the_build_message(self):
        for options in (("--state-mib", "191"), ("--home-mib", "63"), ("--state-mib", "9000")):
            result, created, touched = self.preview(*options)
            self.assertNotEqual(result.returncode, 0, options)
            self.assertIn("raw image", result.stderr, options)
            self.assertEqual(result.stdout, "")
            self.assertEqual(created, [], "a rejected preview must not create files")
            self.assertEqual(touched, set())

    def test_preview_rejects_upgrade_only_options(self):
        for options in (("--upgrade-from", "previous.raw"),
                        ("--previous-receipt", "previous.json"),
                        ("--source-size-bytes", "0"), ("--source-size-bytes", "1048576"),
                        ("--expand-home-mib", "256"), ("--trial-boot",), ("--max-copy-mib", "8")):
            with self.subTest(options=options):
                result, created, touched = self.preview(*options)
                self.assertEqual(result.returncode, 2, (options, result.stderr))
                self.assertEqual(result.stdout, "", options)
                self.assertIn("--preview-layout", result.stderr, options)
                self.assertIn("upgrade", result.stderr, options)
                self.assertEqual(created, [])
                self.assertEqual(touched, set())

    def test_build_invocations_still_report_each_missing_argument(self):
        digest = "a" * 64
        base = ["out.raw"]
        cases = (
            ([], "output is required unless --preview-layout is given"),
            (base, "--kernel-iso is required unless --preview-layout is given"),
            (base + ["--kernel-iso", "kernel.iso"],
             "--core-archive is required unless --preview-layout is given"),
            (base + ["--kernel-iso", "kernel.iso", "--core-archive", "core.tar"],
             "--core-sha256 is required unless --preview-layout is given"),
            (base + ["--kernel-iso", "kernel.iso", "--core-archive", "core.tar", "--core-sha256", digest],
             "one of --console-hash or --upgrade-from is required unless --preview-layout is given"),
        )
        for options, expected in cases:
            result, created = self.build(*options)
            self.assertEqual(result.returncode, 2, (options, result.stderr))
            self.assertIn(expected, result.stderr, options)
            self.assertEqual(created, [], "a refused build must not create its output")


if __name__ == "__main__":
    unittest.main()
