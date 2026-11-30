"""--help/--version write results to stdout and share the stdout failure contract."""
import os
from pathlib import Path
import subprocess
import unittest

BINARIES = ("psiosctl", "psiosd")
FLAGS = ("--help", "--version")


class HelpOutput(unittest.TestCase):
    def test_help_and_version_report_an_unwritable_stdout(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        for binary in BINARIES:
            for flag in FLAGS:
                command = [binaries / binary, flag]
                with self.subTest(binary=binary, flag=flag, sink="/dev/full"):
                    with open("/dev/full", "wb") as sink:
                        result = subprocess.run(
                            command, stdout=sink, stderr=subprocess.PIPE, timeout=2)
                    self.assert_stdout_failure_contract(result)
                with self.subTest(binary=binary, flag=flag, sink="closed pipe"):
                    read, write = os.pipe()
                    os.close(read)
                    try:
                        result = subprocess.run(
                            command, stdout=write, stderr=subprocess.PIPE, timeout=2)
                    finally:
                        os.close(write)
                    self.assert_stdout_failure_contract(result)

    def test_help_and_version_still_print_when_stdout_is_writable(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        for binary in BINARIES:
            for flag in FLAGS:
                with self.subTest(binary=binary, flag=flag):
                    result = subprocess.run(
                        [binaries / binary, flag], capture_output=True, timeout=2)
                    self.assertEqual(result.returncode, 0, result)
                    self.assertTrue(result.stdout, result)
                    self.assertEqual(result.stderr, b"")

    def assert_stdout_failure_contract(self, result):
        self.assertEqual(result.returncode, 1, result)
        self.assertIn(b"cannot write result to stdout", result.stderr)
        self.assertEqual(len(result.stderr.splitlines()), 1, result)
        for leak in (b"panicked", b"rustc", b"RUST_BACKTRACE"):
            self.assertNotIn(leak, result.stderr)


if __name__ == "__main__":
    unittest.main()
