"""Build launchers reject explicitly empty arguments before staging or building."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


REPO = Path(__file__).resolve().parents[1]
TOOLS = REPO / "tools"


class BuildOutputArgumentsTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="psios-build-output-args-")
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name)
        bindir = self.work / "bin"
        bindir.mkdir()
        self.log = self.work / "commands.log"
        self.environment = {
            **os.environ,
            "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}",
            "PSIOS_BUILD_TEST_LOG": str(self.log),
        }
        for command in ("mktemp", "docker", "dpkg-buildpackage"):
            shim = bindir / command
            shim.write_text("""#!/bin/sh
printf '%s\\n' "$0 $*" >> "$PSIOS_BUILD_TEST_LOG"
exit 1
""")
            shim.chmod(0o700)

    def run_tool(self, tool, *arguments):
        return subprocess.run(
            ["bash", str(TOOLS / tool), *arguments],
            cwd=self.work, env=self.environment, capture_output=True, text=True, timeout=20)

    def assert_rejected(self, result, needle):
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(result.stdout, "", result.stdout)
        self.assertEqual(result.stderr.count("\n"), 1, result.stderr)
        self.assertIn(needle, result.stderr)
        self.assertFalse(self.log.exists(), "no staging or build command may run")

    def test_builders_reject_an_explicitly_empty_revision(self):
        for tool in ("build-host-package", "build-portable-core"):
            with self.subTest(tool=tool):
                self.assert_rejected(
                    self.run_tool(tool, "output", ""), "GIT_REVISION must not be empty")

    def test_host_package_rejects_an_empty_output_directory(self):
        self.assert_rejected(
            self.run_tool("build-host-package", ""),
            "output directory must not be empty")

    def test_portable_core_rejects_an_empty_archive_path(self):
        self.assert_rejected(
            self.run_tool("build-portable-core", ""),
            "output archive path must not be empty")


if __name__ == "__main__":
    unittest.main()
