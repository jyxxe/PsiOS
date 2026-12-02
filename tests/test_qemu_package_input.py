"""Check QEMU package preflight without external tools or a real disk."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

QEMU = Path(__file__).resolve().parents[1] / "images/qemu"


class QemuPackageInputTests(unittest.TestCase):
    def test_invalid_package_is_diagnosed_before_preparation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = root / "fixture.qcow2"
            with base.open("wb") as disk:
                disk.truncate(json.loads((QEMU / "base.json").read_text())["size_bytes"])
            (root / "directory.deb").mkdir()
            (root / "empty.deb").touch()
            with (root / "large.deb").open("wb") as package:
                package.truncate(128 * 1024 * 1024 + 1)
            output = root / "node"
            for name, reason in (
                ("missing.deb", "does not exist"),
                ("directory.deb", "not a regular file"),
                ("empty.deb", "0 bytes; expected 1..134217728 bytes"),
                ("large.deb", "134217729 bytes; expected 1..134217728 bytes"),
            ):
                with self.subTest(name=name):
                    path = root / name
                    result = subprocess.run(
                        [sys.executable, "-I", "-B", str(QEMU / "create.py"), "--base", str(base),
                         "--package", str(path), "--authorized-key", str(root / "unused.pub"),
                         "--output", str(output)],
                        capture_output=True, text=True, timeout=5,
                    )
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn(str(path), result.stderr)
                    self.assertIn(reason, result.stderr)
                    self.assertNotIn("Traceback", result.stderr)
                    self.assertFalse(output.exists())
