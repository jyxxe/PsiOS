"""Exercise a persistent challenge across two real PsiOS authorities."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import hashlib
import json
import os
import signal
import subprocess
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
        local = controller.cli(controller_token, "node-credential", "rotate")
        self.assertEqual(local["node_id"], controller.call("Node.Get", {})["reference"]["resource_id"])
        self.assertEqual(local["generation"], 1)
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
        fresh = controller.cli(controller_token, "cluster-join-challenge", "prepare", str(peer_file))
        challenge_file.write_text(json.dumps(fresh))
        cancelled = controller.cli(controller_token, "cluster-join-challenge", "cancel", str(challenge_file))
        self.assertEqual(cancelled["lifecycle"], "Cancelled")
        rotated = peer.cli(peer_token, "node-credential", "rotate", "--revision",
                           credential["reference"]["version"])
        self.assertEqual(rotated["generation"], credential["generation"] + 1)
        self.assertNotEqual(rotated["public_key"], credential["public_key"])
        revoked = peer.cli(peer_token, "node-credential", "revoke", "--revision", rotated["reference"]["version"])
        self.assertEqual(revoked["lifecycle"], "Revoked")

    def test_cancellation_fences_an_existing_signature_and_persists_after_restart(self):
        pending = self.prepare()
        request = dict(challenge=pending["reference"])
        proof = self.proof(pending)
        actor, _ = self.controller.agent(["task.read"])
        self.denied("Cancel", request, "PermissionDenied", actor["token"])
        self.denied("Cancel", dict(challenge=dict(pending["reference"], version="r2")), "PreconditionFailed")
        cancelled = self.call("Cancel", request)
        self.assertEqual(cancelled["lifecycle"], "Cancelled")
        self.assertEqual(cancelled["cancellation"]["challenge_ref"], pending["reference"])
        self.denied("Confirm", dict(request, signed=proof), "PreconditionFailed")

        self.controller.stop(signal.SIGKILL)
        self.controller.start()
        self.assertEqual(cancelled, self.call("Cancel", request))
        self.assertEqual(cancelled, self.call("Get", {"id": pending["reference"]["resource_id"]}))
        replacement = self.prepare()
        self.assertNotEqual(replacement["challenge"], pending["challenge"])
        self.denied("Confirm", dict(challenge=replacement["reference"], signed=proof), "PreconditionFailed")

    def test_confirmation_and_cancellation_share_one_atomic_decision(self):
        pending = self.prepare()
        challenge = {"challenge": pending["reference"]}
        proof = self.proof(pending)

        def decide(method, request):
            try:
                return self.call(method, request)
            except Failure as error:
                return error.code

        with ThreadPoolExecutor(2) as threads:
            confirm = threads.submit(decide, "Confirm", dict(challenge, signed=proof))
            cancel = threads.submit(decide, "Cancel", challenge)
            results = [confirm.result(), cancel.result()]
        [winner] = [result for result in results if isinstance(result, dict)]
        self.assertIn("PreconditionFailed", results)
        self.assertIn(winner["lifecycle"], ("Consumed", "Cancelled"))
        self.assertEqual(winner, self.call("Get", {"id": pending["reference"]["resource_id"]}))

    @unittest.skipUnless(os.getenv("PSIOS_TEST_JOIN_PREVIOUS_BIN_DIR"), "requires genuine format-153 binaries")
    def test_earlier_pending_and_consumed_challenges_survive_the_cancellation_upgrade(self):
        from cluster_profile_upgrade import current_format

        expected_format = current_format(self.controller.binaries, 154)
        previous = Node(os.environ["PSIOS_TEST_JOIN_PREVIOUS_BIN_DIR"])
        self.addCleanup(previous.close)
        old_daemon = previous.daemon.copy()
        node_id = previous.call("Node.Get", {})["reference"]["resource_id"]
        parameters = dict(credential=self.pin, ttl_seconds=120)
        initial = previous.call("Cluster.JoinChallenge.Prepare", parameters)
        confirmation = dict(challenge=initial["reference"], signed=self.proof(initial))
        original_receipt = previous.call("Cluster.JoinChallenge.Confirm", confirmation)
        pending = previous.call("Cluster.JoinChallenge.Prepare", parameters)
        blocked_proof = dict(challenge=pending["reference"], signed=self.proof(pending))
        previous.stop(signal.SIGKILL)

        previous.binaries = self.controller.binaries
        previous.daemon[0] = str(previous.binaries / "psiosd")
        verify = [*previous.daemon, "verify", "--scratch-dir", previous.base]
        before = json.loads(subprocess.check_output(verify, timeout=20))
        self.assertEqual((before["node_id"], before["database_format"], before["migration_required"]),
                         (node_id, 153, True))
        previous.start()
        self.assertEqual(previous.call("Cluster.JoinChallenge.Confirm", confirmation), original_receipt)
        self.assertEqual(previous.call("Cluster.JoinChallenge.Get", {"id": pending["reference"]["resource_id"]}), pending)
        cancelled = previous.call("Cluster.JoinChallenge.Cancel", {"challenge": pending["reference"]})
        self.assertEqual(cancelled["lifecycle"], "Cancelled")
        with self.assertRaises(Failure) as blocked:
            previous.call("Cluster.JoinChallenge.Confirm", blocked_proof)
        self.assertEqual(blocked.exception.code, "PreconditionFailed")
        previous.stop()
        after = json.loads(subprocess.check_output(verify, timeout=20))
        self.assertEqual((after["node_id"], after["database_format"], after["migration_required"]),
                         (node_id, expected_format, False))
        witness = (previous.witness / "head").read_bytes()
        refused = subprocess.run([*old_daemon, "serve"], capture_output=True, timeout=10)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn(b"SchemaVersionUnsupported", refused.stderr)
        self.assertEqual((previous.witness / "head").read_bytes(), witness)


if __name__ == "__main__":
    unittest.main()
