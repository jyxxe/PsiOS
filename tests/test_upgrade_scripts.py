"""Check that every real-format upgrade script runs in CI or is waived explicitly."""
import re
from pathlib import Path
import unittest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = re.compile(r"\btests/([a-z0-9_]+_upgrade\.py)\b")

# Upgrade scripts that no workflow invokes. Every entry must say which old
# formats it needs and how it is meant to run instead.
WAIVED = {
    "agent_assigned_work_upgrade.py":
        "needs a genuine format-87 Core; run it locally before changing assignment upgrades",
    "agent_work_item_upgrade.py":
        "needs a genuine format-81 Core; run it locally before changing Agent evidence upgrades",
    "cluster_join_upgrade.py":
        "needs genuine format-156 and format-157 Cores; run it locally before changing join upgrades",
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


def invoked_scripts(text):
    """Collect upgrade scripts a workflow runs, ignoring comment text."""
    names = set()
    for line in text.splitlines():
        names.update(SCRIPT.findall(line.split("#", 1)[0]))
    return names


def wired_scripts(root):
    """Collect upgrade scripts any workflow invokes."""
    names = set()
    for text in workflow_texts(root).values():
        names.update(invoked_scripts(text))
    return names


def upgrade_scripts(root):
    """Collect the upgrade acceptance scripts that exist in the repository."""
    return {path.name for path in (root / "tests").glob("*_upgrade.py")}


def unwired(scripts, wired, waived):
    """Return scripts that neither a workflow runs nor WAIVED explains."""
    return sorted(name for name in scripts if name not in wired and name not in waived)


class TestUpgradeScriptWiring(unittest.TestCase):
    def setUp(self):
        self.scripts = upgrade_scripts(REPO)
        self.wired = wired_scripts(REPO)

    def test_the_scan_finds_both_sides(self):
        self.assertIn("native_upgrade.py", self.wired)
        self.assertGreaterEqual(len(self.wired), 60, "the workflow scan stopped finding upgrades")
        self.assertGreaterEqual(len(self.scripts), 70, "the script scan stopped finding upgrades")

    def test_a_commented_command_does_not_wire_a_script(self):
        self.assertEqual(invoked_scripts("# python3 tests/commented_upgrade.py\n"), set())
        self.assertEqual(
            invoked_scripts("  python3 tests/live_upgrade.py --previous-bin x\n"),
            {"live_upgrade.py"})

    def test_an_unwired_script_is_reported(self):
        scripts = {"example_upgrade.py"}
        self.assertEqual(unwired(scripts, set(), {}), ["example_upgrade.py"])
        self.assertEqual(unwired(scripts, {"example_upgrade.py"}, {}), [])
        self.assertEqual(unwired(scripts, set(), {"example_upgrade.py": "reason"}), [])

    def test_every_upgrade_script_runs_in_ci_or_is_waived_with_a_reason(self):
        missing = unwired(self.scripts, self.wired, WAIVED)
        self.assertEqual(missing, [], "add the script to a workflow or to WAIVED with a reason: "
                         + ", ".join(missing))
        without_reason = sorted(name for name, reason in WAIVED.items() if not reason.strip())
        self.assertEqual(without_reason, [], "every waived upgrade script needs a reason")

    def test_waivers_do_not_hide_scripts_that_already_run_in_ci(self):
        stale = sorted(name for name in WAIVED if name in self.wired)
        self.assertEqual(stale, [], "drop these from WAIVED because a workflow now runs them: "
                         + ", ".join(stale))

    def test_waivers_reference_real_scripts(self):
        unknown = sorted(name for name in WAIVED if name not in self.scripts)
        self.assertEqual(unknown, [], "WAIVED names a missing upgrade script: " + ", ".join(unknown))

    def test_workflows_do_not_call_missing_scripts(self):
        dangling = sorted(name for name in self.wired if name not in self.scripts)
        self.assertEqual(dangling, [], "a workflow calls a missing upgrade script: "
                         + ", ".join(dangling))


if __name__ == "__main__":
    unittest.main()
