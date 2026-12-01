"""Exercise the GPT inspector CLI output without opening a disk."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


IMAGES = Path(__file__).resolve().parents[1] / "images"


class NativeGptOutputTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for name in ("inspect_gpt.py", "create.py", "install_source.py", "install_target.py"):
            shutil.copyfile(IMAGES / "native" / name, self.root / name)
        shutil.copyfile(IMAGES / "rescue/boot_media.py", self.root / "boot_media.py")
        shim = self.root / "report.py"
        shim.write_text(
            "import inspect_gpt\n"
            "import sys\n"
            "status = sys.argv.pop(1)\n"
            "inspect_gpt.inspect = lambda *args, **kwargs: {'status': status}\n"
            "raise SystemExit(getattr(inspect_gpt, 'cli', inspect_gpt.main)())\n",
            encoding="utf-8",
        )
        self.help = [sys.executable, "-B", str(self.root / "inspect_gpt.py"), "--help"]
        self.report = [sys.executable, "-B", str(shim)]

    def report_command(self, status):
        return self.report + [status, "unused.raw", "--receipt", "unused.json", "--receipt-sha256", "0" * 64]

    def test_help_and_report_reject_unwritable_stdout(self):
        for command in (self.help, self.report_command("Matched")):
            with self.subTest(command=command[2]):
                read_fd, write_fd = os.pipe()
                os.close(read_fd)
                with os.fdopen(write_fd, "wb") as pipe, open("/dev/full", "wb") as full:
                    for sink in (pipe, full):
                        result = subprocess.run(command, stdout=sink, stderr=subprocess.PIPE, timeout=5)
                        self.assertEqual(result.returncode, 1, result.stderr)
                        self.assertIn(b"cannot write result to stdout:", result.stderr)
                        self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)

    def test_help_and_report_preserve_successful_output_and_status(self):
        help_result = subprocess.run(self.help, capture_output=True, timeout=5)
        self.assertEqual(help_result.returncode, 0, help_result.stderr)
        self.assertIn(b"--receipt-sha256", help_result.stdout)
        for status, code in (("Matched", 0), ("RecoveryRequired", 1)):
            with self.subTest(status=status):
                result = subprocess.run(self.report_command(status), capture_output=True, timeout=5)
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertEqual(json.loads(result.stdout), {"status": status})
                self.assertEqual(result.stderr, b"")
