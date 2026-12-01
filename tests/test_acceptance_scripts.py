"""Check that every acceptance driver script runs in CI or is waived explicitly."""
import re
from pathlib import Path
import unittest

REPO = Path(__file__).resolve().parents[1]
PATTERNS = ("*_upgrade.py", "*trial*.py")
NAMED = re.compile(r"\btests/([a-z0-9_.-]+\.py)\b")

# Acceptance drivers that no workflow invokes. Every entry must say what it
# needs and how it is meant to run instead.
WAIVED = {
    "agent_assigned_work_upgrade.py":
        "needs a genuine format-87 Core; run it locally before changing assignment upgrades",
    "agent_work_item_upgrade.py":
        "needs a genuine format-81 Core; run it locally before changing Agent evidence upgrades",
    "cluster_join_upgrade.py":
        "needs genuine format-156 and format-157 Cores; run it locally before changing join upgrades",
    "network_manager_trial.py":
        "drives the ignored real NetworkManager checkpoint test; run it under sudo unshare "
        "before changing checkpoint behavior",
    "oci_direct_clone_rebind_upgrade.py":
        "needs genuine format-114/115 binaries; run it locally before the typed clone proof cutover",
    "project_maintenance_upgrade.py":
        "needs a genuine format-80 Core; run it locally before changing WorkItem abandonment",
    "project_milestone_upgrade.py":
        "needs a genuine format-82 Core; run it locally before changing milestone acceptance",
    "project_upgrade.py":
        "needs a genuine format-79 Core; run it locally before changing Task evidence upgrades",
    "result_eviction_batch_upgrade.py":
        "needs a genuine format-85 Core; run it locally before changing eviction batches",
    "result_eviction_candidates_upgrade.py":
        "needs a genuine format-86 Core; run it locally before discovery upgrades",
    "work_item_hierarchy_upgrade.py":
        "needs a genuine format-84 Core; run it locally before changing hierarchy upgrades",
    "work_item_workflow_upgrade.py":
        "needs a genuine format-83 Core; run it locally before changing Workflow review upgrades",
}


def workflow_texts(root):
    """Read every GitHub workflow, keyed by file name."""
    return {path.name: path.read_text(encoding="utf-8", errors="replace")
            for path in sorted((root / ".github" / "workflows").glob("*.yml"))}


def command_lines(text):
    """Strip YAML comments so a disabled command cannot count as wiring."""
    return [line.split("#", 1)[0] for line in text.splitlines()]


def invoked_scripts(text, names):
    """Collect the given acceptance drivers a workflow text names as a command."""
    lines = command_lines(text)
    return {name for name in names
            if any(re.search(r"(?<![\w.-])" + re.escape(name) + r"(?![\w.-])", line)
                   for line in lines)}


def wired_scripts(root, names):
    """Collect acceptance drivers any workflow invokes."""
    wired = set()
    for text in workflow_texts(root).values():
        wired.update(invoked_scripts(text, names))
    return wired


def acceptance_scripts(root):
    """Collect the acceptance driver scripts that exist in the repository."""
    names = set()
    for pattern in PATTERNS:
        names.update(path.name for path in (root / "tests").glob(pattern))
    return names


def unwired(scripts, wired, waived):
    """Return scripts that neither a workflow runs nor WAIVED explains."""
    return sorted(name for name in scripts if name not in wired and name not in waived)


class TestAcceptanceScriptWiring(unittest.TestCase):
    def setUp(self):
        self.scripts = acceptance_scripts(REPO)
        self.wired = wired_scripts(REPO, self.scripts)

    def test_the_scan_finds_both_sides(self):
        self.assertIn("native_upgrade.py", self.wired)
        self.assertIn("network_trial_abort.py", self.wired)
        self.assertGreaterEqual(len(self.wired), 60, "the workflow scan stopped finding drivers")
        self.assertGreaterEqual(len(self.scripts), 75, "the script scan stopped finding drivers")

    def test_a_commented_command_does_not_wire_a_script(self):
        names = {"example_upgrade.py", "example_trial.py"}
        self.assertEqual(invoked_scripts("# python3 tests/example_upgrade.py\n", names), set())
        self.assertEqual(
            invoked_scripts("  python3 tests/example_upgrade.py --previous-bin x\n", names),
            {"example_upgrade.py"})
        self.assertEqual(invoked_scripts("  sudo python3 tests/example_trial.py\n", names),
                         {"example_trial.py"})

    def test_an_unwired_script_is_reported(self):
        scripts = {"example_upgrade.py"}
        self.assertEqual(unwired(scripts, set(), {}), ["example_upgrade.py"])
        self.assertEqual(unwired(scripts, {"example_upgrade.py"}, {}), [])
        self.assertEqual(unwired(scripts, set(), {"example_upgrade.py": "reason"}), [])

    def test_every_acceptance_script_runs_in_ci_or_is_waived_with_a_reason(self):
        missing = unwired(self.scripts, self.wired, WAIVED)
        self.assertEqual(missing, [], "add the script to a workflow or to WAIVED with a reason: "
                         + ", ".join(missing))
        without_reason = sorted(name for name, reason in WAIVED.items() if not reason.strip())
        self.assertEqual(without_reason, [], "every waived acceptance script needs a reason")

    def test_waivers_do_not_hide_scripts_that_already_run_in_ci(self):
        stale = sorted(name for name in WAIVED if name in self.wired)
        self.assertEqual(stale, [], "drop these from WAIVED because a workflow now runs them: "
                         + ", ".join(stale))

    def test_waivers_reference_real_scripts(self):
        unknown = sorted(name for name in WAIVED if name not in self.scripts)
        self.assertEqual(unknown, [], "WAIVED names a missing acceptance script: " + ", ".join(unknown))

    def test_workflows_do_not_call_missing_scripts(self):
        named = set()
        for text in workflow_texts(REPO).values():
            for line in command_lines(text):
                named.update(NAMED.findall(line))
        dangling = sorted(name for name in named if not (REPO / "tests" / name).is_file())
        self.assertEqual(dangling, [], "a workflow calls a missing script: " + ", ".join(dangling))


if __name__ == "__main__":
    unittest.main()
