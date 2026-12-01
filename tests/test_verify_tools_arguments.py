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
        return subprocess.run(["bash", self.tools / name, argument, EXPECTED],
                              cwd=self.work, env=self.environment,
                              capture_output=True, text=True, timeout=10)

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


if __name__ == "__main__":
    unittest.main()