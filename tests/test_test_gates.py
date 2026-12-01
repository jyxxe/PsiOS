"""Check that every skipped acceptance test is either wired into CI or waived explicitly."""
import re
from pathlib import Path
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[1]
QUOTED = r"['\"]"
GATE = re.compile(r'skipUnless\(\s*os\.(?:getenv|environ\.get)\(\s*' + QUOTED +
                  r'([A-Z][A-Z0-9_]*)' + QUOTED)
ALIAS = re.compile(r'^\s*([A-Z][A-Z0-9_]{2,})\s*=\s*os\.(?:getenv|environ\.get)'
                   r'\(\s*' + QUOTED + r'([A-Z][A-Z0-9_]*)' + QUOTED, re.MULTILINE)
ALIAS_GATE = re.compile(r'skipUnless\(\s*([A-Z][A-Z0-9_]{2,})\s*[,)]')
ASSIGNED_AT_START = re.compile(r'([A-Z][A-Z0-9_]{3,})\s*[:=]')
# Scan shell text left to right, consuming quoted strings and escapes before
# looking for an assignment. This is a line-level scan, not a shell parser.
SHELL_ASSIGNMENT = re.compile(
    r"\\.|'[^']*'|\"(?:\\.|[^\"\\])*\"|(?<!\S)#.*|(?<!\S)([A-Z][A-Z0-9_]{3,})="
)

# Gates that deliberately never run in the workflows. Every entry must explain
# why, and how the test is meant to run instead.
WAIVED = {
    "PSIOS_TEST_SHELL_REAL_IDLE":
        "waits five real minutes for the idle deadline; run it locally before a Shell session change",
    "PSIOS_TEST_PREVIOUS_PROBE_BIN_DIR":
        "needs a format-70 daemon built outside this repository workflow",
    "PSIOS_USER_XATTR_PREVIOUS_BIN_DIR":
        "needs pinned format-136 binaries that are not archived here",
    "PSIOS_UPLOAD_RELEASE_PREVIOUS_BIN_DIR":
        "needs a format-142 Core that is not archived here",
    "PSIOS_UPLOAD_WINDOW_PREVIOUS_BIN_DIR":
        "needs a format-134 Core that is not archived here",
    "PSIOS_MCP_NODE_PREVIOUS_BIN_DIR":
        "needs pinned format-137 binaries that are not archived here",
    "PSIOS_ENTRY_RETIREMENT_PRIOR_BIN_DIR":
        "needs genuine format-112 binaries that are not archived here",
    "PSIOS_VOLUME_MKDIR_PRIOR_BIN_DIR":
        "needs genuine format-119 binaries that are not archived here",
}


def gates_in_text(text):
    """Collect direct and same-file module-level alias gates from one test file."""
    names = set(GATE.findall(text))
    aliases = dict(ALIAS.findall(text))
    names.update(aliases[alias] for alias in ALIAS_GATE.findall(text)
                 if alias in aliases)
    return names


def unassigned_gates(gates, wired, waived):
    """Return gates that neither a workflow assigns nor WAIVED explains."""
    return sorted(name for name in gates if name not in wired and name not in waived)


def guarded_gates():
    """Map each gate variable to the test files that skip on it."""
    gates = {}
    for path in sorted((REPO / "tests").glob("test_*.py")):
        text = path.read_text(encoding="utf-8", errors="replace")
        for name in gates_in_text(text):
            gates.setdefault(name, set()).add(path.name)
    return gates


def assigned_in_text(text):
    """Collect variable names a workflow assigns, ignoring comment text."""
    names = set()
    for line in text.splitlines():
        body = line.strip()
        match = ASSIGNED_AT_START.match(body)
        if match:
            names.add(match.group(1))
        names.update(name for name in SHELL_ASSIGNMENT.findall(body) if name)
    return names


def wired_gates(repo=REPO):
    """Collect variable names assigned by any GitHub workflow."""
    names = set()
    for path in sorted((repo / ".github" / "workflows").glob("*")):
        if path.suffix not in {".yml", ".yaml"} or not path.is_file():
            continue
        source = path.read_text(encoding="utf-8", errors="replace")
        names.update(assigned_in_text(source))
        # Some workflow steps enter an isolated namespace through a local
        # fixture script; count assignments in those invoked scripts too.
        commands = "\n".join(line.split("#", 1)[0] for line in source.splitlines())
        for script in set(re.findall(r"\btests/[\w./-]+\.sh\b", commands)):
            fixture = repo / script
            if fixture.is_file():
                names.update(assigned_in_text(fixture.read_text(encoding="utf-8", errors="replace")))
    return names


class TestGateTest(unittest.TestCase):
    def setUp(self):
        self.gates = guarded_gates()
        self.wired = wired_gates()

    def test_workflow_scan_accepts_both_yaml_suffixes(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            workflows = repo / ".github/workflows"
            workflows.mkdir(parents=True)
            (repo / "tests").mkdir()
            (repo / "tests/fixture.sh").write_text("PSIOS_TEST_SCRIPT=1 run-fixture\n", encoding="utf-8")
            (workflows / "first.yml").write_text("run: PSIOS_TEST_SHORT=1 run-fixture\n", encoding="utf-8")
            (workflows / "second.yaml").write_text(
                "run: PSIOS_TEST_LONG=1 bash tests/fixture.sh\n", encoding="utf-8"
            )
            (workflows / "notes.txt").write_text("PSIOS_TEST_IGNORED=1\n", encoding="utf-8")
            self.assertEqual(wired_gates(repo), {"PSIOS_TEST_SHORT", "PSIOS_TEST_LONG", "PSIOS_TEST_SCRIPT"})

    def test_the_scan_finds_the_gate_pattern(self):
        self.assertIn("PSIOS_TEST_SHELL_BROWSER", self.gates)
        self.assertGreaterEqual(len(self.gates), 40, "the gate scan stopped finding known tests")

    def test_alias_gates_are_scanned(self):
        source = 'PRIOR = os.getenv("PSIOS_TEST_ALIASED")\n' \
                 '@unittest.skipUnless(PRIOR, "needs a fixture")\n'
        self.assertIn("PSIOS_TEST_ALIASED", gates_in_text(source))
        self.assertIn("PSIOS_VOLUME_MKDIR_PRIOR_BIN_DIR", self.gates)

    def test_single_quoted_gates_are_scanned(self):
        source = "skipUnless(" + "os.getenv('PSIOS_TEST_SINGLE')" + ")"
        self.assertIn("PSIOS_TEST_SINGLE", gates_in_text(source))
        alias = "PRIOR = os.environ.get('PSIOS_TEST_SINGLE_ALIAS')\n" \
                "@unittest.skipUnless(PRIOR)\n"
        self.assertIn("PSIOS_TEST_SINGLE_ALIAS", gates_in_text(alias))

    def test_a_comment_does_not_wire_a_gate(self):
        self.assertEqual(assigned_in_text("# PSIOS_TEST_COMMENTED: 1\n"), set())
        self.assertEqual(assigned_in_text("PSIOS_TEST_COMMENTED: 1\n"), {"PSIOS_TEST_COMMENTED"})
        self.assertIn("PSIOS_TEST_INLINE", assigned_in_text("PSIOS_TEST_INLINE=1 python3 -m unittest\n"))

    def test_quoted_command_arguments_do_not_wire_a_gate(self):
        gates = {"PSIOS_TEST_FUTURE": {"test_example.py"}}
        for quote in ('"', "'"):
            with self.subTest(quote=quote):
                command = f'run: printf "%s\\n" {quote}example PSIOS_TEST_FUTURE=1{quote}'
                wired = assigned_in_text(command)
                self.assertEqual(unassigned_gates(gates, wired, {}), ["PSIOS_TEST_FUTURE"])

    def test_assignments_with_quoted_values_still_wire_gates(self):
        source = (
            "  PSIOS_TEST_YAML: '1'\n"
            'run: PSIOS_TEST_PATH="value # inside" PSIOS_TEST_NEXT=1 python3 -m unittest\n'
            "export PSIOS_TEST_SCRIPT='path with spaces'\n"
        )
        self.assertEqual(assigned_in_text(source), {
            "PSIOS_TEST_YAML", "PSIOS_TEST_PATH", "PSIOS_TEST_NEXT", "PSIOS_TEST_SCRIPT",
        })

    def test_an_unassigned_alias_gate_is_reported(self):
        gates = {"PSIOS_TEST_ALIASED": {"test_example.py"}}
        self.assertEqual(unassigned_gates(gates, set(), {}), ["PSIOS_TEST_ALIASED"])
        self.assertEqual(unassigned_gates(gates, {"PSIOS_TEST_ALIASED"}, {}), [])
        self.assertEqual(unassigned_gates(gates, set(), {"PSIOS_TEST_ALIASED": "reason"}), [])

    def test_every_gate_runs_in_ci_or_is_waived_with_a_reason(self):
        missing = unassigned_gates(self.gates, self.wired, WAIVED)
        self.assertEqual(missing, [], "add the gate to a workflow or to WAIVED with a reason: "
                         + ", ".join(f"{name} ({', '.join(sorted(self.gates[name]))})" for name in missing))
        without_reason = sorted(name for name, reason in WAIVED.items() if not reason.strip())
        self.assertEqual(without_reason, [], "every waived gate needs a reason")

    def test_waivers_do_not_hide_gates_that_already_run_in_ci(self):
        stale = sorted(name for name in WAIVED if name in self.wired)
        self.assertEqual(stale, [], "drop these from WAIVED because a workflow now sets them: " + ", ".join(stale))

    def test_waivers_reference_real_tests(self):
        unknown = sorted(name for name in WAIVED if name not in self.gates)
        self.assertEqual(unknown, [], "WAIVED names a gate no test uses: " + ", ".join(unknown))


if __name__ == "__main__":
    unittest.main()
