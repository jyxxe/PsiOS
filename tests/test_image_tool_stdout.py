"""Image entry points keep the stdout failure contract shared with psiosctl."""
import os
from pathlib import Path
import subprocess
import sys
import unittest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = (
    REPO / "images" / "qemu" / "create.py",
    REPO / "images" / "qemu" / "run.py",
    REPO / "images" / "native" / "activate_update.py",
    REPO / "images" / "native" / "backup.py",
    REPO / "images" / "native" / "create.py",
    REPO / "images" / "native" / "inspect_gpt.py",
    REPO / "images" / "native" / "install.py",
    REPO / "images" / "native" / "repair_gpt.py",
    REPO / "images" / "native" / "select_update.py",
    REPO / "images" / "native" / "stage_update.py",
)


class ImageToolStdoutTest(unittest.TestCase):
    def assert_failure_contract(self, result):
        self.assertEqual(result.returncode, 1, result)
        self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
        self.assertTrue(result.stderr.startswith(b"cannot write result to stdout: "),
                        result.stderr)
        for leak in (b"Exception ignored", b"Traceback", b"panicked"):
            self.assertNotIn(leak, result.stderr)

    def test_help_still_succeeds_on_a_writable_stream(self):
        for script in SCRIPTS:
            with self.subTest(script=script.name):
                result = subprocess.run([sys.executable, str(script), "--help"],
                                        capture_output=True, timeout=10)
                self.assertEqual(result.returncode, 0, result)
                self.assertEqual(result.stderr, b"", result)
                self.assertIn(b"usage:", result.stdout)

    def test_help_reports_a_full_stdout_on_one_line(self):
        for script in SCRIPTS:
            with self.subTest(script=script.name):
                with open("/dev/full", "wb") as sink:
                    result = subprocess.run([sys.executable, str(script), "--help"],
                                            stdout=sink, stderr=subprocess.PIPE, timeout=10)
                self.assert_failure_contract(result)

    def test_help_reports_a_closed_pipe_on_one_line(self):
        for script in SCRIPTS:
            with self.subTest(script=script.name):
                read, write = os.pipe()
                os.close(read)
                try:
                    result = subprocess.run([sys.executable, str(script), "--help"],
                                            stdout=write, stderr=subprocess.PIPE, timeout=10)
                finally:
                    os.close(write)
                self.assert_failure_contract(result)


if __name__ == "__main__":
    unittest.main()