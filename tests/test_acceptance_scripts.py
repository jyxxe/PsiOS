"""Check that every acceptance driver script runs in CI or is waived explicitly."""
import ast
import re
from pathlib import Path
import unittest

REPO = Path(__file__).resolve().parents[1]
PATTERNS = ("*_upgrade.py", "*trial*.py")
NAMED = re.compile(r"\btests/([a-z0-9_.-]+\.py)\b")
MAIN = re.compile(r'^if __name__ == "__main__":', re.MULTILINE)
SHELL = re.compile(r"\btests/[\w./-]+\.sh\b")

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
    "event_offset_generation_compatibility.py":
        "needs a same-format writer built before the next format bump after checked event "
        "offsets; later bumps migrate the checkpoint, so run it locally against a pinned writer "
        "before changing Event.Ack revision semantics",
    "native_flatpak_runtime.py":
        "needs a SHA-256 verified ext4 Flatpak fixture on a native OVMF guest; see "
        "images/native/README.txt",
    "native_footprint.py":
        "measures boot time and Core RSS on real OVMF hardware; see docs/native-disk.md",
    "native_local_inference.py":
        "needs a native amd64 OVMF guest with the offline CPU inference engine; see "
        "docs/local-inference.md",
    "oci_zstd_restore.py":
        "needs genuine format-136 binaries and Zstandard layer fixtures; see docs/core-runtime.md",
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
    """Collect acceptance drivers any workflow or workflow-run shell fixture invokes."""
    wired = set()
    commands = []
    for text in workflow_texts(root).values():
        wired.update(invoked_scripts(text, names))
        commands.extend(command_lines(text))
    for fixture in sorted(set(SHELL.findall("\n".join(commands)))):
        path = root / fixture
        if path.is_file():
            wired.update(invoked_scripts(path.read_text(encoding="utf-8", errors="replace"), names))
    return wired


def acceptance_scripts(root):
    """Name every acceptance driver: the historical patterns plus any unimported entry point."""
    tests = root / "tests"
    names = {path.name for pattern in PATTERNS for path in tests.glob(pattern)}
    names.update(name + ".py" for name in entry_points(read_sources(root)))
    return names


def read_sources(root):
    """Read every Python test-tree source, keyed by module name."""
    return {path.stem: path.read_text(encoding="utf-8", errors="replace")
            for path in sorted((root / "tests").glob("*.py"))}


def imported_modules(sources):
    """Collect the top-level modules any test-tree source imports."""
    imported = set()
    for text in sources.values():
        try:
            tree = ast.parse(text)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                imported.add(node.module.split(".")[0])
    return imported


def entry_points(sources):
    """Collect non-test, non-support scripts that run themselves and nothing imports.

    A ``test_*`` module only counts when something invokes it, so the suffix rule alone
    misses drivers with another name. Helpers stay out because another source imports them.
    """
    imported = imported_modules(sources)
    return {name for name, text in sources.items()
            if not name.startswith("test_") and name != "support"
            and name not in imported and MAIN.search(text)}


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
        # tests/debian-install.sh invokes this driver; a workflow runs that fixture.
        self.assertIn("debian-network-probe.py", self.wired)
        self.assertGreaterEqual(len(self.wired), 60, "the workflow scan stopped finding drivers")
        self.assertGreaterEqual(len(self.scripts), 100, "the script scan stopped finding drivers")
        # Neither file matches the historical suffix patterns, so only the entry-point rule
        # can see them.
        self.assertIn("native_flatpak_runtime.py", self.scripts)
        self.assertIn("event_offset_generation_compatibility.py", self.scripts)

    def test_an_imported_helper_is_not_a_driver(self):
        sources = {
            "helper": 'import dependency\nif __name__ == "__main__":\n    pass\n',
            "dependency": "VALUE = 1\n",
            "driver": 'if __name__ == "__main__":\n    pass\n',
            "test_user": "import helper\n",
        }
        self.assertEqual(entry_points(sources), {"driver"})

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
