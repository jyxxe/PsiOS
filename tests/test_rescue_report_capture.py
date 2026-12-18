"""Exercise rescue UART limits and errors with real child processes."""
from functools import partial
import importlib.util
import os
from pathlib import Path
import resource
import signal
import subprocess
import sys
import tempfile
import unittest
import uuid
from types import SimpleNamespace


RESCUE = Path(__file__).resolve().parents[1] / "images" / "rescue"
spec = importlib.util.spec_from_file_location("psios_rescue_inspect", RESCUE / "inspect.py")
rescue = importlib.util.module_from_spec(spec)
sys.path.insert(0, str(RESCUE))
try:
    spec.loader.exec_module(rescue)
finally:
    sys.path.remove(str(RESCUE))


class RescueReportCaptureTests(unittest.TestCase):
    def test_direct_command_can_display_help(self):
        result = subprocess.run([sys.executable, RESCUE / "inspect.py", "--help"],
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("usage: inspect.py", result.stdout)

    def test_help_names_transport_prerequisites(self):
        result = subprocess.run([sys.executable, RESCUE / "inspect.py", "--help"],
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        help_text = " ".join(result.stdout.split())
        self.assertIn(
            "--filesystem-uuid UUID require a unique ext4 UUID at the given partition number; "
            "required for nvme and ahci", help_text)
        self.assertIn(
            "--disk-transport {virtio,nvme,ahci} QEMU attachment for the image (default virtio); "
            "nvme/ahci require direct boot and --filesystem-uuid; ahci requires qemu-img, "
            "while clean virtio/nvme do not", help_text)
        self.assertIn(
            "--journal-overlay-mib MIB allow ext4 journal replay on a disposable bounded overlay "
            "(16–512 MiB); requires qemu-img", help_text)

    def test_qemu_img_requirement_by_mode(self):
        cases = [
            ("virtio", None, None),
            ("nvme", None, None),
            ("ahci", None, "AHCI inspection"),
            ("virtio", 128, "explicit ext4 journal replay"),
            ("ahci", 128, "AHCI inspection"),
        ]
        for transport, overlay, expected in cases:
            with self.subTest(transport=transport, overlay=overlay):
                args = SimpleNamespace(disk_transport=transport, journal_overlay_mib=overlay)
                self.assertEqual(rescue.qemu_img_requirement(args), expected)

    def test_missing_qemu_img_names_the_requiring_mode(self):
        missing = self.work / "missing"
        empty_bin = self.work / "empty-bin"
        empty_bin.mkdir()
        env = {**os.environ, "PATH": str(empty_bin)}
        identity = str(uuid.uuid4())
        commands = [
            ("AHCI inspection requires qemu-img on the host PATH", [
                sys.executable, RESCUE / "inspect.py", "--iso", str(missing / "rescue.iso"),
                "--boot-failure-only", "--partition", "2", "--filesystem-uuid", identity,
                "--disk-transport", "ahci", str(missing / "node.raw")]),
            ("explicit ext4 journal replay requires qemu-img on the host PATH", [
                sys.executable, RESCUE / "inspect.py", "--iso", str(missing / "rescue.iso"),
                "--core", str(missing / "psiosd"), "--core-sha256", "a" * 64, "--uid", "1000",
                "--journal-overlay-mib", "128", str(missing / "node.raw")]),
        ]
        for expected, command in commands:
            with self.subTest(expected=expected):
                result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn(expected, result.stderr)
                self.assertNotIn("qemu-img create", result.stderr)

    def test_ahci_without_uuid_keeps_the_existing_error(self):
        missing = self.work / "missing"
        empty_bin = self.work / "empty-bin"
        empty_bin.mkdir(exist_ok=True)
        result = subprocess.run(
            [sys.executable, RESCUE / "inspect.py", "--iso", str(missing / "rescue.iso"),
             "--core", str(missing / "psiosd"), "--core-sha256", "a" * 64, "--uid", "1000",
             "--disk-transport", "ahci", str(missing / "node.raw")],
            env={**os.environ, "PATH": str(empty_bin)}, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("NVMe and AHCI require direct read-only inspection and --filesystem-uuid",
                      result.stderr)
        self.assertNotIn("qemu-img", result.stderr)

    def assert_stdout_failure_contract(self, result):
        self.assertEqual(result.returncode, 1, result.stderr)
        stderr = result.stderr.decode("utf-8", "replace")
        self.assertEqual(len(stderr.splitlines()), 1, stderr)
        self.assertIn("cannot write result to stdout", stderr)
        for leak in ("Exception ignored", "BrokenPipeError", "OSError: [Errno"):
            self.assertNotIn(leak, stderr)

    def test_help_with_unwritable_stdout_reports_one_line(self):
        command = [sys.executable, RESCUE / "inspect.py", "--help"]
        with self.subTest(sink="/dev/full"):
            with open("/dev/full", "wb") as sink:
                result = subprocess.run(command, stdout=sink, stderr=subprocess.PIPE, timeout=10)
            self.assert_stdout_failure_contract(result)
        with self.subTest(sink="closed pipe"):
            read, write = os.pipe()
            os.close(read)
            try:
                result = subprocess.run(command, stdout=write, stderr=subprocess.PIPE, timeout=10)
            finally:
                os.close(write)
            self.assert_stdout_failure_contract(result)

    def setUp(self):
        work = tempfile.TemporaryDirectory(prefix="psios-test-rescue-report-")
        self.addCleanup(work.cleanup)
        self.work = Path(work.name)

    def capture(self, script, *args, **options):
        return rescue.capture_report([sys.executable, "-I", "-c", script, *args], cwd=self.work, **options)

    def assert_child_reaped(self):
        pid = int((self.work / "pid").read_text())
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_exact_byte_limit_waits_for_clean_eof_without_truncating(self):
        result = self.capture("import os; os.write(1, b'x' * 4096)", limit=4096, timeout=5)
        self.assertEqual((result.returncode, result.stdout), (0, b"x" * 4096))

    def test_oversized_live_child_is_reaped_without_echoing_report(self):
        script = """
import os
from pathlib import Path
import time
Path("pid").write_text(str(os.getpid()))
os.write(1, b"private-guest-report" * 300)
time.sleep(30)
"""
        with self.assertRaisesRegex(ValueError, r"^rescue QEMU report exceeded 4096 bytes$"):
            self.capture(script, limit=4096, timeout=5)
        self.assert_child_reaped()

    def test_deadline_still_applies_after_stdout_closes(self):
        script = """
import os
from pathlib import Path
import time
Path("pid").write_text(str(os.getpid()))
os.close(1)
time.sleep(30)
"""
        with self.assertRaises(subprocess.TimeoutExpired) as failure:
            self.capture(script, timeout=2)
        self.assertEqual(failure.exception.timeout, 2)
        self.assertIsNone(failure.exception.output)
        self.assert_child_reaped()

    def test_file_size_limit_signal_and_inherited_descriptor_are_preserved(self):
        script = """
import os
import resource
import signal
import sys
resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
signal.signal(signal.SIGXFSZ, signal.SIG_DFL)
os.write(int(sys.argv[1]), b"x")
os.write(int(sys.argv[1]), b"x")
"""
        private = self.work / "limited"
        with private.open("xb") as output:
            fd = output.fileno()
            limit_file = partial(resource.setrlimit, resource.RLIMIT_FSIZE, (1, 1))
            result = self.capture(script, str(fd), pass_fds=(fd,), preexec_fn=limit_file, timeout=5)
        self.assertEqual(result.returncode, -signal.SIGXFSZ)
        self.assertEqual((result.stdout, private.read_bytes()), (b"", b"x"))

    def test_only_marker_counts_and_boot_modes_are_reported_on_failure(self):
        secret = "private-guest-report"
        marker = "\r\nPSIOS-RESCUE/1\r\n"
        for count in (0, 1, 2):
            serial = secret + (marker + secret) * count
            result = self.capture("import sys; sys.stdout.write(sys.argv[1])", serial, timeout=5)
            self.assertEqual(result.returncode, 0)
            if count == 1:
                self.assertEqual(rescue.unique_report(result.stdout, "uefi", "tcg"),
                                 serial.replace("\r\n", "\n").encode())
                continue
            with self.assertRaises(ValueError) as failure:
                rescue.unique_report(result.stdout, "uefi", "tcg")
            self.assertEqual(str(failure.exception), "rescue inspection failed: no unique guest report "
                             f"(firmware=uefi, accelerator=tcg, markers={count}, stdout_bytes={len(serial)})")


if __name__ == "__main__":
    unittest.main()
