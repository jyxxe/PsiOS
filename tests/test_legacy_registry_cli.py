"""Check that requesting CLI help or making a syntax error never rebuilds the registers."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


PACKAGE = Path(__file__).resolve().parents[1] / "docs/v1"
SCRIPT = Path("migration/rebuild_legacy_registry.py")
OUTPUTS = ("registries/legacy-requirements.json", "migration/legacy-requirements.md", "migration/legacy-tests.md")


class LegacyRegistryCliTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.package = Path(temp.name) / "package"
        (self.package / "migration").mkdir(parents=True)
        (self.package / "registries").mkdir()
        shutil.copyfile(PACKAGE / SCRIPT, self.package / SCRIPT)

    def output_state(self):
        return {name: (path.read_bytes(), path.stat().st_mtime_ns)
                for name in OUTPUTS if (path := self.package / name).exists()}

    def check_arguments(self):
        before = self.output_state()
        for argument in ("-h", "--help", "--dry-run", "extra"):
            with self.subTest(argument=argument, outputs=tuple(before)):
                result = subprocess.run([sys.executable, "-B", self.package / SCRIPT, argument],
                                        cwd=self.package.parent, capture_output=True, text=True, timeout=15)
                if argument in ("-h", "--help"):
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn("usage:", result.stdout.lower())
                    self.assertIn("--help", result.stdout)
                    self.assertEqual(result.stderr, "")
                else:
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertIn("usage:", result.stderr.lower())
                    self.assertIn(argument, result.stderr)
                    self.assertEqual(result.stdout, "")
                self.assertEqual(self.output_state(), before)

    def test_help_and_errors_leave_outputs_untouched(self):
        for directory in ("docs", "sources"):
            shutil.copytree(PACKAGE / directory, self.package / directory)
        for name in OUTPUTS:
            output = self.package / name
            output.write_bytes(("preserve " + name).encode())
            os.utime(output, (1_000_000_000, 1_000_000_000))
        self.check_arguments()
        (self.package / "registries/legacy-requirements.json").unlink()
        self.check_arguments()

    def test_help_and_errors_without_source_inventory(self):
        self.check_arguments()
