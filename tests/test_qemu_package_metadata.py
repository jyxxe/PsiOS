"""Check when the creator validates the staged Debian package."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


QEMU = Path(__file__).resolve().parents[1] / "images/qemu"
TOOL = '''import os
from pathlib import Path
import sys

name = Path(sys.argv[0]).name
log = Path(os.environ["FIXTURE_TOOL_LOG"])

def record(event):
    with log.open("a") as stream:
        print(event, file=stream)

if name == "dpkg-deb":
    assert sys.argv[1:3] == ["-W", "--showformat"]
    staged = Path(sys.argv[-1])
    assert staged.name == "psios-core.deb"
    disk = staged.parent / "system.qcow2"
    record("metadata after disk" if disk.exists() else "metadata before disk")
    values = {
        b"other package": "other-fixture amd64 1.0",
        b"wrong architecture": "psios-core arm64 1.0",
        b"valid package": "psios-core amd64 2:1.7+test",
    }
    if (fields := values.get(staged.read_bytes())) is None:
        print(f"invalid archive {staged}", file=sys.stderr)
        sys.exit(2)
    print(fields)
elif name == "qemu-img":
    record("qemu-img " + sys.argv[1])
    if sys.argv[1] == "info":
        print('{"format":"qcow2"}')
elif name == "genisoimage":
    record("seed")
    target = Path(sys.argv[sys.argv.index("-output") + 1])
    target.write_bytes(Path("psios-core.deb").read_bytes())
else:
    assert name == "ssh-keygen", name
    record("ssh-keygen")
'''


class QemuPackageMetadataTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        scripts = self.root / "creator"
        scripts.mkdir()
        for filename in ("create.py", "provision", "psios-provision.service"):
            shutil.copyfile(QEMU / filename, scripts / filename)
        self.creator = scripts / "create.py"
        self.base = self.root / "tiny.qcow2"
        self.base.write_bytes(b"base image fixture")
        (scripts / "base.json").write_text(json.dumps({
            "size_bytes": self.base.stat().st_size,
            "sha256": hashlib.sha256(self.base.read_bytes()).hexdigest(),
        }))
        self.key = self.root / "input.pub"
        self.key.write_text("ssh-ed25519 fixture\n")
        self.tool_log = self.root / "tools.log"
        tools = self.root / "bin"
        tools.mkdir()
        stub = tools / "tool"
        stub.write_text(f"#!{sys.executable}\n{TOOL}")
        stub.chmod(0o700)
        for name in ("ssh-keygen", "qemu-img", "genisoimage", "dpkg-deb"):
            (tools / name).symlink_to(stub.name)
        (tools / "mv").symlink_to(shutil.which("mv"))
        self.env = {**os.environ, "PATH": str(tools), "FIXTURE_TOOL_LOG": str(self.tool_log)}

    def run_creator(self, package, output):
        self.tool_log.write_text("")
        return subprocess.run(
            [sys.executable, "-I", "-B", self.creator, "--base", self.base, "--package", package,
             "--authorized-key", self.key, "--output", output],
            env=self.env, capture_output=True, text=True, timeout=10,
        )

    def test_invalid_metadata_is_reported_for_original_path_before_disk_work(self):
        for content, reason in (
            (b"corrupt archive", "could not read Debian package metadata"),
            (b"other package", "expected psios-core/amd64, got 'other-fixture'/'amd64'"),
            (b"wrong architecture", "expected psios-core/amd64, got 'psios-core'/'arm64'"),
        ):
            with self.subTest(content=content):
                package = self.root / "chosen input.deb"
                package.write_bytes(content)
                output = self.root / "node"
                reply = self.run_creator(package, output)
                self.assertEqual(reply.returncode, 1, reply.stderr)
                self.assertEqual(len(reply.stderr.splitlines()), 1, reply.stderr)
                self.assertIn(str(package), reply.stderr)
                self.assertTrue(reply.stderr.startswith(f"create.py: --package {package}"), reply.stderr)
                self.assertIn(reason, reply.stderr)
                self.assertEqual(self.tool_log.read_text().splitlines(), ["ssh-keygen", "metadata before disk"])
                self.assertFalse(output.exists())

    def test_missing_dpkg_deb_is_reported_for_original_path_before_disk_work(self):
        package = self.root / "chosen input.deb"
        package.write_bytes(b"valid package")
        (self.root / "bin" / "dpkg-deb").unlink()
        output = self.root / "node"
        reply = self.run_creator(package, output)
        self.assertEqual(reply.returncode, 1, reply.stderr)
        self.assertEqual(len(reply.stderr.splitlines()), 1, reply.stderr)
        self.assertTrue(reply.stderr.startswith(f"create.py: --package {package}"), reply.stderr)
        self.assertIn("cannot run dpkg-deb", reply.stderr)
        self.assertEqual(self.tool_log.read_text().splitlines(), ["ssh-keygen"])
        self.assertFalse(output.exists())

    def test_valid_metadata_and_the_staged_package_reach_the_seed_and_manifest(self):
        content = b"valid package"
        package = self.root / "chosen input.deb"
        package.write_bytes(content)
        output = self.root / "node"
        reply = self.run_creator(package, output)
        self.assertEqual(reply.returncode, 0, reply.stderr)
        self.assertEqual(self.tool_log.read_text().splitlines(),
                         ["ssh-keygen", "metadata before disk", "qemu-img info", "qemu-img resize", "seed"])
        manifest = json.loads((output / "manifest.json").read_text())
        self.assertEqual(manifest["package_version"], "2:1.7+test")
        self.assertEqual(manifest["package_sha256"], hashlib.sha256(content).hexdigest())
        self.assertEqual((output / "seed.iso").read_bytes(), content)
        self.assertFalse((output / "psios-core.deb").exists())
