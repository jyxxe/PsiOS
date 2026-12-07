"""Check prepared guest launch inputs without booting QEMU or downloading images."""
import errno
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest


RUNNER = Path(__file__).resolve().parents[1] / "images" / "qemu" / "run.py"


class QemuRunTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory(prefix="psios-qemu-run-")
        self.addCleanup(work.cleanup)
        self.work = Path(work.name)
        self.instance = self.work / "instance"
        self.instance.mkdir()
        self.seed = self.instance / "seed.iso"
        self.seed.write_bytes(b"prepared NoCloud seed")
        self.code = self.instance / "uefi-code.fd"
        self.code.write_bytes(b"prepared OVMF code")
        # Mutable guest files deliberately differ from their initial manifest hashes.
        (self.instance / "system.qcow2").write_bytes(b"changed guest disk")
        (self.instance / "uefi-vars.fd").write_bytes(b"changed firmware variables")
        self.manifest = {
            "architecture": "amd64", "firmware": "SeaBIOS",
            "seed_sha256": hashlib.sha256(self.seed.read_bytes()).hexdigest(),
            "disk_sha256": "0" * 64,
            "ovmf": {"code_sha256": hashlib.sha256(self.code.read_bytes()).hexdigest(),
                     "initial_vars_sha256": "0" * 64},
        }
        self.launched = self.instance / "launched.json"
        self.bin = self.work / "bin"
        self.bin.mkdir()
        qemu = self.bin / "qemu-system-x86_64"
        qemu.write_text(f"#!{sys.executable}\nimport json, pathlib, sys\n"
                        "pathlib.Path('launched.json').write_text(json.dumps(sys.argv[1:]))\n"
                        "serial = sys.argv[sys.argv.index('-serial') + 1]\n"
                        "if serial.startswith('file:'):\n"
                        "    pathlib.Path(serial[5:]).write_bytes(b'serial output\\n')\n")
        qemu.chmod(0o755)
        self.environment = {**os.environ, "PATH": str(self.bin) + os.pathsep + os.environ.get("PATH", "")}

    def launch(self, firmware="SeaBIOS", *arguments):
        self.manifest["firmware"] = firmware
        (self.instance / "manifest.json").write_text(json.dumps(self.manifest))
        return self.run_instance(*arguments)

    def run_instance(self, *arguments):
        self.launched.unlink(missing_ok=True)
        return subprocess.run([sys.executable, str(RUNNER), str(self.instance), "--accel", "tcg", *arguments],
                              cwd=self.work, env=self.environment, capture_output=True, text=True, timeout=5)

    def assert_rejected(self, result, message):
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn(message, result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertFalse(self.launched.exists(), "QEMU ran despite invalid prepared input")

    def test_unreadable_or_invalid_manifest_reports_path_before_qemu(self):
        manifest = self.instance / "manifest.json"
        self.assert_rejected(self.run_instance(), f"cannot read instance manifest {manifest}")
        manifest.mkdir()
        self.assert_rejected(self.run_instance(), f"cannot read instance manifest {manifest}")
        manifest.rmdir()

        for content, message in (
            (b'{"architecture":', "invalid JSON"),
            (b"\xff", "invalid UTF-8"),
            (b"[]", "expected a JSON object"),
        ):
            with self.subTest(content=content):
                manifest.write_bytes(content)
                result = self.run_instance()
                self.assert_rejected(result, message)
                self.assertIn(str(manifest), result.stderr)
                if message == "invalid JSON":
                    self.assertIn("line 1 column 17", result.stderr)

    def test_invalid_manifest_fields_report_path_before_qemu(self):
        path = self.instance / "manifest.json"
        for overrides, field in (
            ({"architecture": None}, "architecture"),
            ({"firmware": None}, "firmware"),
            ({"firmware": []}, "firmware"),
            ({"seed_sha256": None}, "seed_sha256"),
            ({"firmware": "OVMF", "ovmf": []}, "ovmf.code_sha256"),
            ({"firmware": "OVMF", "ovmf": {}}, "ovmf.code_sha256"),
            ({"firmware": "OVMF", "ovmf": {"code_sha256": "x" * 64}}, "ovmf.code_sha256"),
        ):
            with self.subTest(overrides=overrides):
                manifest = self.manifest | overrides
                path.write_text(json.dumps({key: value for key, value in manifest.items() if value is not None}))
                result = self.run_instance()
                self.assert_rejected(result, field)
                self.assertIn(str(path), result.stderr)

    def test_valid_seed_launches_both_firmwares_with_mutated_guest_state(self):
        for firmware, attachment in (("SeaBIOS", "media=cdrom"), ("OVMF", "if=virtio")):
            with self.subTest(firmware=firmware):
                result = self.launch(firmware, "--ssh-port", "2345", "--serial-log", "serial.log")
                self.assertEqual(result.returncode, 0, result.stderr)
                arguments = json.loads(self.launched.read_text())
                self.assertIn(f"file=seed.iso,format=raw,{attachment},readonly=on", arguments)
                self.assertIn("file:" + str(self.work / "serial.log"), arguments)
                self.assertIn("user,model=virtio-net-pci,restrict=on,hostfwd=tcp:127.0.0.1:2345-:22", arguments)

    def test_serial_log_rejects_instance_inputs_and_aliases_before_qemu(self):
        names = ("manifest.json", "system.qcow2", "seed.iso", "uefi-code.fd", "uefi-vars.fd")
        for firmware in ("SeaBIOS", "OVMF"):
            self.manifest["firmware"] = firmware
            (self.instance / "manifest.json").write_text(json.dumps(self.manifest))
            originals = {name: (self.instance / name).read_bytes() for name in names}
            for name in names:
                source = self.instance / name
                for kind in ("absolute", "relative", "symlink", "hardlink"):
                    with self.subTest(firmware=firmware, source=name, alias=kind):
                        alias = self.work / "serial-alias.log"
                        alias.unlink(missing_ok=True)
                        if kind == "absolute":
                            log = source
                        elif kind == "relative":
                            log = Path("instance") / ".." / "instance" / name
                        elif kind == "symlink":
                            alias.symlink_to(source)
                            log = alias
                        else:
                            os.link(source, alias)
                            log = alias
                        try:
                            result = self.run_instance("--serial-log", str(log))
                            self.assert_rejected(result, "--serial-log")
                            self.assertIn(str(source), result.stderr)
                            for item, content in originals.items():
                                self.assertEqual((self.instance / item).read_bytes(), content)
                            if kind == "symlink":
                                self.assertTrue(alias.is_symlink())
                            elif kind == "hardlink":
                                self.assertTrue(alias.samefile(source))
                        finally:
                            alias.unlink(missing_ok=True)
                            for item, content in originals.items():
                                (self.instance / item).write_bytes(content)

    def test_independent_existing_serial_log_remains_usable(self):
        log = self.instance / "serial.log"
        log.write_bytes(b"previous log")
        result = self.launch("OVMF", "--serial-log", str(log))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(log.read_bytes(), b"serial output\n")
        arguments = json.loads(self.launched.read_text())
        self.assertIn("file:" + str(log), arguments)

    def test_unavailable_qemu_executable_reports_name_and_reason(self):
        executable = self.bin / "qemu-system-x86_64"
        self.environment["PATH"] = str(self.bin)
        self.environment["LC_ALL"] = "C"
        executable.unlink()
        for reason in ("No such file or directory", "Permission denied"):
            with self.subTest(reason=reason):
                if reason == "Permission denied":
                    executable.write_text("not executable\n")
                    executable.chmod(0o644)
                self.assert_rejected(self.launch(), f"cannot execute {executable.name}: {reason}")

    def test_replaced_or_truncated_seed_is_rejected_before_qemu_for_both_firmwares(self):
        for firmware in ("SeaBIOS", "OVMF"):
            for content in (b"replaced NoCloud seed", b""):
                with self.subTest(firmware=firmware, content=content):
                    self.seed.write_bytes(content)
                    self.assert_rejected(self.launch(firmware), "NoCloud seed differs from the prepared instance")

    def test_missing_or_unreadable_seed_is_rejected_without_a_traceback(self):
        self.seed.unlink()
        for firmware in ("SeaBIOS", "OVMF"):
            with self.subTest(firmware=firmware, source="missing"):
                self.assert_rejected(self.launch(firmware), "cannot read prepared NoCloud seed")
        self.seed.write_bytes(b"prepared NoCloud seed")
        self.seed.chmod(0)
        try:
            if os.geteuid() == 0:
                self.skipTest("permission denial requires an unprivileged user")
            for firmware in ("SeaBIOS", "OVMF"):
                with self.subTest(firmware=firmware, source="unreadable"):
                    self.assert_rejected(self.launch(firmware), "cannot read prepared NoCloud seed")
        finally:
            self.seed.chmod(stat.S_IRUSR | stat.S_IWUSR)

    def test_missing_or_malformed_seed_digest_is_rejected(self):
        for firmware in ("SeaBIOS", "OVMF"):
            for expected in (None, 7, "", "A" * 64, "g" * 64, "a" * 63, "a" * 64 + "\n"):
                with self.subTest(firmware=firmware, digest=expected):
                    self.manifest["seed_sha256"] = expected
                    self.assert_rejected(self.launch(firmware), "expected a lowercase SHA-256")
            with self.subTest(firmware=firmware, digest="missing"):
                del self.manifest["seed_sha256"]
                self.assert_rejected(self.launch(firmware), "expected a lowercase SHA-256")

    def test_fifo_and_directory_seed_are_rejected_without_blocking(self):
        self.seed.unlink()
        os.mkfifo(self.seed)
        self.assert_rejected(self.launch(), "NoCloud seed must be a regular file")
        self.seed.unlink()
        self.seed.mkdir()
        self.assert_rejected(self.launch(), "cannot read prepared NoCloud seed")

    def test_symlink_seed_is_rejected_before_qemu(self):
        original = self.instance / "original-seed.iso"
        self.seed.rename(original)
        self.seed.symlink_to(original.name)
        self.assert_rejected(self.launch(), "cannot read prepared NoCloud seed")

    def test_ovmf_code_read_failures_report_path_before_qemu(self):
        self.code.unlink()
        self.assert_rejected(
            self.launch("OVMF"),
            f"cannot read prepared OVMF code {self.code}: {os.strerror(errno.ENOENT)}",
        )

    def test_unreadable_ovmf_code_reports_path_before_qemu(self):
        if os.geteuid() == 0:
            self.skipTest("permission denial requires an unprivileged user")
        self.code.chmod(0)
        try:
            self.assert_rejected(
                self.launch("OVMF"),
                f"cannot read prepared OVMF code {self.code}: {os.strerror(errno.EACCES)}",
            )
        finally:
            self.code.chmod(stat.S_IRUSR | stat.S_IWUSR)

    def test_nonregular_ovmf_code_is_rejected_without_blocking(self):
        self.code.unlink()
        os.mkfifo(self.code)
        self.assert_rejected(self.launch("OVMF"), f"OVMF code must be a regular file: {self.code}")
        self.code.unlink()
        self.code.mkdir()
        self.assert_rejected(self.launch("OVMF"), f"OVMF code must be a regular file: {self.code}")
        self.code.rmdir()
        self.code.symlink_to("/dev/zero")
        self.assert_rejected(self.launch("OVMF"), f"OVMF code must be a regular file: {self.code}")

    def test_symlink_to_regular_ovmf_code_remains_supported(self):
        original = self.instance / "actual-code.fd"
        self.code.rename(original)
        self.code.symlink_to(original.name)
        result = self.launch("OVMF")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.launched.exists())

    def test_modified_ovmf_code_is_still_rejected(self):
        self.code.write_bytes(b"modified OVMF code")
        self.assert_rejected(self.launch("OVMF"), "OVMF code differs from the prepared instance")


if __name__ == "__main__":
    unittest.main()
