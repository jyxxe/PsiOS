"""Verify blocking task reads, current grants and bounded wait admission."""
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
import json
import os
import select
import socket
import struct
import subprocess
import time
import unittest

from support import Failure, Node, key, target
from test_model_fallback import publish_skill, register_provider, submit_decision


class TaskWaitTests(unittest.TestCase):
    def setUp(self):
        self.node = Node(os.getenv("PSIOS_TEST_BIN_DIR", "target/debug"))
        self.addCleanup(self.node.close)
        self.schedule("Cordoned")

    def schedule(self, mode):
        node = self.node.call("Node.Get", {})["reference"]
        self.node.call("Node.Configure", {"expected_resource_version": node["version"], "scheduling": mode})

    def wait_task(self, task, timeout_ms, *, after=None, token=None):
        query = {"id": task, "timeout_ms": timeout_ms}
        if after is not None:
            query["after_version"] = after
        return self.node.call("Task.Wait", query, token)

    def request_stream(self, method, params, token=None):
        node = self.node
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stream:
            stream.settimeout(5)
            stream.connect(str(node.socket))
            frame = json.dumps({"schema_version": "1.0.0", "request_id": key(),
                                "token": node.owner if token is None else token,
                                "method": method, "params": params}).encode()
            stream.sendall(struct.pack(">I", len(frame)) + frame)
            return stream.dup()

    def wait_stream(self, task, token=None):
        return self.request_stream("Task.Wait", {"id": task, "timeout_ms": 8000}, token)

    def receipt(self, stream):
        with stream.makefile("rb") as response:
            length, = struct.unpack(">I", response.read(4))
            return json.loads(response.read(length))

    def test_wait_completion_through_socket_and_cli(self):
        node = self.node
        task = node.submit("system.status", {})
        with ThreadPoolExecutor(max_workers=2) as threads:
            waiter = threads.submit(self.wait_task, task, 3000)
            cli = threads.submit(node.cli, node.witness / "owner.token", "wait", task, "--seconds", "3")
            with self.assertRaises(TimeoutError):
                waiter.result(timeout=0.08)
            self.schedule("Enabled")
            observed = waiter.result(timeout=3)
            self.assertEqual(observed, cli.result(timeout=3))
        self.assertEqual(observed["lifecycle"], "Succeeded")
        self.assertEqual(observed, node.call("Task.Get", {"id": task}))
        reference, = observed["result"]["artifact_refs"]
        self.assertTrue(node.call("Artifact.Read", {"reference": reference})["authority_id"])

    def test_cli_history_pins_pages_while_a_queued_task_completes(self):
        node = self.node
        self.schedule("Enabled")
        volume = node.perform("volume.create", {"name": "task-history"})
        self.schedule("Cordoned")
        task = node.submit("volume.write", {**target(volume), "name": "record", "content": "history"})
        node.approve(task)
        queued = node.call("Task.History", {"id": task})
        self.assertEqual(queued["items"][-1]["lifecycle"], "Queued")

        def history(*args):
            return node.cli(node.witness / "owner.token", "task-history", task, *args)

        page = history("--limit", "1")
        self.assertEqual(page, node.call("Task.History", {"id": task, "limit": 1}))
        self.assertIsNotNone(page["next_after_version"])
        through = page["through_version"]
        self.schedule("Enabled")
        self.assertEqual(node.wait(task)["lifecycle"], "Succeeded")

        for expected in queued["items"][1:]:
            cursor = page["next_after_version"]
            self.assertEqual(cursor, page["items"][-1]["reference"]["version"])
            page = history("--after-version", cursor, "--through-version", through, "--limit", "1")
            self.assertEqual(page["through_version"], through)
            self.assertEqual(page["items"], [expected])
        self.assertIsNone(page["next_after_version"])

        latest = node.call("Task.History", {"id": task})
        self.assertEqual(latest["items"][-1]["lifecycle"], "Succeeded")
        self.assertEqual(history(), latest)
        self.assertEqual(history("--limit", "128"), latest)

    def test_cli_history_help_and_page_size_errors_before_connecting(self):
        node = self.node
        command = [node.binaries / "psiosctl", "--socket", node.base / "absent.sock",
                   "--token-file", node.base / "absent.token"]
        help_text = subprocess.check_output([*command, "task-history", "--help"], text=True, timeout=5)
        for flag in ("--after-version", "--through-version", "--limit"):
            self.assertIn(flag, help_text)
        for limit in ("0", "129"):
            with self.subTest(limit=limit):
                result = subprocess.run([*command, "task-history", "example", "--limit", limit],
                                        capture_output=True, text=True, timeout=5)
                self.assertEqual(result.returncode, 2, result)
                self.assertEqual(result.stdout, "")
                self.assertIn("--limit", result.stderr)

    def test_wait_revisions_and_timeout_return_persisted_state(self):
        node = self.node
        task = node.submit("system.status", {})
        initial = node.call("Task.Get", {"id": task})
        revision = initial["task_revision"]
        began = time.monotonic()
        self.assertEqual(self.wait_task(task, 60, after=revision), initial)
        self.assertGreaterEqual(time.monotonic() - began, 0.05)
        for timeout in (0, 10_001, "60", None):
            with self.assertRaises(Failure) as rejected:
                self.wait_task(task, timeout)
            self.assertEqual(rejected.exception.code, "InvalidArgument")
        for after, code in [("r001", "InvalidArgument"), ("r9223372036854775807", "PreconditionFailed")]:
            with self.assertRaises(Failure) as rejected:
                self.wait_task(task, 60, after=after)
            self.assertEqual(rejected.exception.code, code)
        with ThreadPoolExecutor(max_workers=1) as threads:
            waiter = threads.submit(self.wait_task, task, 3000, after=revision)
            with self.assertRaises(TimeoutError):
                waiter.result(timeout=0.08)
            node.call("Task.Cancel", {"id": task, "expected_resource_version": revision})
            cancelled = waiter.result(timeout=3)
        self.assertEqual(cancelled["lifecycle"], "Cancelled")
        self.assertGreater(int(cancelled["task_revision"][1:]), int(revision[1:]))
        node.stop()
        node.start()
        self.assertEqual(self.wait_task(task, 1000), cancelled)
        self.assertEqual(self.wait_task(task, 1000, after=revision), cancelled)

    def test_revoke_read_access_from_inflight_waiter(self):
        node = self.node
        agent, grant = node.agent(["task.submit", "task.read", "system.status"])
        token = agent["token"]
        request = node.prepare("system.status", {}, token=token, delegation=grant["delegation_ref"]["resource_id"])
        task = node.call("Task.Submit", request, token)["task_id"]
        outside, _ = node.agent(["task.read"])
        with self.assertRaises(Failure) as denied:
            self.wait_task(task, 60, token=outside["token"])
        self.assertEqual(denied.exception.code, "PermissionDenied")

        with ThreadPoolExecutor(max_workers=1) as threads:
            waiter = threads.submit(self.wait_task, task, 3000, token=token)
            with self.assertRaises(TimeoutError):
                waiter.result(timeout=0.08)
            node.call("Grant.Revoke", target(grant["grant_ref"]))
            with self.assertRaises(Failure) as revoked:
                waiter.result(timeout=3)
            self.assertEqual(revoked.exception.code, "PermissionDenied")
        self.assertEqual(node.call("Task.Get", {"id": task})["outcome_knowledge"], "NotStarted")
        self.schedule("Enabled")
        owner_view = self.wait_task(task, 3000)
        self.assertEqual((owner_view["lifecycle"], owner_view["outcome_knowledge"]), ("Failed", "NotStarted"))

    def test_disconnect_releases_a_bounded_wait_slot(self):
        node = self.node
        task = node.submit("system.status", {})
        queued = node.call("Task.Get", {"id": task})
        provider, model = register_provider(node, "ready-under-wait-pressure")
        skill = publish_skill(node)
        agent = node.call("Agent.Register", {"name": "ready-model-session-owner"})
        grant = node.call("Grant.Issue", {"principal_id": agent["principal_id"], "units": 2, "model_calls": 2,
            "ttl_seconds": 180, "actions": ["task.submit", "task.read", "session.run", "system.status"],
            "tool_targets": [model["resource_id"], skill["resource_id"], "profile-local"]})
        session = node.call("Session.Open", {"key": key(), "goal": "Observe local status", "provider_queue": True,
            "skill_ref": skill, "model_ref": model, "context_policy": "ReferencesOnly", "max_turns": 1,
            "delegation_id": grant["delegation_ref"]["resource_id"]}, agent["token"])["reference"]
        streams = []
        try:
            for _ in range(12):
                streams.append(self.wait_stream(task))
            deadline = time.monotonic() + 3
            while len(streams) > 8:
                readable, _, _ = select.select(streams, [], [], max(0, deadline - time.monotonic()))
                self.assertTrue(readable, "all excess waiters should have received a capacity rejection")
                for stream in readable:
                    self.assertEqual(self.receipt(stream)["error"]["code"], "QueueFull")
                    streams.remove(stream)
                    stream.close()
            self.assertEqual(len(streams), 8)
            cursor = node.call("Resource.List", {"kind": "Task", "id": task})["watch_start_cursor"]
            with self.assertRaises(Failure) as unauthorized:
                node.call("Event.Wait", {"cursor": cursor, "timeout_ms": 1000}, "invalid")
            self.assertEqual(unauthorized.exception.code, "AuthenticationRequired")
            with self.assertRaises(Failure) as malformed:
                node.call("Event.Wait", {"limit": 1, "timeout_ms": 1000})
            self.assertEqual(malformed.exception.code, "InvalidArgument")
            with self.assertRaises(Failure) as event_wait:
                node.call("Event.Wait", {"cursor": cursor, "limit": 1, "timeout_ms": 1000})
            self.assertEqual(event_wait.exception.code, "QueueFull")

            # Normal authorized ready replies do not need a sleeping slot.
            other = node.submit("system.status", {})
            other_cursor = node.call("Resource.List", {"kind": "Task", "id": other})["watch_start_cursor"]
            before = node.call("Task.Get", {"id": other})
            node.call("Task.Cancel", {"id": other, "expected_resource_version": before["task_revision"]})
            self.assertEqual(self.wait_task(other, 2000)["lifecycle"], "Cancelled")
            self.assertEqual(node.cli(node.witness / "owner.token", "wait", other, "--seconds", "2")["lifecycle"],
                             "Cancelled")
            page = node.call("Event.Wait", {"cursor": other_cursor, "timeout_ms": 2000})
            self.assertEqual([event["resource_ref"] for event in page["events"]], [node.get(other)["reference"]])

            model_wait = {"key": key(), "model_ref": model, "timeout_ms": 2000}
            claim = node.call("Model.WaitNext", model_wait, provider["token"])
            self.assertTrue(claim["available"])
            self.assertFalse(claim["recovered"])
            self.assertEqual(claim["session_id"], session["resource_id"])
            self.assertEqual(node.call("Model.WaitNext", model_wait, provider["token"]), {**claim, "recovered": True})
            budget = node.call("Budget.Get", {"id": grant["budget_ref"]["resource_id"]})
            self.assertEqual(budget["model_calls_used"], 1)
            settled = submit_decision(node, provider, claim, {"action": "finish", "summary": "One ready lease"})
            self.assertEqual(settled["lifecycle"], "Succeeded")

            streams.pop().close()
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                try:
                    self.assertEqual(self.wait_task(task, 20), queued)
                    break
                except Failure as full:
                    self.assertEqual(full.code, "QueueFull")
                    time.sleep(0.02)
            else:
                self.fail("disconnect should release the wait slot before the original timeout")
        finally:
            for stream in streams:
                stream.close()

    def test_principal_wait_limit_is_shared_across_methods_and_leaves_room_for_a_peer(self):
        node = self.node
        actions = ["event.read", "resource.read", "task.submit", "task.read", "system.status"]
        first, first_grant = node.agent(actions)
        second, second_grant = node.agent(actions)

        def queued(actor, grant):
            token = actor["token"]
            request = node.prepare("system.status", {}, token=token, delegation=grant["delegation_ref"]["resource_id"])
            task = node.call("Task.Submit", request, token)["task_id"]
            listed = node.call("Resource.List", {"kind": "Task", "id": task}, token)
            return task, listed["watch_start_cursor"]

        own_task, own_cursor = queued(first, first_grant)
        peer_task, peer_cursor = queued(second, second_grant)
        with ExitStack() as sockets:
            occupied = [sockets.enter_context(self.wait_stream(own_task, first["token"])) for _ in range(3)]
            readable, _, _ = select.select(occupied, [], [], 3)
            self.assertEqual(len(readable), 1, "the third concurrent sleeper must be refused for the same principal")
            rejected, = readable
            self.assertEqual(self.receipt(rejected)["error"]["code"], "QueueFull")
            occupied.remove(rejected)
            rejected.close()

            watch = {"cursor": own_cursor, "timeout_ms": 1000}
            with self.assertRaises(Failure) as excess:
                node.call("Resource.Watch", watch, first["token"])
            self.assertEqual(excess.exception.code, "QueueFull")
            peer = sockets.enter_context(self.request_stream("Resource.Watch", {
                "cursor": peer_cursor, "timeout_ms": 4000,
            }, second["token"]))
            self.assertEqual(select.select([peer], [], [], 0.08)[0], [])
            node.call("Task.Cancel", target(node.get(peer_task)["reference"]), second["token"])
            reply = self.receipt(peer)
            self.assertEqual([item["resource_ref"] for item in reply["result"]["events"]],
                             [node.get(peer_task)["reference"]])
            self.assertEqual(select.select(occupied, [], [], 0)[0], [])

            occupied.pop().close()
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                try:
                    resumed = node.call("Resource.Watch", {**watch, "timeout_ms": 30}, first["token"])
                    self.assertEqual(resumed["events"], [])
                    break
                except Failure as full:
                    self.assertEqual(full.code, "QueueFull")
                    time.sleep(0.02)
            else:
                self.fail("disconnect must free a slot for the same authenticated principal")

    def test_write_half_close_still_delivers_the_receipt(self):
        node = self.node
        task = node.submit("system.status", {})
        with self.wait_stream(task) as stream:
            stream.shutdown(socket.SHUT_WR)
            waiting = node.call("Task.Get", {"id": task})
            node.call("Task.Cancel", {"id": task, "expected_resource_version": waiting["task_revision"]})
            reply = self.receipt(stream)
        self.assertEqual(reply["result"], node.call("Task.Get", {"id": task}))
        self.assertEqual(reply["result"]["lifecycle"], "Cancelled")


class WorkerWakeTests(unittest.TestCase):
    def test_committed_submission_and_enable_wake_workers_before_the_fallback_tick(self):
        node = Node(os.getenv("PSIOS_TEST_BIN_DIR", "target/debug"), tick_ms=5000)
        self.addCleanup(node.close)

        def scheduling(mode):
            ref = node.call("Node.Get", {})["reference"]
            node.call("Node.Configure", {"expected_resource_version": ref["version"], "scheduling": mode})

        def settle(task):
            return node.call("Task.Wait", {"id": task, "timeout_ms": 2000})

        time.sleep(0.15)
        accepted = node.submit("system.status", {})
        direct = settle(accepted)
        self.assertEqual(direct["lifecycle"], "Succeeded", direct)

        scheduling("Cordoned")
        batch = [node.submit("system.status", {}) for _ in range(6)]
        self.assertEqual([node.call("Task.Get", {"id": task})["lifecycle"] for task in batch],
                         ["Queued"] * len(batch))
        node.stop()
        node.start()
        time.sleep(0.15)
        scheduling("Enabled")
        with ThreadPoolExecutor(max_workers=len(batch)) as waiters:
            completed = list(waiters.map(settle, batch))
        self.assertEqual([task["lifecycle"] for task in completed], ["Succeeded"] * len(batch), completed)
        self.assertEqual([task["task_id"] for task in completed], batch)

    def test_parked_workers_still_settle_time_only_expiry(self):
        node = Node(os.getenv("PSIOS_TEST_BIN_DIR", "target/debug"), tick_ms=4000)
        self.addCleanup(node.close)
        ref = node.call("Node.Get", {})["reference"]
        node.call("Node.Configure", {"expected_resource_version": ref["version"], "scheduling": "Cordoned"})
        deadline = (datetime.now(timezone.utc) + timedelta(seconds=3)).isoformat().replace("+00:00", "Z")
        request = node.call("Task.Prepare", {"tool": "system.status", "input": {}, "key": key(),
                            "delegation_id": "owner-delegation", "deadline_at": deadline})
        task = node.call("Task.Submit", request)["task_id"]
        self.assertEqual(node.call("Task.Get", {"id": task})["lifecycle"], "Queued")
        result = node.call("Task.Wait", {"id": task, "timeout_ms": 8500})
        self.assertEqual((result["lifecycle"], result["outcome_knowledge"], result["conditions"][0]["type"]),
                         ("Failed", "NotStarted", "DeadlineExceeded"), result)
