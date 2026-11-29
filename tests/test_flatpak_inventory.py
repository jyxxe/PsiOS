"""Read live Flatpak deployments through the scoped local Task tool."""
import configparser
import json
import os
from pathlib import Path
import signal
import subprocess
import unittest

from support import Failure, Node, target


FLATPAK = Path("/usr/bin/flatpak")
TOOL = "node.flatpak_apps"
CONTEXT_TOOL = "node.flatpak_context"
FIXTURE_APPS = ("org.psios.Diagnostics", "org.psios.SystemGauge")


class FlatpakInventory(unittest.TestCase):
    def open_node(self):
        node = Node()
        self.addCleanup(node.close)
        return node, node.call("Node.Get", {})["reference"]["resource_id"]

    def issue(self, node, scope=None, tool=TOOL):
        request = dict(principal_id="local-owner", actions=[tool, "task.submit", "task.read"],
                       units=10, ttl_seconds=180)
        if scope is not None:
            request["tool_targets"] = [scope]
        return node.call("Grant.Issue", request)

    def submit(self, node, grant, query, tool=TOOL):
        prepared = node.prepare(tool, query, delegation=grant["delegation_ref"]["resource_id"])
        return node.wait(node.call("Task.Submit", prepared)["task_id"])

    def page(self, node, grant, query, tool=TOOL):
        task = self.submit(node, grant, query, tool)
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
    def test_context_observes_system_overrides_under_an_independent_grant(self):
        app = FIXTURE_APPS[0]

        def info(field):
            return subprocess.check_output([FLATPAK, "info", "--system", f"--show-{field}", app],
                                           text=True, timeout=12).strip()

        def override(*options):
            subprocess.run([FLATPAK, "override", "--system", *options, app], check=True,
                           stdout=subprocess.DEVNULL, timeout=12)

        def expected():
            actual = configparser.ConfigParser(interpolation=None, delimiters=("=",))
            actual.optionxform = str
            actual.read_string(info("permissions"))
            return {key: dict(actual[name]) if name in actual else {} for key, name in (
                ("context", "Context"), ("session_bus_policy", "Session Bus Policy"),
                ("system_bus_policy", "System Bus Policy"),
            )}

        node, scope = self.open_node()
        query = dict(reference=info("ref"), expected_commit=info("commit"))
        read_inventory = self.issue(node, scope)
        with self.assertRaises(Failure) as denied:
            self.submit(node, read_inventory, query, CONTEXT_TOOL)
        self.assertEqual(denied.exception.code, "PermissionDenied")
        grant = self.issue(node, scope, CONTEXT_TOOL)
        stale = self.submit(node, grant, dict(query, expected_commit="0" * 64), CONTEXT_TOOL)
        self.assertEqual(stale["conditions"][0]["type"], "PreconditionFailed", stale)

        override("--share=network", "--socket=wayland", "--filesystem=xdg-documents:ro",
                 "--talk-name=org.freedesktop.Notifications", "--env=PSIOS_SYNTHETIC_CONTEXT=qa-fixture")
        self.addCleanup(override, "--reset")
        reference, first = self.page(node, grant, query, CONTEXT_TOOL)
        self.assertEqual(first["permissions"], expected())
        self.assertEqual(first["permissions"]["context"]["shared"], "network;")
        self.assertEqual(first["permissions"]["context"]["filesystems"], "xdg-documents:ro;")
        self.assertEqual(first["permissions"]["session_bus_policy"]["org.freedesktop.Notifications"], "talk")
        self.assertIn("PSIOS_SYNTHETIC_CONTEXT=qa-fixture", info("permissions"))
        self.assertNotIn("qa-fixture", json.dumps(first))

        override("--unshare=network")
        _, second = self.page(node, grant, query, CONTEXT_TOOL)
        self.assertEqual(second["commit"], first["commit"])
        self.assertEqual(second["permissions"], expected())
        self.assertNotEqual(second["permissions"]["context"], first["permissions"]["context"])
        node.stop(signal.SIGKILL)
        node.start()
        self.assertEqual(node.call("Artifact.Read", {"reference": reference}), first)
        node.call("Grant.Revoke", target(grant["grant_ref"]))
        with self.assertRaises(Failure) as denied:
            self.submit(node, grant, query, CONTEXT_TOOL)
        self.assertEqual(denied.exception.code, "PermissionDenied")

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
