"""Name the caller's output path when a native disk tool refuses to overwrite it."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
NATIVE = REPO / "images" / "native"
DIGEST = "a" * 64
ENVIRONMENT = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")


class NativeOutputRefusalTest(unittest.TestCase):
    def refuse(self, script, *arguments):
        result = subprocess.run([sys.executable, str(NATIVE / script), *map(str, arguments)],
                                capture_output=True, text=True, timeout=60, env=ENVIRONMENT)
        self.assertEqual(result.returncode, 1, result)
        self.assertEqual(result.stdout, "", result)
        self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertNotIn("/proc/", result.stderr)
        return result.stderr

    def test_capture_names_an_existing_output(self):
        with tempfile.TemporaryDirectory(prefix="psios-native-") as directory:
            target = Path(directory) / "backup"
            target.touch()
            message = self.refuse("backup.py", "capture", Path(directory) / "missing.raw", target,
                                  "--receipt", Path(directory) / "receipt",
                                  "--receipt-sha256", DIGEST)
            self.assertIn(f"backup output already exists: {target}", message)

    def test_restore_copy_names_an_existing_output(self):
        with tempfile.TemporaryDirectory(prefix="psios-native-") as directory:
            target = Path(directory) / "restored.raw"
            target.touch()
            message = self.refuse("backup.py", "restore-copy", Path(directory) / "missing-backup",
                                  target, "--backup-sha256", DIGEST)
            self.assertIn(f"restore output already exists: {target}", message)

    def test_stage_names_an_existing_output(self):
        with tempfile.TemporaryDirectory(prefix="psios-native-") as directory:
            target = Path(directory) / "candidate"
            target.touch()
            source = Path(directory) / "input"
            message = self.refuse("stage_update.py", target,
                                  "--upgrade-from", source, "--previous-receipt", source,
                                  "--kernel-iso", source, "--core-archive", source,
                                  "--ovmf-code", source, "--ovmf-vars", source,
                                  "--previous-receipt-sha256", DIGEST, "--core-sha256", DIGEST,
                                  "--ovmf-code-sha256", DIGEST, "--ovmf-vars-sha256", DIGEST)
            self.assertIn(f"update output already exists: {target}", message)

    def test_create_names_an_existing_output(self):
        with tempfile.TemporaryDirectory(prefix="psios-native-") as directory:
            target = Path(directory) / "disk.raw"
            target.touch()
            source = Path(directory) / "input"
            message = self.refuse("create.py", target,
                                  "--kernel-iso", source, "--core-archive", source,
                                  "--core-sha256", DIGEST, "--console-hash", source)
            self.assertIn(f"output already exists: {target}", message)

    def test_gpt_repair_names_an_existing_output(self):
        sys.path.insert(0, str(NATIVE))
        try:
            import repair_gpt
        finally:
            sys.path.remove(str(NATIVE))
        with tempfile.TemporaryDirectory(prefix="psios-native-") as directory:
            target = Path(directory) / "repaired.raw"
            target.touch()
            args = SimpleNamespace(receipt=Path(directory) / "receipt", receipt_sha256=DIGEST,
                                   image=Path(directory) / "input", output=target)
            # The output check runs before any image work once the receipt is pinned.
            with mock.patch.object(repair_gpt, "pinned_gpt_receipt",
                                   lambda *_arguments: ({"boot_gpt": None}, None)):
                with self.assertRaises(ValueError) as caught:
                    repair_gpt.repair(args)
            self.assertIn(f"GPT repair output already exists: {target}", str(caught.exception))


if __name__ == "__main__":
    unittest.main()