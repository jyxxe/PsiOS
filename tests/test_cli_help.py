"""--help/--version write results to stdout and share the stdout failure contract."""
import os
from pathlib import Path
import subprocess
import unittest

BINARIES = ("psiosctl", "psiosd", "psios-mcp")
FLAGS = ("--help", "--version")


class HelpOutput(unittest.TestCase):
    def test_help_and_version_report_an_unwritable_stdout(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        for binary in BINARIES:
            for flag in FLAGS:
                command = [binaries / binary, flag]
                with self.subTest(binary=binary, flag=flag, sink="/dev/full"):
                    with open("/dev/full", "wb") as sink:
                        result = subprocess.run(
                            command, stdout=sink, stderr=subprocess.PIPE, timeout=2)
                    self.assert_stdout_failure_contract(result)
                with self.subTest(binary=binary, flag=flag, sink="closed pipe"):
                    read, write = os.pipe()
                    os.close(read)
                    try:
                        result = subprocess.run(
                            command, stdout=write, stderr=subprocess.PIPE, timeout=2)
                    finally:
                        os.close(write)
                    self.assert_stdout_failure_contract(result)

    def test_help_and_version_still_print_when_stdout_is_writable(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        for binary in BINARIES:
            for flag in FLAGS:
                with self.subTest(binary=binary, flag=flag):
                    result = subprocess.run(
                        [binaries / binary, flag], capture_output=True, timeout=2)
                    self.assertEqual(result.returncode, 0, result)
                    self.assertTrue(result.stdout, result)
                    self.assertEqual(result.stderr, b"")

    def test_version_names_the_invoked_binary(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        for binary in BINARIES:
            with self.subTest(binary=binary):
                result = subprocess.run(
                    [binaries / binary, "--version"], capture_output=True, text=True, timeout=2)
                self.assertEqual(result.returncode, 0, result)
                self.assertTrue(result.stdout.splitlines()[0].startswith(f"{binary} "),
                                result.stdout)

    def test_service_uid_help_identifies_the_daemon(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        for binary in ("psiosctl", "psios-mcp"):
            with self.subTest(binary=binary):
                help_text = subprocess.check_output(
                    [binaries / binary, "--help"], text=True, timeout=2)
                self.assertRegex(
                    help_text,
                    r"--service-uid <SERVICE_UID>\s+Expected UID of the daemon on the Unix socket\b",
                )

    def assert_stdout_failure_contract(self, result):
        self.assertEqual(result.returncode, 1, result)
        self.assertIn(b"cannot write result to stdout", result.stderr)
        self.assertEqual(len(result.stderr.splitlines()), 1, result)
        for leak in (b"panicked", b"rustc", b"RUST_BACKTRACE"):
            self.assertNotIn(leak, result.stderr)

    def test_local_model_help_identifies_the_configuration_file(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        for command in ("model-worker", "model-step"):
            with self.subTest(command=command):
                result = subprocess.run([binaries / "psiosctl", command, "--help"],
                                        capture_output=True, text=True, timeout=2)
                self.assertEqual(result.returncode, 0, result)
                self.assertIn(
                    "--local-model <CONFIG_FILE> Read the local inference JSON configuration file",
                    " ".join(result.stdout.split()))

    def test_backup_export_output_help_names_a_directory(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        result = subprocess.run([binaries / "psiosctl", "backup-export", "--help"],
                                capture_output=True, text=True, timeout=2)
        self.assertEqual(result.returncode, 0, result)
        help_text = " ".join(result.stdout.split())
        self.assertIn(
            "Usage: psiosctl backup-export [OPTIONS] --output <DIRECTORY> [FILE]",
            help_text)
        self.assertIn(
            "--output <DIRECTORY> Directory in a private parent for the new backup export",
            help_text)

    def test_every_cli_option_advertises_a_description(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        for binary, minimum in (("psiosctl", 500), ("psiosd", 40), ("psios-mcp", 10)):
            command = binaries / binary
            seen, current, missing, parsed = set(), [[]], {}, 0
            while current:
                path = current.pop(0)
                key = " ".join(path)
                if key in seen or len(path) > 3:
                    continue
                seen.add(key)
                result = subprocess.run([command, *path, "--help"],
                                        capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, 0, result)
                for name, described in self.option_entries(result.stdout):
                    parsed += 1
                    if not described:
                        missing[" ".join(path + [name])] = True
                for name in self.command_names(result.stdout):
                    current.append(path + [name])
            self.assertGreater(parsed, minimum,
                               f"{binary}: help layout changed: too few options parsed")
            self.assertEqual(missing, {},
                             f"{binary} options without a description: {sorted(missing)}")

    def command_names(self, help_output):
        """Names in the `Commands:` section of one help page."""
        lines = help_output.splitlines()
        if "Commands:" not in lines:
            return []
        names = []
        for line in lines[lines.index("Commands:") + 1:]:
            # An empty or unindented line ends the section; an indented blank line is
            # the placeholder left by a command that has no description.
            if not line.strip():
                if line.startswith(" "):
                    continue
                break
            if not line.startswith(" "):
                break
            if line.startswith("  ") and not line.startswith("   "):
                parts = line[2:].split(None, 1)
                if not parts:
                    continue
                name = parts[0].rstrip(",")
                if name.startswith("-") or name == "help":
                    continue
                names.append(name)
        return names

    def option_entries(self, help_output):
        """Yield (option, has_description) for one `Options:` section."""
        lines = help_output.splitlines()
        if "Options:" not in lines:
            return []
        entries = []
        for line in lines[lines.index("Options:") + 1:]:
            # An empty or unindented line ends the section; an indented blank line is
            # the placeholder left by an option that has no description.
            if not line.strip():
                if line.startswith(" "):
                    continue
                break
            if not line.startswith(" "):
                break
            stripped = line.strip()
            if stripped.startswith("-"):
                name = stripped.split("  ", 1)[0]
                if name in ("-h, --help", "--help", "-V, --version", "--version"):
                    continue
                entries.append([name, len(stripped.split("  ", 1)) > 1])
            elif entries:
                entries[-1][1] = True
        return entries


if __name__ == "__main__":
    unittest.main()
