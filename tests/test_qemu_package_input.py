"""Check QEMU package preflight without external tools or a real disk."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

QEMU = Path(__file__).resolve().parents[1] / "images/qemu"
PUBLIC_KEY = (
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAICI5ErINfyhSiJnQRwG3aAtrMkZbG4LJt4Q1b6LwhwZ2 fixture@test\n"
)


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

    def test_missing_seed_builder_is_diagnosed_before_preparation(self):
        keygen = shutil.which("ssh-keygen")
        if keygen is None:
            self.skipTest("ssh-keygen is required for the public key preflight")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = root / "fixture.qcow2"
            with base.open("wb") as disk:
                disk.truncate(json.loads((QEMU / "base.json").read_text())["size_bytes"])
            package = root / "fixture.deb"
            package.write_bytes(b"placeholder")
            key = root / "key.pub"
            key.write_text(PUBLIC_KEY)
            tools = root / "bin"
            tools.mkdir()
            (tools / "ssh-keygen").symlink_to(keygen)
            output = root / "node"
            result = subprocess.run(
                [sys.executable, "-I", "-B", str(QEMU / "create.py"), "--base", str(base),
                 "--package", str(package), "--authorized-key", str(key),
                 "--output", str(output)],
                capture_output=True, text=True, timeout=5, env={"PATH": str(tools)},
            )
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
            self.assertTrue(result.stderr.startswith("create.py: "), result.stderr)
            self.assertIn("genisoimage or xorriso", result.stderr)
            self.assertNotIn("Traceback", result.stderr)
            self.assertFalse(output.exists())

    def test_existing_or_uncreatable_output_is_diagnosed_before_preparation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = root / "fixture.qcow2"
            with base.open("wb") as disk:
                disk.truncate(json.loads((QEMU / "base.json").read_text())["size_bytes"])
            package = root / "fixture.deb"
            package.write_bytes(b"placeholder")
            key = root / "key.pub"
            key.write_text(PUBLIC_KEY)
            tools = root / "bin"
            tools.mkdir()
            builder = tools / "genisoimage"
            builder.write_text("#!/bin/sh\nexit 0\n")
            builder.chmod(0o755)
            environment = {"PATH": f"{tools}{os.pathsep}{os.environ['PATH']}"}
            existing = root / "node"
            existing.mkdir()
            (existing / "keep").write_text("keep")
            missing = root / "missing" / "node"
            for output, reason in (
                (existing, "already exists"),
                (missing, "No such file or directory"),
            ):
                with self.subTest(output=str(output)):
                    result = subprocess.run(
                        [sys.executable, "-I", "-B", str(QEMU / "create.py"), "--base", str(base),
                         "--package", str(package), "--authorized-key", str(key),
                         "--output", str(output)],
                        capture_output=True, text=True, timeout=5, env=environment,
                    )
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
                    self.assertTrue(result.stderr.startswith("create.py: "), result.stderr)
                    self.assertIn(str(output), result.stderr)
                    self.assertIn(reason, result.stderr)
                    self.assertNotIn("Traceback", result.stderr)
            self.assertEqual((existing / "keep").read_text(), "keep")

    @unittest.skipIf(getattr(os, "geteuid", lambda: 1)() == 0,
                     "root can create directories regardless of mode")
    def test_unwritable_output_parent_is_diagnosed_before_preparation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = root / "fixture.qcow2"
            with base.open("wb") as disk:
                disk.truncate(json.loads((QEMU / "base.json").read_text())["size_bytes"])
            package = root / "fixture.deb"
            package.write_bytes(b"placeholder")
            key = root / "key.pub"
            key.write_text(PUBLIC_KEY)
            tools = root / "bin"
            tools.mkdir()
            builder = tools / "genisoimage"
            builder.write_text("#!/bin/sh\nexit 0\n")
            builder.chmod(0o755)
            parent = root / "blocked"
            parent.mkdir()
            output = parent / "node"
            parent.chmod(0o555)
            try:
                result = subprocess.run(
                    [sys.executable, "-I", "-B", str(QEMU / "create.py"), "--base", str(base),
                     "--package", str(package), "--authorized-key", str(key),
                     "--output", str(output)],
                    capture_output=True, text=True, timeout=5,
                    env={"PATH": f"{tools}{os.pathsep}{os.environ['PATH']}"},
                )
            finally:
                parent.chmod(0o755)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertEqual(result.stderr,
                             f"create.py: cannot create output path {output}: Permission denied\n",
                             result.stderr)
            self.assertNotIn("Traceback", result.stderr)
            self.assertEqual(list(parent.iterdir()), [])
