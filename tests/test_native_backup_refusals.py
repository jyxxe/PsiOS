"""Refuse unreadable native backups by the caller's path, never a process fd."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[1]
BACKUP = REPO / "images" / "native" / "backup.py"
ENVIRONMENT = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")


class NativeBackupRefusalTest(unittest.TestCase):
    def refuse(self, command, *arguments):
        result = subprocess.run([sys.executable, str(BACKUP), command, *map(str, arguments)],
                                capture_output=True, text=True, timeout=60, env=ENVIRONMENT)
        self.assertEqual(result.returncode, 1, result)
        self.assertEqual(result.stdout, "", result)
        self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
        self.assertIn("native backup refused:", result.stderr)
        self.assertNotIn("/proc/", result.stderr)
        return result.stderr

    def test_verify_names_a_missing_manifest(self):
        with tempfile.TemporaryDirectory(prefix="psios-backup-") as directory:
            bundle = Path(directory) / "bundle"
            bundle.mkdir(mode=0o700)
            message = self.refuse("verify", bundle, "--backup-sha256", "a" * 64)
            self.assertIn(str(bundle / "backup.json"), message)
            self.assertIn("No such file or directory", message)

    def test_verify_names_a_missing_build_receipt(self):
        with tempfile.TemporaryDirectory(prefix="psios-backup-") as directory:
            bundle = Path(directory) / "bundle"
            bundle.mkdir(mode=0o700)
            manifest = {
                "format": 1, "kind": "NativeColdDisk", "image_bytes": 1024,
                "image_sha256": "a" * 64, "build_receipt_sha256": "b" * 64,
                "boot_gpt": "c" * 64,
            }
            raw = json.dumps(manifest).encode()
            (bundle / "backup.json").write_bytes(raw)
            message = self.refuse("verify", bundle,
                                  "--backup-sha256", hashlib.sha256(raw).hexdigest())
            self.assertIn(str(bundle / "build-receipt.json"), message)
            self.assertIn("No such file or directory", message)

    def test_restore_copy_names_a_missing_manifest(self):
        with tempfile.TemporaryDirectory(prefix="psios-backup-") as directory:
            base = Path(directory)
            bundle = base / "bundle"
            bundle.mkdir(mode=0o700)
            message = self.refuse("restore-copy", bundle, "--backup-sha256", "a" * 64,
                                  base / "restored.raw")
            self.assertIn(str(bundle / "backup.json"), message)
            self.assertFalse((base / "restored.raw").exists())


if __name__ == "__main__":
    unittest.main()