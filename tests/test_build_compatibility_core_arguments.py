"""Check how the compatibility build tool reports missing or wrongly typed inputs."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


TOOL = Path(__file__).resolve().parents[1] / "tools" / "build-compatibility-core"


class BuildCompatibilityCoreArgumentsTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="psios-compatibility-args-")
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name)
        bindir = self.work / "bin"
        bindir.mkdir()
        self.log = self.work / "cargo.log"
        self.environment = {
            **os.environ,
            "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}",
            "PSIOS_BUILD_TEST_LOG": str(self.log),
        }
        cargo = bindir / "cargo"
        cargo.write_text("""#!/bin/sh
printf 'cargo %s\\n' "$*" >> "$PSIOS_BUILD_TEST_LOG"
""")
        cargo.chmod(0o700)

    def run_tool(self, workspace, target):
        return subprocess.run(
            ["sh", str(TOOL), str(workspace), str(target)],
            cwd=self.work, env=self.environment, capture_output=True, text=True, timeout=10)

    def assert_argument_error(self, result, needle):
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(result.stdout, "", result.stdout)
        self.assertEqual(result.stderr.count("\n"), 1, result.stderr)
        self.assertIn(needle, result.stderr)
        self.assertFalse(self.log.exists(), "cargo must not run for an argument error")

    def test_workspace_must_exist_and_be_a_directory(self):
        missing = self.work / "missing"
        self.assert_argument_error(
            self.run_tool(missing, self.work / "target"),
            f"archived workspace is missing or not a directory: {missing}")

    def test_workspace_must_not_be_a_regular_file(self):
        regular = self.work / "not-a-directory"
        regular.write_text("fixture\n")
        self.assert_argument_error(
            self.run_tool(regular, self.work / "target"),
            f"archived workspace is missing or not a directory: {regular}")

    def test_workspace_must_contain_a_manifest(self):
        workspace = self.work / "workspace"
        workspace.mkdir()
        self.assert_argument_error(
            self.run_tool(workspace, self.work / "target"),
            f"archived workspace has no Cargo.toml: {workspace / 'Cargo.toml'}")

    def test_existing_target_must_be_a_directory(self):
        workspace = self.work / "workspace"
        workspace.mkdir()
        (workspace / "Cargo.toml").write_text("[workspace]\n")
        target = self.work / "target-file"
        target.write_text("fixture\n")
        self.assert_argument_error(
            self.run_tool(workspace, target),
            f"compatibility target path is not a directory: {target}")

    def test_empty_target_is_rejected_before_cargo_runs(self):
        workspace = self.work / "workspace"
        workspace.mkdir()
        (workspace / "Cargo.toml").write_text("[workspace]\n")
        self.assert_argument_error(
            self.run_tool(workspace, ""),
            "compatibility target path must not be empty")

    def test_valid_inputs_still_run_clean_and_build(self):
        workspace = self.work / "workspace"
        workspace.mkdir()
        (workspace / "Cargo.toml").write_text("[workspace]\n")
        target = self.work / "target"
        result = self.run_tool(workspace, target)
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.log.read_text().splitlines()
        self.assertEqual(len(calls), 2, calls)
        self.assertTrue(calls[0].startswith("cargo clean "), calls)
        self.assertTrue(calls[1].startswith("cargo build "), calls)
        self.assertIn(str(workspace / "Cargo.toml"), calls[0])
        self.assertIn(str(target), calls[1])


if __name__ == "__main__":
    unittest.main()