"""Check output diagnostics of the local inference build without compiling anything."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


TOOL = Path(__file__).resolve().parents[1] / "tools" / "build-local-inference"
SOURCE_SIZE = 39335051


class LocalInferenceOutputTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="psios-local-inference-")
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name)
        self.tool = self.work / "tools" / TOOL.name
        self.tool.parent.mkdir(parents=True)
        self.tool.write_bytes(TOOL.read_bytes())
        self.source = self.work / "source.tar.gz"
        with open(self.source, "wb") as output:
            output.truncate(SOURCE_SIZE)

        bin_dir = self.work / "bin"
        bin_dir.mkdir()
        self.log = self.work / "commands.log"
        self.environment = {
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "PSIOS_LOCAL_TEST_LOG": str(self.log),
            "PSIOS_LOCAL_TEST_MKTEMP": shutil.which("mktemp"),
        }
        mktemp = bin_dir / "mktemp"
        mktemp.write_text(r'''#!/bin/sh
printf 'mktemp %s\n' "$*" >> "$PSIOS_LOCAL_TEST_LOG"
exec "$PSIOS_LOCAL_TEST_MKTEMP" "$@"
''')
        mktemp.chmod(0o700)
        for name in ("cc", "c++"):
            compiler = bin_dir / name
            compiler.write_text(f'''#!{sys.executable}
import os
with open(os.environ['PSIOS_LOCAL_TEST_LOG'], 'a') as log:
    log.write('{name}\\n')
raise SystemExit(99)
''')
            compiler.chmod(0o700)

    def run_tool(self, output):
        return subprocess.run(["sh", self.tool, self.source, output], cwd=self.work,
                              env=self.environment, capture_output=True, text=True, timeout=10)

    def assert_clean_failure(self, result, needle, staging=False):
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(result.stdout, "", result.stdout)
        self.assertEqual(result.stderr.count("\n"), 1, result.stderr)
        self.assertIn(needle, result.stderr)
        if not staging:
            self.assertFalse(self.log.exists(), "no staging or compiler should run")
            return
        calls = self.log.read_text().splitlines() if self.log.exists() else []
        self.assertEqual(len(calls), 1, calls)
        self.assertTrue(calls[0].startswith("mktemp "), calls)

    def test_missing_parent_is_named(self):
        parent = self.work / "absent"
        self.assert_clean_failure(self.run_tool(parent / "engine.tar.gz"),
                                  f"output parent directory is missing: {parent}")

    def test_parent_that_is_a_file_is_named(self):
        parent = self.work / "not-a-directory"
        parent.write_text("fixture\n")
        self.assert_clean_failure(self.run_tool(parent / "engine.tar.gz"),
                                  f"output parent is not a directory: {parent}")

    def test_dangling_parent_symlink_is_named(self):
        parent = self.work / "dangling"
        parent.symlink_to(self.work / "absent")
        self.assert_clean_failure(self.run_tool(parent / "engine.tar.gz"),
                                  f"output parent is not a directory: {parent}")

    @unittest.skipIf(os.geteuid() == 0, "root ignores directory permissions")
    def test_unsearchable_parent_is_named(self):
        parent = self.work / "sealed"
        parent.mkdir()
        parent.chmod(0o000)
        self.addCleanup(parent.chmod, 0o700)
        self.assert_clean_failure(self.run_tool(parent / "engine.tar.gz"),
                                  f"cannot enter the output parent directory: {parent}")

    @unittest.skipIf(os.geteuid() == 0, "root ignores directory permissions")
    def test_unwritable_parent_is_named(self):
        parent = self.work / "read-only"
        parent.mkdir()
        parent.chmod(0o500)
        self.addCleanup(parent.chmod, 0o700)
        self.assert_clean_failure(self.run_tool(parent / "engine.tar.gz"),
                                  f"cannot create a directory in the output parent: {parent}",
                                  staging=True)

    def test_empty_archive_path_is_rejected_before_staging(self):
        self.assert_clean_failure(self.run_tool(""), "output archive path must not be empty")
        self.assertEqual(list(self.work.glob(".psios-local-inference.*")), [])

    def test_directory_spelling_is_rejected_before_staging(self):
        for output in ("engine.tar.gz/", "engine.tar.gz///",
                       str(self.work / "engine with spaces.tar.gz") + "/"):
            with self.subTest(output=output):
                result = self.run_tool(output)
                self.assert_clean_failure(result, "output archive path must not end with '/': " + output)
                self.assertFalse((self.work / output.rstrip("/")).exists())
                self.assertEqual(list(self.work.glob(".psios-local-inference.*")), [])

    def test_file_spelling_still_reaches_the_source_digest_gate(self):
        parent = self.work / "output with spaces"
        parent.mkdir()
        output = parent / "-engine.tar.gz"
        result = self.run_tool(output)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("source.tar.gz: FAILED", result.stdout)
        self.assertNotIn("output archive path", result.stderr)
        self.assertFalse(output.exists())
        self.assertEqual(list(parent.iterdir()), [])
        calls = self.log.read_text().splitlines()
        self.assertEqual(len(calls), 1, calls)
        self.assertTrue(calls[0].startswith("mktemp "), calls)

    def test_existing_archive_is_preserved(self):
        output = self.work / "engine.tar.gz"
        output.write_bytes(b"previous verified archive\n")
        self.assert_clean_failure(self.run_tool(output), f"output archive already exists: {output}")
        self.assertEqual(output.read_bytes(), b"previous verified archive\n")


if __name__ == "__main__":
    unittest.main()
