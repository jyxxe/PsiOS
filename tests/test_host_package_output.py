"""Check that build-host-package rejects an unusable output path before any build."""
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
TOOL = REPO / "tools" / "build-host-package"

# Every packaging command is replaced so the tests observe whether a build started.
STUB = """#!/bin/bash
set -eu
printf '%s' "$(basename "$0")" >> "$PSIOS_TEST_PACKAGE_LOG"
printf ' %s\\n' "$*" >> "$PSIOS_TEST_PACKAGE_LOG"
case "$(basename "$0")" in
  dpkg-parsechangelog)
    case "${1:-}" in
      -SVersion) echo "1.0.0-1" ;;
      -SMaintainer) echo "Test Maintainer <test@example.invalid>" ;;
      *) echo "unexpected dpkg-parsechangelog arguments: $*" >&2; exit 1 ;;
    esac ;;
  dpkg-buildpackage)
    probe=$(mktemp -d)
    rmdir -- "$probe"
    : > ../psios-core_1.0.0-1_amd64.deb
    : > ../psios-core_1.0.0-1_amd64.buildinfo ;;
  rustc) printf 'rustc 1.100.0 (test)\\ncommit-hash: 0000\\n' ;;
  cp)
    if [[ "${1:-}:${2:-}" == --:SHA256SUMS ]]; then
      case "$PSIOS_PACKAGE_COPY_ACTION" in
        fail) echo "simulated checksum copy failure" >&2; exit 1 ;;
        collide|collide-empty)
          mkdir -p -- "$PSIOS_PACKAGE_OUTPUT"
          if [[ $PSIOS_PACKAGE_COPY_ACTION == collide ]]; then
            printf 'concurrent publisher\\n' > "$PSIOS_PACKAGE_OUTPUT/keep"
          fi ;;
      esac
    fi
    exec "$PSIOS_PACKAGE_SYSTEM_CP" "$@" ;;
  *) echo "unexpected command: $0" >&2; exit 1 ;;
esac
"""


def git(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), "-c", "user.name=Test",
                    "-c", "user.email=test@example.invalid", *args],
                   check=True, capture_output=True)


class HostPackageOutputTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="psios-host-package-")
        self.addCleanup(self.directory.cleanup)
        self.work = Path(self.directory.name)
        self.checkout = self.work / "checkout"
        (self.checkout / "tools").mkdir(parents=True)
        (self.checkout / "debian").mkdir()
        (self.checkout / "tools" / "build-host-package").write_bytes(TOOL.read_bytes())
        (self.checkout / "debian" / "changelog").write_text("psios-core (1.0.0-1) unstable; urgency=medium\n")
        (self.checkout / "Cargo.lock").write_text("# test lock\n")
        git(self.checkout, "init", "-q")
        git(self.checkout, "add", ".")
        git(self.checkout, "commit", "-q", "-m", "test tree")

        self.stubs = self.work / "stubs"
        self.stubs.mkdir()
        for name in ("dpkg-parsechangelog", "dpkg-buildpackage", "rustc", "cp"):
            path = self.stubs / name
            path.write_text(STUB)
            path.chmod(path.stat().st_mode | stat.S_IXUSR)
        self.log = self.work / "build.log"

    def run_tool(self, *arguments, copy_action="normal", tmpdir=None):
        environment = dict(os.environ)
        if tmpdir is not None:
            environment["TMPDIR"] = tmpdir
        environment["PATH"] = f"{self.stubs}:{environment['PATH']}"
        environment["PSIOS_TEST_PACKAGE_LOG"] = str(self.log)
        environment["PSIOS_PACKAGE_COPY_ACTION"] = copy_action
        environment["PSIOS_PACKAGE_OUTPUT"] = str(arguments[0])
        environment["PSIOS_PACKAGE_SYSTEM_CP"] = shutil.which("cp")
        return subprocess.run(
            ["bash", str(self.checkout / "tools" / "build-host-package"), *arguments],
            capture_output=True, text=True, timeout=120, env=environment,
            cwd=self.work if tmpdir is not None else None)

    def started_build(self):
        return self.log.exists()

    def test_missing_parent_is_rejected_before_the_build_starts(self):
        out = self.work / "absent" / "package"
        result = self.run_tool(str(out))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("output parent directory does not exist", result.stderr)
        self.assertIn(str(self.work / "absent"), result.stderr)
        self.assertFalse(self.started_build(), "no packaging command may run")
        self.assertFalse(out.exists())

    def assert_tmpdir_failure(self, result, directory, out):
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr.splitlines(), [f"cannot create a build directory in TMPDIR: {directory}"])
        self.assertFalse(self.started_build())
        self.assertFalse(out.exists())
        self.assertEqual(list(out.parent.glob(".build-host-package.*")), [])

    def test_missing_tmpdir_is_reported_before_building(self):
        out = self.work / "package"
        missing = self.work / "missing scratch"
        result = self.run_tool(str(out), tmpdir=str(missing))
        self.assert_tmpdir_failure(result, missing, out)

    def test_failed_mktemp_reports_default_tmpdir(self):
        mktemp = self.stubs / "mktemp"
        mktemp.write_text("""#!/bin/sh
if [ "$#" -eq 1 ] && [ "$1" = -d ]; then
    echo 'simulated build directory allocation failure' >&2
    exit 1
fi
command -p mktemp "$@"
""")
        mktemp.chmod(0o700)
        out = self.work / "package"
        with patch.dict(os.environ):
            os.environ.pop("TMPDIR", None)
            result = self.run_tool(str(out))
        self.assert_tmpdir_failure(result, "/tmp", out)

    def test_existing_target_is_still_refused(self):
        out = self.work / "already"
        out.mkdir()
        result = self.run_tool(str(out))
        self.assertEqual(result.returncode, 2)
        self.assertIn(f"output directory already exists: {out}", result.stderr)
        self.assertFalse(self.started_build())

    def assert_dangling_output_refused(self, suffix):
        target = self.work / "package-next"
        output = self.work / "package"
        output.symlink_to(target.name)
        result = self.run_tool(str(output) + suffix)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("output directory already exists", result.stderr)
        self.assertFalse(self.started_build())
        self.assertEqual(output.readlink(), Path(target.name))
        self.assertFalse(target.exists())

    def test_dangling_output_link_is_refused_before_packaging(self):
        self.assert_dangling_output_refused("")

    def test_dangling_output_link_with_trailing_slash_is_refused(self):
        self.assert_dangling_output_refused("/")

    def test_new_output_in_a_linked_parent_is_published(self):
        parent = self.work / "builds"
        parent.mkdir()
        linked_parent = self.work / "latest"
        linked_parent.symlink_to(parent.name, target_is_directory=True)
        result = self.run_tool(str(linked_parent / "package"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((parent / "package" / "SHA256SUMS").is_file())

    def test_relative_output_uses_the_exact_parent_name(self):
        parent = self.work / "builds\n"
        parent.mkdir()
        (self.work / "builds").mkdir()
        relative = os.path.relpath(parent / "package")
        result = self.run_tool(relative)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((parent / "package" / "SHA256SUMS").is_file())
        self.assertFalse((self.work / "builds" / "package").exists())

    def test_a_valid_path_still_produces_the_package_and_sums(self):
        out = self.work / "package"
        result = self.run_tool(str(out))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.started_build())
        produced = sorted(path.name for path in out.iterdir())
        self.assertIn("SHA256SUMS", produced)
        self.assertTrue(any(name.endswith(".deb") for name in produced), produced)
        self.assertTrue(any(name.endswith(".buildinfo") for name in produced), produced)
        sums = (out / "SHA256SUMS").read_text().split()
        self.assertIn("SHA256SUMS", produced)
        self.assertTrue(sums and len(sums) % 2 == 0)
        # The staging directory must not survive a successful build.
        self.assertEqual([path.name for path in self.work.iterdir() if path.name.startswith(".build-host-package.")], [])

    def test_failed_copy_leaves_output_path_available_for_retry(self):
        out = self.work / "package"
        result = self.run_tool(str(out), copy_action="fail")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("simulated checksum copy failure", result.stderr)
        self.assertFalse(out.exists())
        self.assertEqual(list(self.work.glob(".build-host-package.*")), [])

        result = self.run_tool(str(out))
        self.assertEqual(result.returncode, 0, result.stderr)
        verified = subprocess.run(["sha256sum", "--check", "SHA256SUMS"], cwd=out,
                                  capture_output=True, text=True, timeout=10)
        self.assertEqual(verified.returncode, 0, verified.stdout + verified.stderr)

    def test_relative_tmpdir_survives_directory_changes_and_is_cleaned_on_retry(self):
        scratch = self.work / "scratch space"
        scratch.mkdir()
        tmpdir = "./" + scratch.name
        out = self.work / "package"

        failed = self.run_tool(str(out), copy_action="fail", tmpdir=tmpdir)
        self.assertIn("simulated checksum copy failure", failed.stderr)
        self.assertNotEqual(failed.returncode, 0)
        self.assertFalse(out.exists())
        self.assertEqual(list(scratch.iterdir()), [])

        result = self.run_tool(str(out), tmpdir=tmpdir)
        self.assertEqual(result.returncode, 0, result.stderr)
        subprocess.run(["sha256sum", "--check", "SHA256SUMS"], cwd=out,
                       capture_output=True, check=True)
        self.assertEqual(list(scratch.iterdir()), [])

    def test_publication_preserves_a_concurrently_created_destination(self):
        for action, entries in (("collide-empty", []), ("collide", ["keep"])):
            with self.subTest(action=action):
                out = self.work / action
                result = self.run_tool(str(out), copy_action=action)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual([path.name for path in out.iterdir()], entries)
                self.assertEqual(list(self.work.glob(".build-host-package.*")), [])
        self.assertEqual((self.work / "collide" / "keep").read_text(), "concurrent publisher\n")

    def test_an_unwritable_parent_is_reported(self):
        parent = self.work / "locked"
        parent.mkdir()
        parent.chmod(0o500)
        self.addCleanup(parent.chmod, 0o700)
        if os.access(parent, os.W_OK):
            self.skipTest("the test user can still write to a 0500 directory")
        result = self.run_tool(str(parent / "package"))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("cannot create a directory in the output parent", result.stderr)
        self.assertFalse(self.started_build())


if __name__ == "__main__":
    unittest.main()
