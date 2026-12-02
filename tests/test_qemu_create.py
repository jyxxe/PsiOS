"""Exercise QEMU instance publication with local stand-ins for image tools."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest


IMAGE_SCRIPTS = Path(__file__).resolve().parents[1] / "images" / "qemu"


class QemuCreateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="psios-test-qemu-create-")
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        for name in ("create.py", "provision", "psios-provision.service"):
            shutil.copyfile(IMAGE_SCRIPTS / name, self.work / name)
        base = self.work / "base.qcow2"
        base.write_bytes(b"test disk")
        (self.work / "base.json").write_text(json.dumps({
            "size_bytes": base.stat().st_size,
            "sha256": hashlib.sha256(base.read_bytes()).hexdigest(),
        }))
        package = self.work / "core.deb"
        package.write_bytes(b"test package")
        key = self.work / "test.pub"
        key.write_text("ssh-ed25519 fixture\n")
        self.output = self.work / "new instance"
        self.command = [
            sys.executable, "-B", "create.py", "--base", base.name, "--package", package.name,
            "--authorized-key", key.name, "--output", self.output.name,
        ]
        tools = self.work / "bin"
        tools.mkdir()
        for name, script in {
            "ssh-keygen": "exit 0",
            "dpkg-deb": "printf 'psios-core amd64 0.1.0\\n'",
            "genisoimage": 'while [ "$1" != -output ]; do shift; done\ncat user-data meta-data > "$2"',
            "qemu-img": """
if [ "$1" = info ]; then
    printf '{}\n'
elif [ -e pause-resize ]; then
    touch resize-started
    while [ ! -e resume-resize ]; do sleep 0.02; done
fi
""",
        }.items():
            tool = tools / name
            tool.write_text("#!/bin/sh\nset -eu\n" + script + "\n")
            tool.chmod(0o700)
        self.env = {**os.environ, "PATH": f"{tools}:{os.environ['PATH']}"}

    def run_creator(self, *arguments):
        return subprocess.run(
            [*self.command, *arguments], cwd=self.work, env=self.env,
            capture_output=True, text=True, timeout=10,
        )

    def stop_creator(self, process):
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.communicate(timeout=5)

    def start_paused_creator(self):
        (self.work / "pause-resize").touch()
        process = subprocess.Popen(
            self.command, cwd=self.work, env=self.env, start_new_session=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.addCleanup(self.stop_creator, process)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and process.poll() is None:
            if (self.work / "resize-started").exists():
                return process
            time.sleep(0.01)
        self.fail("the image creator did not reach qemu-img resize")

    def assert_instance(self, firmware, extra=()):
        self.assertEqual(
            {entry.name for entry in self.output.iterdir()},
            {"system.qcow2", "seed.iso", "manifest.json", *extra},
        )
        self.assertEqual(stat.S_IMODE(self.output.stat().st_mode), 0o700)
        manifest = json.loads((self.output / "manifest.json").read_text())
        self.assertEqual((manifest["architecture"], manifest["firmware"]), ("amd64", firmware))
        for name, field in (("system.qcow2", "disk_sha256"), ("seed.iso", "seed_sha256")):
            self.assertEqual(manifest[field], hashlib.sha256((self.output / name).read_bytes()).hexdigest())
        return manifest

    def test_terminated_creation_can_retry_the_same_output(self):
        process = self.start_paused_creator()
        os.killpg(process.pid, signal.SIGTERM)
        _, error = process.communicate(timeout=5)
        self.assertEqual(process.returncode, -signal.SIGTERM, error)
        self.assertFalse(self.output.exists())

        (self.work / "pause-resize").unlink()
        retry = self.run_creator()
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assert_instance("SeaBIOS")

    def test_output_created_during_assembly_is_preserved(self):
        process = self.start_paused_creator()
        self.assertFalse(self.output.exists())
        self.output.mkdir()
        (self.work / "resume-resize").touch()
        _, error = process.communicate(timeout=5)
        self.assertNotEqual(process.returncode, 0, error)
        self.assertIn("output already exists", error)
        self.assertEqual(list(self.output.iterdir()), [])

    def test_uefi_publication_includes_firmware_state_and_hashes(self):
        firmware = self.work / "firmware"
        firmware.mkdir()
        for name, size in (("OVMF_CODE_4M.fd", 3), ("OVMF_VARS_4M.fd", 1)):
            with (firmware / name).open("wb") as stream:
                stream.truncate(size * 1024 * 1024)
        result = self.run_creator("--firmware", "uefi", "--ovmf-dir", firmware)
        self.assertEqual(result.returncode, 0, result.stderr)
        manifest = self.assert_instance("OVMF", ("uefi-code.fd", "uefi-vars.fd"))
        for name, field, mode in (("uefi-code.fd", "code_sha256", 0o400),
                                  ("uefi-vars.fd", "initial_vars_sha256", 0o600)):
            installed = self.output / name
            self.assertEqual(stat.S_IMODE(installed.stat().st_mode), mode)
            self.assertEqual(manifest["ovmf"][field], hashlib.sha256(installed.read_bytes()).hexdigest())


if __name__ == "__main__":
    unittest.main()
