"""Every psiosctl subcommand named in the operator docs still exists."""
import os
from pathlib import Path
import re
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[1]
BINARY = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")) / "psiosctl"
SUBCOMMAND = re.compile(r"psiosctl ([a-z][a-z0-9-]*(?: [a-z][a-z0-9-]*)?)")


def documented_subcommands():
    found = {}
    for path in sorted((ROOT / "docs").glob("*.md")):
        for match in SUBCOMMAND.finditer(path.read_text(encoding="utf-8")):
            words = tuple(match.group(1).split())
            found.setdefault(words, path.name)
    return found


@unittest.skipUnless(BINARY.is_file(), "psiosctl binary is not built")
class DocumentedSubcommands(unittest.TestCase):
    def test_documented_subcommands_accept_help(self):
        commands = documented_subcommands()
        self.assertGreater(len(commands), 50, "docs should name psiosctl subcommands")
        for words, source in sorted(commands.items()):
            command = " ".join(words)
            result = subprocess.run([str(BINARY), *words, "--help"], capture_output=True, text=True)
            with self.subTest(command=command, source=source):
                self.assertEqual(
                    result.returncode, 0,
                    f"{source} documents `psiosctl {command}` but `--help` failed with "
                    f"{result.returncode}: {result.stderr.strip().splitlines()[:1]}",
                )