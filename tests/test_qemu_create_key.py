"""Exercise the QEMU creator CLI before image or seed assembly."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


CREATOR = Path(__file__).resolve().parents[1] / "images/qemu/create.py"
SSH_KEYGEN = shutil.which("ssh-keygen")


class QemuAuthorizedKeyTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name)
        self.base = self.work / "fixture.img"
        release = json.loads(CREATOR.with_name("base.json").read_text())
        with self.base.open("wb") as fixture:
            fixture.truncate(release["size_bytes"])
        self.package = self.work / "fixture.deb"
        self.package.write_bytes(b"placeholder")
        self.output = self.work / "instance"

    def launch(self, key, *, env=None):
        return subprocess.run(
            [sys.executable, "-B", CREATOR, "--base", self.base, "--package", self.package,
             "--authorized-key", key, "--output", self.output],
            env=env, capture_output=True, text=True, timeout=5,
        )

    def assert_key_error(self, key, reason):
        result = self.launch(key, env={**os.environ, "LC_ALL": "C"})
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
        self.assertIn(f"--authorized-key {str(key)!r}", result.stderr)
        self.assertIn(reason, result.stderr)
        self.assertFalse(self.output.exists())

    def test_missing_public_key_reports_path_and_os_error(self):
        self.assert_key_error(self.work / "missing.pub", "No such file or directory")

    def test_directory_is_reported_as_a_non_regular_public_key_file(self):
        path = self.work / "key-directory"
        path.mkdir()
        self.assert_key_error(path, "expected a regular public key file")

    def test_over_limit_public_key_reports_actual_bytes_and_limit(self):
        path = self.work / "large.pub"
        path.write_bytes(b"x" * 16385)
        self.assert_key_error(path, "16385 bytes, limit is 16384 bytes (16 KiB)")

    def test_undecodable_public_key_names_the_utf8_requirement(self):
        path = self.work / "not-utf8.pub"
        path.write_bytes(b"\xff\n")
        self.assert_key_error(path, "public key file is not valid UTF-8")

    @unittest.skipUnless(SSH_KEYGEN, "requires OpenSSH ssh-keygen")
    def test_malformed_public_key_with_supported_prefix_still_runs_ssh_keygen(self):
        path = self.work / "invalid-key.pub"
        path.write_bytes(b"ssh-ed25519 AAAA\n")
        self.assert_key_error(path, "ssh-keygen rejected the public key")

    @unittest.skipUnless(SSH_KEYGEN, "requires OpenSSH ssh-keygen")
    def test_valid_public_key_reaches_seed_builder_validation(self):
        private_key = self.work / "fixture-key"
        subprocess.run([SSH_KEYGEN, "-q", "-t", "ed25519", "-N", "", "-C", "fixture", "-f", private_key],
                       check=True, capture_output=True, timeout=5)
        tools = self.work / "tools"
        tools.mkdir()
        (tools / "ssh-keygen").symlink_to(Path(SSH_KEYGEN).resolve())
        result = self.launch(private_key.with_suffix(".pub"), env={**os.environ, "PATH": str(tools)})
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("NoCloud seed assembly requires genisoimage or xorriso", result.stderr)
        self.assertFalse(self.output.exists())
