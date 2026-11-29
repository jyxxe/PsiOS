"""Read live Flatpak deployments through the scoped local Task tool."""
import os
from pathlib import Path
import signal
import subprocess
import unittest

from support import Failure, Node, target


FLATPAK = Path("/usr/bin/flatpak")
TOOL = "node.flatpak_apps"
FIXTURE_APPS = ("org.psios.Diagnostics", "org.psios.SystemGauge")


class FlatpakInventory(unittest.TestCase):
    def open_node(self):
        node = Node()
        self.addCleanup(node.close)
        return node, node.call("Node.Get", {})["reference"]["resource_id"]

    def issue(self, node, scope=None):
        request = dict(principal_id="local-owner", actions=[TOOL, "task.submit", "task.read"],
                       units=10, ttl_seconds=180)
        if scope is not None:
            request["tool_targets"] = [scope]
        return node.call("Grant.Issue", request)

    def submit(self, node, grant, query):
        prepared = node.prepare(TOOL, query, delegation=grant["delegation_ref"]["resource_id"])
        return node.wait(node.call("Task.Submit", prepared)["task_id"])

    def page(self, node, grant, query):
        task = self.submit(node, grant, query)
        self.assertEqual(task["lifecycle"], "Succeeded", task)
        reference, = task["result"]["artifact_refs"]
        return reference, node.call("Artifact.Read", {"reference": reference})

    @unittest.skipIf(FLATPAK.exists(), "requires a host without Flatpak")
    def test_missing_backend_has_a_dependency_error(self):
        node, scope = self.open_node()
        task = self.submit(node, self.issue(node, scope), {})
        self.assertEqual(task["lifecycle"], "Failed", task)
        self.assertEqual(task["conditions"][0]["type"], "DependencyUnavailable", task)

    @unittest.skipUnless(os.getenv("PSIOS_TEST_FLATPAK"), "requires disposable real system Flatpak deployments")
    def test_observes_installed_references_and_rejects_stale_or_foreign_cursors(self):
        def info(app, field):
            return subprocess.check_output([FLATPAK, "info", "--system", f"--show-{field}", app],
                                           text=True, timeout=12).strip()

        expected = [dict(reference=info(app, "ref"), origin=info(app, "origin"), commit=info(app, "commit"))
                    for app in FIXTURE_APPS]
        node, scope = self.open_node()
        spec = node.get("tool-" + TOOL)["resource"]["spec"]
        self.assertEqual(spec["effect_class"], "ReadOnly")
        for target_scope in (None, "profile-local"):
            with self.assertRaises(Failure) as denied:
                self.issue(node, target_scope)
            self.assertEqual(denied.exception.code, "InvalidArgument")
        with self.assertRaises(Failure) as denied:
            node.prepare(TOOL, {})
        self.assertEqual(denied.exception.code, "PermissionDenied")

        grant = self.issue(node, scope)
        other = self.issue(node, scope)
        reference, first = self.page(node, grant, {"limit": 1})
        self.assertEqual(first["scope"], "System")
        self.assertEqual(first["applications"], expected[:1])
        cursor = first["next_cursor"]
        self.assertIsNotNone(cursor)
        _, second = self.page(node, grant, {"limit": 1, "cursor": cursor})
        self.assertEqual(second["applications"], expected[1:])
        self.assertEqual(second["snapshot_digest"], first["snapshot_digest"])
        self.assertIsNone(second["next_cursor"])
        foreign = self.submit(node, other, {"limit": 1, "cursor": cursor})
        self.assertEqual(foreign["conditions"][0]["type"], "ResyncRequired", foreign)

        subprocess.run([FLATPAK, "uninstall", "--system", "--noninteractive", FIXTURE_APPS[1]],
                       check=True, stdout=subprocess.DEVNULL, timeout=20)
        stale = self.submit(node, grant, {"limit": 1, "cursor": cursor})
        self.assertEqual(stale["conditions"][0]["type"], "ResyncRequired", stale)
        _, current = self.page(node, grant, {})
        self.assertEqual(current["applications"], expected[:1])
        node.stop(signal.SIGKILL)
        node.start()
        self.assertEqual(node.call("Artifact.Read", {"reference": reference}), first)
        node.call("Grant.Revoke", target(grant["grant_ref"]))
        with self.assertRaises(Failure) as denied:
            self.page(node, grant, {})
        self.assertEqual(denied.exception.code, "PermissionDenied")
