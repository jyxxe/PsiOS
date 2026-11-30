"""Read live Flatpak deployments through the scoped local Task tool."""
import configparser
import json
import os
from pathlib import Path
import signal
import subprocess
import unittest

from support import Failure, Node, key, target
from test_mcp_modern_stdio import PROFILE as MODERN, params, request
from test_mcp_stdio import PROFILE as LEGACY, Wire
from test_mcp_tasks import McpTaskFixture


FLATPAK = Path("/usr/bin/flatpak")
TOOL = "node.flatpak_apps"
CONTEXT_TOOL = "node.flatpak_context"
RUNTIME_TOOL = "node.flatpak_runtime"
FIXTURE_APPS = ("org.psios.Diagnostics", "org.psios.SystemGauge")


def installed_apps():
    def info(app, field):
        return subprocess.check_output([FLATPAK, "info", "--system", f"--show-{field}", app],
                                       text=True, timeout=12).strip()

    return [dict(reference=info(app, "ref"), origin=info(app, "origin"), commit=info(app, "commit"))
            for app in FIXTURE_APPS]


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
        expected = installed_apps()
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
        self.addCleanup(subprocess.run, [FLATPAK, "install", "--system", "--noninteractive", "--no-related",
                                       expected[1]["origin"], FIXTURE_APPS[1]],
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

    @unittest.skipUnless(os.getenv("PSIOS_TEST_FLATPAK"), "requires disposable real system Flatpak deployments")
    def test_runtime_pins_the_installed_dependency_and_denies_a_missing_runtime(self):
        application = installed_apps()[0]

        def info(reference, field):
            return subprocess.check_output([FLATPAK, "info", "--system", f"--show-{field}", "--", reference],
                                           text=True, timeout=12).strip()

        runtime = info(application["reference"], "runtime")
        runtime_ref = runtime if runtime.startswith("runtime/") else "runtime/" + runtime
        runtime_commit = info(runtime_ref, "commit")
        runtime_origin = info(runtime_ref, "origin")
        self.assertRegex(runtime_commit, r"^[0-9a-f]{64}$")
        node, scope = self.open_node()
        query = dict(reference=application["reference"], expected_commit=application["commit"])
        with self.assertRaises(Failure) as denied:
            self.issue(node, tool=RUNTIME_TOOL)
        self.assertEqual(denied.exception.code, "InvalidArgument")
        context = self.issue(node, scope, CONTEXT_TOOL)
        with self.assertRaises(Failure) as denied:
            self.submit(node, context, query, RUNTIME_TOOL)
        self.assertEqual(denied.exception.code, "PermissionDenied")
        grant = self.issue(node, scope, RUNTIME_TOOL)
        stale = self.submit(node, grant, dict(query, expected_commit="0" * 64), RUNTIME_TOOL)
        self.assertEqual(stale["conditions"][0]["type"], "PreconditionFailed", stale)
        reference, report = self.page(node, grant, query, RUNTIME_TOOL)
        self.assertEqual(report["scope"], "System")
        self.assertEqual(report["application"], {key: application[key] for key in ("reference", "commit")})
        self.assertEqual(report["runtime"], dict(reference=runtime_ref, commit=runtime_commit))
        node.stop(signal.SIGKILL)
        node.start()
        self.assertEqual(node.call("Artifact.Read", {"reference": reference}), report)

        subprocess.run([FLATPAK, "uninstall", "--system", "--noninteractive", "--force-remove", runtime_ref],
                       check=True, stdout=subprocess.DEVNULL, timeout=20)
        self.addCleanup(subprocess.run, [FLATPAK, "install", "--system", "--noninteractive", "--no-related",
                                       runtime_origin, runtime_ref], check=True, stdout=subprocess.DEVNULL, timeout=20)
        absent = self.submit(node, grant, query, RUNTIME_TOOL)
        self.assertEqual(absent["lifecycle"], "Failed", absent)
        self.assertEqual(absent["conditions"][0]["type"], "DependencyUnavailable", absent)
        _, permissions = self.page(node, context, query, CONTEXT_TOOL)
        self.assertEqual(permissions["commit"], application["commit"])
        node.call("Grant.Revoke", target(grant["grant_ref"]))
        with self.assertRaises(Failure) as denied:
            self.submit(node, grant, query, RUNTIME_TOOL)
        self.assertEqual(denied.exception.code, "PermissionDenied")


    @unittest.skipUnless(os.getenv("PSIOS_TEST_FLATPAK"), "requires disposable real system Flatpak deployments")
    def test_cli_runtime_returns_a_verified_task_and_recovers_the_same_key(self):
        node, scope = self.open_node()
        runtime_grant = self.issue(node, scope, RUNTIME_TOOL)
        context_grant = self.issue(node, scope, CONTEXT_TOOL)
        app = installed_apps()[0]
        reported = subprocess.check_output(
            [FLATPAK, "info", "--system", "--show-runtime", app["reference"]], text=True, timeout=12).strip()
        reference = reported if reported.startswith("runtime/") else "runtime/" + reported
        commit = subprocess.check_output(
            [FLATPAK, "info", "--system", "--show-commit", reference], text=True, timeout=12).strip()
        options = [node.binaries / "psiosctl", "--socket", node.socket,
                   "--token-file", node.witness / "owner.token", "flatpak-runtime", app["reference"]]

        def delegation(grant):
            return grant["delegation_ref"]["resource_id"]

        def denied(code, expected, grant, key=None):
            command = [*options, expected, "--delegation", delegation(grant)]
            if key is not None:
                command.extend(["--key", key])
            result = subprocess.run(command, capture_output=True, text=True, timeout=15)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout, "")
            self.assertIn(code, result.stderr)

        denied("PermissionDenied", app["commit"], context_grant)
        denied("PreconditionFailed", "0" * 64, runtime_grant)
        command = [*options, app["commit"], "--delegation", delegation(runtime_grant), "--key", "flatpak-cli-runtime"]
        receipt = json.loads(subprocess.check_output(command, timeout=15))
        self.assertEqual(receipt["observation"]["runtime"], dict(reference=reference, commit=commit))
        self.assertEqual(receipt["observation"]["application"], dict(reference=app["reference"], commit=app["commit"]))
        self.assertEqual(receipt["observation"], node.call("Artifact.Read", {"reference": receipt["artifact"]}))
        task = node.call("Task.Get", {"id": receipt["task_id"]})
        self.assertEqual(task["result"]["artifact_refs"], [receipt["artifact"]])
        node.stop(signal.SIGKILL)
        node.start()
        self.assertEqual(json.loads(subprocess.check_output(command, timeout=15)), receipt)
        node.call("Grant.Revoke", target(runtime_grant["grant_ref"]))
        denied("PermissionDenied", app["commit"], runtime_grant, key="flatpak-cli-runtime")


@unittest.skipUnless(os.getenv("PSIOS_TEST_FLATPAK"), "requires disposable real system Flatpak deployments")
class FlatpakMcp(McpTaskFixture, unittest.TestCase):
    def test_runtime_binding_stays_exact_in_both_protocols_and_durable_task_recovery(self):
        application, other = installed_apps()
        grant = self.grant([self.node_id], units=4, tools=[RUNTIME_TOOL])
        context = self.grant([self.node_id], tools=[CONTEXT_TOOL])

        def flags(deployment):
            return ("--flatpak-runtime", deployment["reference"] + "@" + deployment["commit"])

        def legacy(delegation):
            wire = Wire([*self.adapter_command(delegation), "--protocol", LEGACY, *flags(application)])
            self.addCleanup(wire.close)
            wire.initialize()
            return wire

        denied = legacy(context)
        self.assertEqual(denied.request("tools/list")["result"]["tools"], [])
        self.assertEqual(denied.invoke(RUNTIME_TOOL)["structuredContent"], {"code": "PermissionDenied"})
        reader = legacy(grant)
        [descriptor] = reader.request("tools/list")["result"]["tools"]
        self.assertEqual(descriptor["name"], RUNTIME_TOOL)
        self.assertEqual(descriptor["inputSchema"], {"type": "object", "additionalProperties": False})
        invalid = reader.request("tools/call", {"name": RUNTIME_TOOL, "arguments": {"reference": other["reference"]}})
        self.assertEqual(invalid["result"]["structuredContent"], {"code": "InvalidArgument"})
        self.assertEqual(self.tasks(), [])
        delivered = self.check_receipt(reader.invoke(RUNTIME_TOOL), RUNTIME_TOOL, grant)["result"]
        self.assertEqual(delivered["application"], {key: application[key] for key in ("reference", "commit")})
        expected_runtime = subprocess.check_output(
            [FLATPAK, "info", "--system", "--show-commit", "--", delivered["runtime"]["reference"]],
            text=True, timeout=12).strip()
        self.assertEqual(delivered["runtime"]["commit"], expected_runtime)

        fields = {"name": RUNTIME_TOOL}
        invocation = key()
        wire = self.task_wire(grant, extra=flags(application))
        handle = self.task_call(wire, "tools/call", fields, invocation=invocation)["result"]["taskId"]
        settled = self.wait_status(wire, handle)
        result = self.check_receipt(settled["result"], RUNTIME_TOOL, grant)["result"]
        self.assertEqual(result["runtime"], delivered["runtime"])
        for replacement in (other, dict(application, commit="0" * 64)):
            differently_bound = self.task_wire(grant, extra=flags(replacement))
            self.assertEqual(self.task_call(differently_bound, "tasks/get", {"taskId": handle})["error"]["code"], -32602)
        wire.close()
        self.node.stop(signal.SIGKILL)
        self.node.start()
        resumed = self.task_wire(grant, extra=flags(application))
        self.assertEqual(self.task_call(resumed, "tools/call", fields, invocation=invocation)["result"]["taskId"], handle)
        self.assertEqual(self.wait_status(resumed, handle), settled)
        self.assertEqual(len(self.tasks()), 2)
        self.node.call("Grant.Revoke", target(grant["grant_ref"]))
        self.assertEqual(self.task_call(resumed, "tools/list")["result"]["tools"], [])
        self.assertEqual(self.task_call(resumed, "tasks/get", {"taskId": handle})["error"]["code"], -32602)

    def assert_protocol(self, protocol, expected):
        grant = self.grant([self.node_id], units=4, tools=[TOOL])
        other = self.grant([self.node_id], tools=["node.pressure"])

        def open_wire(delegation):
            wire = Wire([*self.adapter_command(delegation), "--protocol", protocol, "--tool", TOOL])
            self.addCleanup(wire.close)
            if protocol == LEGACY:
                wire.initialize()
            return wire

        def invoke(wire, method, fields):
            if protocol == LEGACY:
                return wire.request(method, fields)["result"]
            wire.id += 1
            return request(wire, wire.id, method, params(fields))["result"]

        def call(wire, arguments):
            return invoke(wire, "tools/call", {"name": TOOL, "arguments": arguments})

        client = open_wire(grant)
        restricted = open_wire(other)
        before = self.tasks()
        self.assertEqual(invoke(restricted, "tools/list", {})["tools"], [])
        self.assertEqual(call(restricted, {})["structuredContent"], {"code": "PermissionDenied"})
        [descriptor] = invoke(client, "tools/list", {})["tools"]
        self.assertEqual(descriptor["name"], TOOL)
        self.assertTrue(descriptor["annotations"]["readOnlyHint"])
        self.assertEqual(set(descriptor["inputSchema"]["properties"]), {"limit", "cursor"})
        self.assertEqual(call(client, {"installation": "user"})["structuredContent"], {"code": "InvalidArgument"})
        self.assertEqual(self.tasks(), before)

        first = self.check_receipt(call(client, {"limit": 1}), TOOL, grant)["result"]
        self.assertEqual(first["applications"], expected[:1])
        self.assertIsNotNone(first["next_cursor"])
        second = self.check_receipt(call(client, {"limit": 1, "cursor": first["next_cursor"]}), TOOL, grant)["result"]
        self.assertEqual(second["applications"], expected[1:])
        self.assertIsNone(second["next_cursor"])
        self.assertEqual(second["snapshot_digest"], first["snapshot_digest"])

        self.node.call("Grant.Revoke", target(grant["grant_ref"]))
        self.assertEqual(invoke(client, "tools/list", {})["tools"], [])
        self.assertEqual(call(client, {})["structuredContent"], {"code": "PermissionDenied"})

    def test_both_stdio_versions_use_the_exact_node_grant_and_native_result(self):
        expected = installed_apps()
        for protocol in (LEGACY, MODERN):
            with self.subTest(protocol=protocol):
                self.assert_protocol(protocol, expected)

    def test_modern_task_continues_the_same_page_after_core_restart(self):
        expected = installed_apps()
        grant = self.grant([self.node_id], units=4, tools=[TOOL])
        flags = ("--tool", TOOL)
        before = self.task_wire(grant, extra=flags)
        first = self.task_call(before, "tools/call", {"name": TOOL, "arguments": {"limit": 1}})["result"]
        first_page = self.check_receipt(first, TOOL, grant)["result"]
        self.assertEqual(first_page["applications"], expected[:1])
        self.assertIsNotNone(first_page["next_cursor"])

        arguments = {"name": TOOL, "arguments": {"limit": 1, "cursor": first_page["next_cursor"]}}
        invocation = key()
        handle = self.task_call(before, "tools/call", arguments, invocation=invocation)["result"]["taskId"]
        settled = self.wait_status(before, handle)
        next_page = self.check_receipt(settled["result"], TOOL, grant)["result"]
        self.assertEqual(next_page["applications"], expected[1:])
        self.assertEqual(next_page["snapshot_digest"], first_page["snapshot_digest"])
        before.close()
        self.node.stop(signal.SIGKILL)
        self.node.start()

        resumed = self.task_wire(grant, extra=flags)
        again = self.task_call(resumed, "tools/call", arguments, invocation=invocation)["result"]["taskId"]
        self.assertEqual(again, handle)
        self.assertEqual(self.wait_status(resumed, handle), settled)
        self.assertEqual(len(self.tasks()), 2)
        self.node.call("Grant.Revoke", target(grant["grant_ref"]))
        self.assertEqual(self.task_call(resumed, "tasks/get", {"taskId": handle})["error"]["code"], -32602)

    def test_context_binding_rejects_argument_overrides_and_fences_other_revisions(self):
        app, other = installed_apps()
        grant = self.grant([self.node_id], units=8, tools=[CONTEXT_TOOL])
        inventory = self.grant([self.node_id], tools=[TOOL])
        override = [FLATPAK, "override", "--system"]
        subprocess.run([*override, "--socket=wayland", "--filesystem=xdg-documents:ro",
                        "--talk-name=org.freedesktop.Notifications", "--env=PSIOS_SYNTHETIC_CONTEXT=hidden-qa",
                        FIXTURE_APPS[0]], check=True, timeout=12)
        self.addCleanup(subprocess.run, [*override, "--reset", FIXTURE_APPS[0]], check=True, timeout=12)

        def flags(deployment):
            return ("--flatpak-context", deployment["reference"] + "@" + deployment["commit"])

        def legacy(delegation):
            client = Wire([*self.adapter_command(delegation), "--protocol", LEGACY, *flags(app)])
            self.addCleanup(client.close)
            client.initialize()
            return client

        unprivileged = legacy(inventory)
        self.assertEqual(unprivileged.request("tools/list")["result"]["tools"], [])
        self.assertEqual(unprivileged.invoke(CONTEXT_TOOL)["structuredContent"], {"code": "PermissionDenied"})
        reader = legacy(grant)
        [listed] = reader.request("tools/list")["result"]["tools"]
        self.assertEqual(listed["name"], CONTEXT_TOOL)
        self.assertEqual(listed["inputSchema"], {"type": "object", "additionalProperties": False})
        self.assertTrue(listed["annotations"]["readOnlyHint"])
        invalid = reader.request("tools/call", {"name": CONTEXT_TOOL, "arguments": {"reference": other["reference"]}})
        self.assertEqual(invalid["result"]["structuredContent"], {"code": "InvalidArgument"})
        self.assertEqual(self.tasks(), [])
        delivered = self.check_receipt(reader.invoke(CONTEXT_TOOL), CONTEXT_TOOL, grant)["result"]
        self.assertEqual((delivered["reference"], delivered["commit"]), (app["reference"], app["commit"]))
        permissions = delivered["permissions"]
        self.assertIn("wayland;", permissions["context"]["sockets"])
        self.assertIn("xdg-documents:ro;", permissions["context"]["filesystems"])
        self.assertEqual(permissions["session_bus_policy"]["org.freedesktop.Notifications"], "talk")
        self.assertNotIn("hidden-qa", json.dumps(delivered))

        fields = {"name": CONTEXT_TOOL}
        invocation = key()
        wire = self.task_wire(grant, extra=flags(app))
        handle = self.task_call(wire, "tools/call", fields, invocation=invocation)["result"]["taskId"]
        settled = self.wait_status(wire, handle)
        recovered = self.check_receipt(settled["result"], CONTEXT_TOOL, grant)["result"]
        self.assertEqual(recovered["permissions"], permissions)

        for reconfigured in (other, dict(app, commit="0" * 64)):
            peer = self.task_wire(grant, extra=flags(reconfigured))
            self.assertEqual(self.task_call(peer, "tasks/get", {"taskId": handle})["error"]["code"], -32602)
        wire.close()
        self.node.stop(signal.SIGKILL)
        self.node.start()
        resumed = self.task_wire(grant, extra=flags(app))
        self.assertEqual(self.task_call(resumed, "tools/call", fields, invocation=invocation)["result"]["taskId"], handle)
        self.assertEqual(self.wait_status(resumed, handle), settled)
        self.assertEqual(len(self.tasks()), 2)

        stale = self.task_wire(grant, extra=flags(dict(app, commit="0" * 64)))
        denied = self.task_call(stale, "tools/call", fields)["result"]["structuredContent"]
        self.assertEqual(denied["code"], "PreconditionFailed")
        self.node.call("Grant.Revoke", target(grant["grant_ref"]))
        self.assertEqual(self.task_call(resumed, "tools/list")["result"]["tools"], [])
        self.assertEqual(self.task_call(resumed, "tasks/get", {"taskId": handle})["error"]["code"], -32602)
