"""Check portable archive output handling without running Docker."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest


TOOL = Path(__file__).resolve().parents[1] / "tools" / "build-portable-core"


class PortableCoreOutputTest(unittest.TestCase):
    def git(self, *args):
        subprocess.run(["git", "-C", self.checkout, "-c", "user.name=Test",
                        "-c", "user.email=test@example.invalid", *args],
                       check=True, capture_output=True)

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="psios-portable-output-")
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name)
        self.checkout = self.work / "checkout"
        self.tool = self.checkout / "tools" / TOOL.name
        self.tool.parent.mkdir(parents=True)
        self.tool.write_bytes(TOOL.read_bytes())
        for name in ("Cargo.toml", "Cargo.lock", "crates/fixture", "docs/v1/schemas/fixture",
                     "contrib/portable/Dockerfile"):
            path = self.checkout / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("fixture\n")
        for args in (("init", "-q"), ("add", "."), ("commit", "-qm", "fixture")):
            self.git(*args)

        bin_dir = self.work / "bin"
        bin_dir.mkdir()
        self.log = self.work / "commands.log"
        self.environment = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                            "PSIOS_PORTABLE_TEST_LOG": str(self.log),
                            "PSIOS_PORTABLE_TEST_ROOT": str(self.work),
                            "PSIOS_PORTABLE_TEST_MKTEMP": shutil.which("mktemp")}

        # Record attempted staging while preventing the baseline from writing outside the fixture.
        mktemp = bin_dir / "mktemp"
        mktemp.write_text(r'''#!/bin/sh
printf 'mktemp %s\n' "$*" >> "$PSIOS_PORTABLE_TEST_LOG"
case "$3" in
  "$PSIOS_PORTABLE_TEST_ROOT"/*) exec "$PSIOS_PORTABLE_TEST_MKTEMP" "$@" ;;
  *) exit 97 ;;
esac
''')
        mktemp.chmod(0o700)
        docker = bin_dir / "docker"
        docker.write_text(f'''#!{sys.executable}
import csv
import io
import os
import sys
import tarfile

with open(os.environ['PSIOS_PORTABLE_TEST_LOG'], 'a') as log:
    log.write('docker\\n')
with open(os.path.join(os.environ['PSIOS_PORTABLE_TEST_ROOT'], 'context.tar'), 'wb') as context:
    context.write(sys.stdin.buffer.read())
option = sys.argv[sys.argv.index('--output') + 1]
# Buildx parses this CSV with go-csvvalue and rejects fields without '='.
fields = next(csv.reader([option]))
if any('=' not in field for field in fields):
    sys.exit('invalid output option: ' + option)
settings = dict(field.split('=', 1) for field in fields)
if settings.get('type') != 'tar':
    sys.exit('unexpected export type: ' + option)
if '--secret' in sys.argv:
    secret = sys.argv[sys.argv.index('--secret') + 1]
    # The same CSV parser also reads --secret, so src= must be one whole field.
    secret_fields = next(csv.reader([secret]))
    if any('=' not in field for field in secret_fields):
        sys.exit('invalid secret option: ' + secret)
    parsed = dict(field.split('=', 1) for field in secret_fields)
    if not parsed.get('id') or not parsed.get('src'):
        sys.exit('missing secret id or source: ' + secret)
    with open(os.environ['PSIOS_PORTABLE_TEST_LOG'], 'a') as log:
        log.write('secret %s %s\\n' % (parsed['id'], parsed['src']))
with tarfile.open(settings['dest'], 'w') as archive:
    for name in ('psiosd', 'psiosctl'):
        data = name.encode()
        entry = tarfile.TarInfo(name)
        entry.mode = 0o755
        entry.size = len(data)
        archive.addfile(entry, io.BytesIO(data))
''')
        docker.chmod(0o700)

    def run_tool(self, output, **environment):
        return subprocess.run(["bash", self.tool, output], cwd=self.work,
                              env={**self.environment, **environment},
                              capture_output=True, text=True, timeout=10)

    def test_trailing_slash_is_rejected_before_staging_or_build(self):
        output = "core.tar.gz/"
        result = self.run_tool(output)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("output archive path must not end with '/'", result.stderr)
        self.assertIn(output, result.stderr)
        self.assertFalse((self.work / "core.tar.gz").exists())
        self.assertFalse(self.log.exists(), "neither mktemp nor Docker should run")

    def test_invalid_parent_is_reported_before_staging_or_build(self):
        blocked = self.work / "not-a-directory"
        blocked.write_text("fixture\n")
        for parent in (self.work / "absent", blocked):
            with self.subTest(parent=parent.name):
                result = self.run_tool(parent / "core.tar.gz")
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("output parent directory", result.stderr)
                self.assertIn(str(parent), result.stderr)
                self.assertFalse(self.log.exists(), "neither mktemp nor Docker should run")

    def test_relative_parent_starting_with_dash_gets_complete_archive(self):
        parent = self.work / "-draft builds"
        parent.mkdir()
        archive_name = "core.tar.gz"
        result = self.run_tool(f"{parent.name}/{archive_name}")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("docker\n", self.log.read_text())
        with tarfile.open(parent / archive_name, "r:gz") as archive:
            self.assertCountEqual(archive.getnames(), ["Cargo.lock", "SHA256SUMS", "psiosctl",
                                                       "psiosd", "source-commit"])
            self.assertEqual(archive.extractfile("psiosctl").read(), b"psiosctl")
        self.assertEqual(list(parent.iterdir()), [parent / archive_name])

    def test_output_parent_with_comma_gets_complete_archive(self):
        for name in ("release, candidate", 'release "candidate", final'):
            with self.subTest(parent=name):
                parent = self.work / name
                parent.mkdir()
                archive_name = "core.tar.gz"
                result = self.run_tool(f"{name}/{archive_name}")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("docker\n", self.log.read_text())
                with tarfile.open(parent / archive_name, "r:gz") as archive:
                    self.assertCountEqual(archive.getnames(),
                                          ["Cargo.lock", "SHA256SUMS", "psiosctl",
                                           "psiosd", "source-commit"])
                    self.assertEqual(archive.extractfile("psiosctl").read(), b"psiosctl")
                self.assertEqual(list(parent.iterdir()), [parent / archive_name])

    def test_cargo_ca_path_with_comma_stays_one_secret_source(self):
        parent = self.work / "release"
        parent.mkdir()
        ca = self.work / 'root "corp", ca.pem'
        ca.write_text("certificate\n")
        result = self.run_tool(parent / "core.tar.gz", CARGO_HTTP_CAINFO=str(ca))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"secret cargo_ca {ca}", self.log.read_text())

    def test_archive_modes_are_independent_of_git_tar_umask(self):
        images = self.checkout / "images"
        for tree, files in (("rescue", ("README.txt", "base.json", "inspect.py", "init")),
                            ("native", ("README.txt", "init", "bundle-layout"))):
            directory = images / tree
            directory.mkdir(parents=True)
            for name in files:
                path = directory / name
                path.write_text("root-files-v1\n" if name == "bundle-layout" else "fixture\n")
                path.chmod(0o755 if name in ("init", "inspect.py") else 0o644)
        (self.checkout / "crates/fixture").chmod(0o755)
        self.git("add", "images", "crates/fixture")
        self.git("commit", "-qm", "include executable and data files")

        for mask in ("0002", "0077"):
            with self.subTest(mask=mask):
                self.git("config", "tar.umask", mask)
                output = self.work / f"core-{mask}.tar.gz"
                result = self.run_tool(output)
                self.assertEqual(result.returncode, 0, result.stderr)
                with tarfile.open(self.work / "context.tar") as context:
                    self.assertEqual(context.getmember("crates/fixture").mode, 0o775)
                    self.assertEqual(context.getmember("Cargo.lock").mode, 0o664)
                with tarfile.open(output, "r:gz") as archive:
                    for tree in ("native", "rescue"):
                        self.assertEqual(archive.getmember(f"{tree}/init").mode, 0o755)
                        self.assertEqual(archive.getmember(f"{tree}/README.txt").mode, 0o644)

        self.assertEqual((self.work / "core-0002.tar.gz").read_bytes(),
                         (self.work / "core-0077.tar.gz").read_bytes())

    def test_existing_archive_is_preserved(self):
        archive = self.work / "core.tar.gz"
        archive.write_bytes(b"existing archive")
        result = self.run_tool(archive)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn(f"output archive already exists: {archive}", result.stderr)
        self.assertEqual(archive.read_bytes(), b"existing archive")
        self.assertFalse(self.log.exists(), "neither mktemp nor Docker should run")


if __name__ == "__main__":
    unittest.main()
