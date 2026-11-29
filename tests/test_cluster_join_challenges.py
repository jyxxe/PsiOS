"""Exercise a persistent challenge across two real PsiOS authorities."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import hashlib
import json
import signal
import time
import unittest

from support import Failure, Node


class ClusterJoinChallenges(unittest.TestCase):
    def setUp(self):
        self.controller = Node()
        self.addCleanup(self.controller.close)
        self.peer = Node()
        self.addCleanup(self.peer.close)
        self.pin = self.peer.call("Node.Credential.Rotate", {})

    def call(self, method, params, token=None):
        return self.controller.call("Cluster.JoinChallenge." + method, params, token)

    def denied(self, method, params, code, token=None):
        with self.assertRaises(Failure) as error:
            self.call(method, params, token)
        self.assertEqual(error.exception.code, code)

    def prepare(self, ttl_seconds=120):
        return self.call("Prepare", dict(credential=self.pin, ttl_seconds=ttl_seconds))

    def proof(self, challenge):
        fields = {key: challenge[key] for key in ("credential", "audience", "challenge")}
        return self.peer.call("Node.Credential.Prove", fields)

    def test_two_nodes_verify_once_across_restarts_and_concurrent_retries(self):
        pending = self.prepare()
        query = {"id": pending["reference"]["resource_id"]}
        signed = self.proof(pending)
        request = dict(challenge=pending["reference"], signed=signed)
        self.assertEqual(pending["peer_node_id"], self.pin["node_id"])
        self.assertEqual(pending["audience"], self.controller.call("Node.Get", {})["reference"]["resource_id"])
        self.assertEqual(pending["lifecycle"], "Pending")
        self.denied("Prepare", dict(credential=self.pin, ttl_seconds=120), "Conflict")
        for key in ("audience", "challenge"):
            altered = deepcopy(request)
            altered["signed"]["proof"][key] = "a" * 64
            self.denied("Confirm", altered, "PreconditionFailed")
        altered = deepcopy(request)
        altered["signed"]["signature"] = ("A" if signed["signature"][0] != "A" else "B") + signed["signature"][1:]
        self.denied("Confirm", altered, "IntegrityMismatch")
        self.assertEqual(self.call("Get", query), pending)

        self.controller.stop(signal.SIGKILL)
        self.controller.start()
        self.assertEqual(self.call("Get", query), pending)
        with ThreadPoolExecutor(2) as threads:
            first, second = threads.map(lambda _: self.call("Confirm", request), range(2))
        self.assertEqual(first, second)
        self.assertEqual(first["lifecycle"], "Consumed")
        self.assertNotEqual(first["reference"], pending["reference"])
        encoded = json.dumps(signed, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
        self.assertEqual(first["confirmation"]["proof_digest"], "sha256:" + hashlib.sha256(encoded).hexdigest())
        self.assertEqual(first["confirmation"]["challenge_ref"], pending["reference"])
        self.assertEqual(first, self.call("Get", query))
        self.denied("Confirm", altered, "PreconditionFailed")
        self.controller.stop(signal.SIGKILL)
        self.controller.start()
        self.assertEqual(first, self.call("Confirm", request))

        replacement = self.prepare()
        self.assertNotEqual(replacement["challenge"], pending["challenge"])
        self.denied("Confirm", dict(challenge=replacement["reference"], signed=signed), "PreconditionFailed")

    def test_expiry_separates_pending_capacity_and_owner_authorization(self):
        actor, _ = self.controller.agent(["task.read"])
        self.denied("Prepare", dict(credential=self.pin, ttl_seconds=30), "PermissionDenied", actor["token"])
        self.denied("Prepare", dict(credential=self.pin, ttl_seconds=0), "InvalidArgument")
        self.denied("Prepare", dict(credential=dict(self.pin, lifecycle="Revoked"), ttl_seconds=30), "InvalidArgument")
        pending = self.prepare(1)
        query = {"id": pending["reference"]["resource_id"]}
        request = dict(challenge=pending["reference"], signed=self.proof(pending))
        self.denied("Get", query, "PermissionDenied", actor["token"])
        self.denied("Confirm", request, "PermissionDenied", actor["token"])
        time.sleep(1.1)
        self.assertEqual(self.call("Get", query)["lifecycle"], "Expired")
        self.denied("Confirm", request, "DeadlineExceeded")
        self.assertNotEqual(self.prepare()["reference"], pending["reference"])

    def test_real_cli_manages_the_signer_and_exchanges_complete_proof_files(self):
        peer, controller = self.peer, self.controller
        peer_token = peer.witness / "owner.token"
        controller_token = controller.witness / "owner.token"
        credential = peer.cli(peer_token, "node-credential", "get")
        self.assertEqual(credential, self.pin)
        peer_file = controller.base / "peer.json"
        peer_file.write_text(json.dumps(credential))
        challenge = controller.cli(controller_token, "cluster-join-challenge", "prepare",
                                   str(peer_file), "--ttl-seconds", "30")
        challenge_file = peer.base / "challenge.json"
        challenge_file.write_text(json.dumps(challenge))
        signed = peer.cli(peer_token, "node-credential", "prove", str(challenge_file))
        proof_file = controller.base / "proof.json"
        proof_file.write_text(json.dumps(signed))
        confirmed = controller.cli(controller_token, "cluster-join-challenge", "confirm",
                                   "--challenge", str(challenge_file), "--proof", str(proof_file))
        self.assertEqual(confirmed["lifecycle"], "Consumed")
        self.assertEqual(confirmed, controller.cli(controller_token, "cluster-join-challenge", "get",
                                                   challenge["reference"]["resource_id"]))
        rotated = peer.cli(peer_token, "node-credential", "rotate", "--revision",
                           credential["reference"]["version"])
        self.assertEqual(rotated["generation"], credential["generation"] + 1)
        self.assertNotEqual(rotated["public_key"], credential["public_key"])
        revoked = peer.cli(peer_token, "node-credential", "revoke", "--revision", rotated["reference"]["version"])
        self.assertEqual(revoked["lifecycle"], "Revoked")


if __name__ == "__main__":
    unittest.main()
