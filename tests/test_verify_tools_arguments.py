"""Check how the verification tools report missing or wrongly typed inputs."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


TOOLS = Path(__file__).resolve().parents[1] / "tools"
EXPECTED = "a" * 40


class VerifyToolArgumentsTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="psios-verify-args-")
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name)
        self.tools = self.work / "tools"
        self.tools.mkdir()
        for name in ("verify-portable-core", "verify-host-package"):
            (self.tools / name).write_bytes((TOOLS / name).read_bytes())
        (self.tools / "lib").mkdir()
        (self.tools / "lib" / "attestation.sh").write_bytes(
            (TOOLS / "lib" / "attestation.sh").read_bytes())
        (self.tools / "lib" / "artifact_snapshot.py").write_bytes(
            (TOOLS / "lib" / "artifact_snapshot.py").read_bytes())
        rescue = self.work / "images" / "rescue"
        rescue.mkdir(parents=True)
        (rescue / "boot_media.py").write_bytes((TOOLS.parent / "images" / "rescue" / "boot_media.py").read_bytes())

        bin_dir = self.work / "bin"
        bin_dir.mkdir()
        self.log = self.work / "commands.log"
        self.environment = {
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "PSIOS_VERIFY_TEST_LOG": str(self.log),
            "PSIOS_VERIFY_TEST_MKTEMP": shutil.which("mktemp"),
        }
        mktemp = bin_dir / "mktemp"
        mktemp.write_text(r'''#!/bin/sh
printf 'mktemp %s\n' "$*" >> "$PSIOS_VERIFY_TEST_LOG"
exec "$PSIOS_VERIFY_TEST_MKTEMP" "$@"
''')
        mktemp.chmod(0o700)
        gh = bin_dir / "gh"
        gh.write_text(f'''#!{sys.executable}
import os
with open(os.environ['PSIOS_VERIFY_TEST_LOG'], 'a') as log:
    log.write('gh\\n')
raise SystemExit(99)
''')
        gh.chmod(0o700)

    def run_tool(self, name, argument):
        return self.run_arguments(name, argument, EXPECTED)

    def run_arguments(self, name, *arguments):
        return subprocess.run(["bash", self.tools / name, *arguments],
                              cwd=self.work, env=self.environment,
                              capture_output=True, text=True, timeout=10)

    def assert_environment_error(self, result, needle):
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(result.stdout, "", result.stdout)
        self.assertEqual(result.stderr.count("\n"), 1, result.stderr)
        self.assertIn(needle, result.stderr)
        self.assertFalse(self.log.exists(), "no staging or attestation should run")

    def assert_argument_error(self, result, needle):
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(result.stdout, "", result.stdout)
        self.assertEqual(result.stderr.count("\n"), 1, result.stderr)
        self.assertIn(needle, result.stderr)
        self.assertFalse(self.log.exists(), "no staging or attestation should run")

    def test_portable_archive_must_exist(self):
        missing = self.work / "missing.tar.gz"
        self.assert_argument_error(self.run_tool("verify-portable-core", missing),
                                   f"portable archive is missing or not a regular file: {missing}")

    def test_portable_archive_must_be_a_regular_file(self):
        directory = self.work / "directory"
        directory.mkdir()
        self.assert_argument_error(self.run_tool("verify-portable-core", directory),
                                   f"portable archive is missing or not a regular file: {directory}")

    def test_host_package_directory_must_exist(self):
        missing = self.work / "missing"
        self.assert_argument_error(self.run_tool("verify-host-package", missing),
                                   f"unpacked package directory is missing or not a directory: {missing}")

    def test_host_package_directory_must_be_a_directory(self):
        regular = self.work / "not-a-directory"
        regular.write_text("fixture\n")
        self.assert_argument_error(self.run_tool("verify-host-package", regular),
                                   f"unpacked package directory is missing or not a directory: {regular}")

    def test_empty_package_directory_stays_a_verification_failure(self):
        empty = self.work / "empty"
        empty.mkdir()
        result = self.run_tool("verify-host-package", empty)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stderr, "expected exactly one amd64 Core package\n")
        self.assertFalse(self.log.exists(), "no staging or attestation should run")

    def test_missing_python3_is_an_environment_error(self):
        archive = self.work / "portable.tar.gz"
        archive.write_bytes(b"fixture\n")
        limited = self.work / "limited"
        limited.mkdir()
        for name in ("dirname", "realpath"):
            (limited / name).symlink_to(shutil.which(name))
        environment = {**os.environ, "PATH": str(limited)}
        result = subprocess.run(
            [shutil.which("bash"), self.tools / "verify-portable-core", archive, EXPECTED],
            cwd=self.work, env=environment, capture_output=True, text=True, timeout=10)
        self.assert_environment_error(result, "python3 is required to stage attestation inputs")

    def test_missing_gh_is_an_environment_error(self):
        archive = self.work / "portable.tar.gz"
        archive.write_bytes(b"fixture\n")
        # The harness removes the fake ``gh``, but the ambient PATH may still
        # carry a real one (GitHub-hosted runners ship it). Build a PATH that
        # only exposes the commands needed before the gh check, exactly as the
        # python3 scenario above does, so "missing" is genuine.
        limited = self.work / "limited-gh-bin"
        limited.mkdir()
        for name in ("dirname", "realpath", "python3"):
            (limited / name).symlink_to(shutil.which(name))
        environment = {**os.environ, "PATH": str(limited)}
        result = subprocess.run(
            [shutil.which("bash"), self.tools / "verify-portable-core", archive, EXPECTED],
            cwd=self.work, env=environment, capture_output=True, text=True, timeout=10)
        self.assert_environment_error(
            result, "GitHub CLI (gh) is required to verify build attestations")

    def test_missing_provenance_bundle_is_an_environment_error(self):
        archive = self.work / "portable.tar.gz"
        archive.write_bytes(b"fixture\n")
        missing = self.work / "provenance.jsonl"
        self.assert_environment_error(
            self.run_arguments("verify-portable-core", archive, EXPECTED, missing),
            f"provenance bundle is missing or not a regular file: {missing}")

    def test_missing_trusted_root_is_an_environment_error(self):
        archive = self.work / "portable.tar.gz"
        archive.write_bytes(b"fixture\n")
        provenance = self.work / "provenance.jsonl"
        provenance.write_bytes(b"")
        missing = self.work / "trusted-root.jsonl"
        self.assert_environment_error(
            self.run_arguments("verify-portable-core", archive, EXPECTED, provenance, missing),
            f"trusted root is missing or not a regular file: {missing}")

    def test_host_package_missing_provenance_is_an_environment_error(self):
        package = self.work / "package"
        package.mkdir()
        (package / "psios-core_1.0_amd64.deb").write_bytes(b"fixture\n")
        missing = self.work / "provenance.jsonl"
        self.assert_environment_error(
            self.run_arguments("verify-host-package", package, EXPECTED, missing),
            f"provenance bundle is missing or not a regular file: {missing}")


if __name__ == "__main__":
    unittest.main()