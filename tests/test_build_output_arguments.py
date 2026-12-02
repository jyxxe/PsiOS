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

    def test_help_flags_print_usage_without_starting_a_build(self):
        tools = ("build-portable-core", "build-local-inference",
                 "build-host-package", "build-compatibility-core",
                 "ci-install-ubuntu-packages")
        for tool in tools:
            for flag in ("-h", "--help"):
                with self.subTest(tool=tool, flag=flag):
                    result = subprocess.run(
                        ["bash", str(TOOLS / tool), flag], cwd=self.work,
                        env=self.environment, capture_output=True, text=True, timeout=20)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn("usage:", result.stdout)
                    self.assertEqual(result.stderr, "")
                    self.assertFalse(self.log.exists(), "no build command may run for help")
                    self.assertEqual(sorted(path.name for path in self.work.iterdir()), ["bin"],
                                     "help must not create output or staging entries")

    @unittest.skipIf(os.geteuid() == 0, "root ignores directory write permissions")
    def test_portable_core_rejects_an_unwritable_output_parent(self):
        parent = self.work / "readonly"
        parent.mkdir()
        parent.chmod(0o555)
        self.addCleanup(parent.chmod, 0o755)
        result = self.run_tool("build-portable-core", str(parent / "core.tar.gz"))
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(result.stdout, "", result.stdout)
        self.assertEqual(result.stderr.count("\n"), 1, result.stderr)
        self.assertIn(
            f"cannot create a directory in the output parent: {parent}", result.stderr)
        self.assertNotIn("mktemp", result.stderr)
        self.assertEqual(list(parent.iterdir()), [])
        if self.log.exists():
            calls = self.log.read_text()
            self.assertNotIn("docker", calls)
            self.assertNotIn("dpkg-buildpackage", calls)

    def test_local_inference_names_an_existing_output_before_building(self):
        archive = self.work / "engine.tar.gz"
        archive.write_bytes(b"existing archive")
        result = self.run_tool(
            "build-local-inference", self.work / "absent-source.tar.gz", archive)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(result.stdout, "", result.stdout)
        self.assertEqual(result.stderr.count("\n"), 1, result.stderr)
        self.assertIn(f"output archive already exists: {archive}", result.stderr)
        self.assertEqual(archive.read_bytes(), b"existing archive")
        self.assertFalse(self.log.exists(), "no build command may run for an existing output path")


if __name__ == "__main__":
    unittest.main()
