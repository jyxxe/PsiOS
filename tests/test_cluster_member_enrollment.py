"""Enroll persisted Members only from authenticated, scoped Node confirmations."""
from concurrent.futures import ThreadPoolExecutor
import json
import signal
import time
import unittest

from support import Failure, Node


class ClusterMemberEnrollment(unittest.TestCase):
    def setUp(self):
        self.controller = Node()
        self.addCleanup(self.controller.close)
        self.peer = Node()
        self.addCleanup(self.peer.close)
        self.controller_key = self.controller.call("Node.Credential.Rotate", {})
        self.peer_key = self.peer.call("Node.Credential.Rotate", {})
        self.cluster = self.controller.call(
            "Cluster.Controller.Initialize", {"credential": self.controller_key["reference"]})

    def receipt(self, ttl_seconds=120, *, authenticated=True):
        controller, peer = self.controller, self.peer
        pending = controller.call("Cluster.JoinChallenge.Prepare", dict(
            controller=self.cluster["reference"], credential=self.peer_key, ttl_seconds=ttl_seconds))
        request = {"challenge": pending["reference"]}
        if authenticated:
            offer = controller.call("Cluster.JoinChallenge.Attest", request)
            request["signed"] = peer.call("Node.Credential.ProveForCluster", dict(
                offer=offer, cluster=self.cluster, controller=self.controller_key))
            request["offer"] = offer
        else:
            fields = {key: pending[key] for key in ("credential", "audience", "challenge")}
            request["signed"] = peer.call("Node.Credential.Prove", fields)
        return controller.call("Cluster.JoinChallenge.Confirm", request)

    def parameters(self, receipt):
        return dict(controller=self.cluster["reference"], confirmation=receipt["reference"])

    def denied(self, method, params, code, token=None):
        with self.assertRaises(Failure) as error:
            self.controller.call(method, params, token)
        self.assertEqual(error.exception.code, code)

    def test_registration_is_atomic_and_withdrawal_never_revives_a_consumed_receipt(self):
        ctl = self.controller
        enroll, withdraw, read = "Cluster.Member.Enroll", "Cluster.Member.Withdraw", "Cluster.Member.Get"
        unsigned = self.receipt(authenticated=False)
        self.denied(enroll, self.parameters(unsigned), "PreconditionFailed")
        receipt = self.receipt()
        params = self.parameters(receipt)
        agent, _ = ctl.agent(["task.read"])
        self.denied(enroll, params, "PermissionDenied", agent["token"])
        controller_path = ctl.base / "controller.json"
        controller_path.write_text(json.dumps(self.cluster))
        receipt_path = ctl.base / "confirmed.json"
        receipt_path.write_text(json.dumps(receipt))
        token = ctl.witness / "owner.token"
        with ThreadPoolExecutor(2) as threads:
            direct = threads.submit(ctl.call, enroll, params)
            cli = threads.submit(ctl.cli, token, "cluster-member", "enroll",
                                 "--controller", str(controller_path), "--confirmation", str(receipt_path))
            record, matching = direct.result(), cli.result()
        self.assertEqual(record, matching)
        self.assertEqual(record["lifecycle"], "Joining")
        self.assertEqual(record["node_id"], self.peer_key["node_id"])
        self.assertEqual(record["confirmation"], receipt["reference"])
        self.assertEqual(record["offer_digest"], receipt["confirmation"]["offer_digest"])
        fresh_receipt = self.receipt()
        self.denied(enroll, self.parameters(fresh_receipt), "Conflict")
        self.denied(read, {"id": record["reference"]["resource_id"]}, "PermissionDenied", agent["token"])

        joining = ctl.base / "member.json"
        joining.write_text(json.dumps(record))
        left = ctl.cli(token, "cluster-member", "withdraw", str(joining))
        self.assertEqual(left["lifecycle"], "Left")
        self.assertEqual(left, ctl.call(withdraw, {"member": record["reference"]}))
        self.assertEqual(left, ctl.call(enroll, params))
        rejoined = ctl.call(enroll, self.parameters(fresh_receipt))
        self.assertEqual(rejoined["lifecycle"], "Joining")
        self.assertNotEqual(rejoined["reference"]["resource_id"], record["reference"]["resource_id"])
        ctl.stop(signal.SIGKILL)
        ctl.start()
        self.assertEqual(left, ctl.call(enroll, params))
        self.assertEqual(rejoined, ctl.cli(token, "cluster-member", "get", rejoined["reference"]["resource_id"]))
        first = ctl.cli(token, "cluster-member", "list", "--limit", "1")
        second = ctl.cli(token, "cluster-member", "list", "--limit", "1", "--after-id", first["next_after_id"])
        self.assertIsNone(second["next_after_id"])
        self.assertEqual([item["reference"]["resource_id"] for item in first["items"] + second["items"]],
                         sorted([left["reference"]["resource_id"], rejoined["reference"]["resource_id"]]))
        self.denied("Cluster.Member.List", {}, "PermissionDenied", agent["token"])

    def test_expired_and_previous_controller_receipts_cannot_create_members(self):
        ctl = self.controller
        enroll = "Cluster.Member.Enroll"
        receipt = self.receipt(ttl_seconds=3)
        time.sleep(3.1)
        self.denied(enroll, self.parameters(receipt), "DeadlineExceeded")
        stale = self.receipt()
        previous = self.parameters(stale)
        rotated = ctl.call("Node.Credential.Rotate", {"expected_version": self.controller_key["reference"]["version"]})
        self.denied(enroll, previous, "PreconditionFailed")
        self.cluster = ctl.call("Cluster.Controller.RebindCredential", dict(
            controller=self.cluster["reference"], credential=rotated["reference"]))
        self.controller_key = rotated
        self.denied(enroll, self.parameters(stale), "PreconditionFailed")
        fresh = self.receipt()
        self.assertEqual(ctl.call(enroll, self.parameters(fresh))["lifecycle"], "Joining")


if __name__ == "__main__":
    unittest.main()
