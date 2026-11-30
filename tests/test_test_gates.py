"""Check that every skipped acceptance test is either wired into CI or waived explicitly."""
import re
from pathlib import Path
import unittest

REPO = Path(__file__).resolve().parents[1]
STARTUP = "PSIOS_TEST_"
GATE = re.compile(r'skipUnless\(\s*os\.(?:getenv|environ\.get)\(\s*"([A-Z][A-Z0-9_]*)"')
ASSIGNED = re.compile(r'\b([A-Z][A-Z0-9_]{3,})\s*[:=]')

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
}


def guarded_gates():
    """Map each gate variable to the test files that skip on it."""
    gates = {}
    for path in sorted((REPO / "tests").glob("test_*.py")):
        for name in GATE.findall(path.read_text(encoding="utf-8", errors="replace")):
            gates.setdefault(name, set()).add(path.name)
    return gates


def wired_gates():
    """Collect variable names assigned by any GitHub workflow."""
    names = set()
    for path in sorted((REPO / ".github" / "workflows").glob("*.yml")):
        source = path.read_text(encoding="utf-8", errors="replace")
        names.update(ASSIGNED.findall(source))
        # Some workflow steps enter an isolated namespace through a local
        # fixture script; count the gates assigned by those invoked scripts.
        for script in set(re.findall(r"\btests/[\w./-]+\.sh\b", source)):
            fixture = REPO / script
            if fixture.is_file():
                names.update(ASSIGNED.findall(fixture.read_text(encoding="utf-8", errors="replace")))
    return names


class TestGateTest(unittest.TestCase):
    def setUp(self):
        self.gates = guarded_gates()
        self.wired = wired_gates()

    def test_the_scan_finds_the_gate_pattern(self):
        self.assertIn("PSIOS_TEST_SHELL_BROWSER", self.gates)
        self.assertGreaterEqual(len(self.gates), 40, "the gate scan stopped finding known tests")

    def test_every_gate_runs_in_ci_or_is_waived_with_a_reason(self):
        missing = sorted(name for name in self.gates
                         if name not in self.wired and name not in WAIVED)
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
