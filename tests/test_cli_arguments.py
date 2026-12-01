"""Every CLI positional argument advertises its meaning in --help."""
import os
from pathlib import Path
import subprocess
import unittest


class ArgumentHelp(unittest.TestCase):
    def test_every_cli_argument_advertises_a_description(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        for binary, minimum in (("psiosctl", 100), ("psiosd", 10)):
            command = binaries / binary
            seen, queue, missing, total = set(), [()], {}, 0
            while queue:
                path = queue.pop(0)
                key = " ".join(path)
                if key in seen or len(path) > 3:
                    continue
                seen.add(key)
                result = subprocess.run([command, *path, "--help"],
                                        capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, 0, result)
                for name in self.arguments(result.stdout):
                    total += 1
                    if name not in self.described_arguments(result.stdout):
                        missing[" ".join(path + (name,))] = True
                queue.extend(path + (sub,) for sub in self.subcommands(result.stdout))
            self.assertGreater(len(seen), minimum,
                               f"{binary}: help layout changed: too few commands parsed")
            self.assertEqual(missing, {}, f"{binary} arguments without a description: {sorted(missing)}")
            if binary == "psiosctl":
                self.assertGreater(total, 100,
                                   f"{binary}: help layout changed: too few arguments parsed")

    def described_arguments(self, help_output):
        """Return the positional arguments that come with a description."""
        described = set()
        for spec, description in self.section(help_output, "Arguments:"):
            if spec.startswith(("<", "[")) and description and not description.startswith("[default:"):
                described.add(spec)
        return described

    def arguments(self, help_output):
        return [spec for spec, _ in self.section(help_output, "Arguments:") if spec.startswith(("<", "["))]

    def subcommands(self, help_output):
        return [name for name, _ in self.section(help_output, "Commands:")
                if not name.startswith("-") and name != "help"]

    def section(self, help_output, header):
        """Parse one clap section into (name, description) rows.

        clap prints the description on the same row when it fits and on the
        following indented row otherwise; a row with only spaces is a blank
        description placeholder and must not end the section.
        """
        lines = help_output.splitlines()
        if header not in lines:
            return []
        entries = []
        for line in lines[lines.index(header) + 1:]:
            if line == "" or not line.startswith(" "):
                break
            if line.startswith("  ") and not line.startswith("   "):
                parts = line[2:].split(None, 1)
                if not parts:
                    continue
                entries.append([parts[0].rstrip(","), parts[1].strip() if len(parts) > 1 else ""])
            elif entries and line.strip() and not entries[-1][1]:
                entries[-1][1] = line.strip()
        return entries


if __name__ == "__main__":
    unittest.main()