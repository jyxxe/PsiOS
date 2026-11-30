"""Authenticate both Node signers across independently initialized Core processes."""
from contextlib import closing
from copy import deepcopy
import hashlib
import json
import signal
import sqlite3
import subprocess
import unittest

from support import Failure, Node


class ClusterJoinOffers(unittest.TestCase):
    def node(self):
        node = Node()
        self.addCleanup(node.close)
        return node, node.call("Node.Credential.Rotate", {})

    def denied(self, node, method, params, code, token=None):
        with self.assertRaises(Failure) as error:
            node.call(method, params, token)
        self.assertEqual(error.exception.code, code)

    def test_peer_signs_only_after_verifying_the_exact_controller_offer(self):
        controller, controller_key = self.node()
        peer, peer_key = self.node()
        other, other_key = self.node()
        cluster = controller.call("Cluster.Controller.Initialize", {"credential": controller_key["reference"]})
        prepare = "Cluster.JoinChallenge.Prepare"
        attest = "Cluster.JoinChallenge.Attest"
        prove = "Node.Credential.ProveForCluster"
        attempted = controller.call(prepare, dict(credential=peer_key, ttl_seconds=120))
        self.denied(controller, attest, {"challenge": attempted["reference"]}, "InvalidArgument")
        controller.call("Cluster.JoinChallenge.Cancel", {"challenge": attempted["reference"]})
        pending = controller.call(prepare, dict(controller=cluster["reference"], credential=peer_key, ttl_seconds=120))
        reference = {"challenge": pending["reference"]}
        observer, _ = controller.agent(["task.read"])
        self.denied(controller, attest, reference, "PermissionDenied", observer["token"])
        pending_file = controller.base / "challenge.json"
        pending_file.write_text(json.dumps(pending))
        offer = controller.cli(controller.witness / "owner.token", "cluster-join-challenge", "attest",
                               str(pending_file))
        self.assertEqual(offer["challenge"], pending)
        self.assertEqual(offer, controller.call(attest, reference))

        signed_payload = dict(
            domain="psios/cluster-join-offer/1",
            challenge_ref=pending["reference"],
            controller_ref=cluster["reference"],
            peer_node_id=peer_key["node_id"],
            credential=peer_key["reference"],
            cluster_id=cluster["cluster_id"],
            challenge=pending["challenge"],
            expires_at=pending["expires_at"],
        )
        encoded = json.dumps(signed_payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
        self.assertEqual(offer["controller_proof"]["proof"]["challenge"], hashlib.sha256(encoded).hexdigest())
        self.assertEqual(offer["controller_proof"]["proof"]["audience"], peer_key["node_id"])

        request = dict(offer=offer, cluster=cluster, controller=controller_key)
        rejected = deepcopy(request)
        rejected["offer"]["challenge"]["expires_at"] = "2040-01-01T00:00:00.000Z"
        self.denied(peer, prove, rejected, "PreconditionFailed")
        self.denied(other, prove, request, "PreconditionFailed")
        self.denied(peer, prove, dict(request, controller=other_key), "PreconditionFailed")
        false_pin = dict(controller_key, public_key=other_key["public_key"])
        self.denied(peer, prove, dict(request, controller=false_pin), "IntegrityMismatch")
        agent, _ = peer.agent(["task.read"])
        self.denied(peer, prove, request, "PermissionDenied", agent["token"])

        offer_file = peer.base / "offer.json"
        cluster_file = peer.base / "cluster.json"
        key_file = peer.base / "controller-key.json"
        for path, value in ((offer_file, offer), (cluster_file, cluster), (key_file, controller_key)):
            path.write_text(json.dumps(value))
        signed = peer.cli(peer.witness / "owner.token", "node-credential", "prove-from-cluster",
                          str(offer_file), "--cluster", str(cluster_file), "--controller-key", str(key_file))
        self.assertEqual(signed, peer.call(prove, request))
        transcript = dict(domain="psios/cluster-join-response/1", offer=offer)
        encoded = json.dumps(transcript, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
        self.assertEqual(signed["proof"]["challenge"], hashlib.sha256(encoded).hexdigest())
        confirm = "Cluster.JoinChallenge.Confirm"
        self.denied(controller, confirm, dict(reference, signed=signed), "PreconditionFailed")
        plain = peer.call("Node.Credential.Prove", {key: pending[key] for key in ("credential", "audience", "challenge")})
        self.denied(controller, confirm, dict(reference, signed=plain, offer=offer), "PreconditionFailed")
        local_offer_file = controller.base / "offer.json"
        local_offer_file.write_text(json.dumps(offer))
        proof_file = controller.base / "peer-proof.json"
        proof_file.write_text(json.dumps(signed))
        accepted = controller.cli(controller.witness / "owner.token", "cluster-join-challenge", "confirm-offer",
                                  "--offer", str(local_offer_file), "--proof", str(proof_file))
        self.assertEqual(accepted["lifecycle"], "Consumed")
        encoded = json.dumps(offer, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
        self.assertEqual(accepted["confirmation"]["offer_digest"], "sha256:" + hashlib.sha256(encoded).hexdigest())
        self.assertEqual(accepted, controller.call(confirm, dict(reference, signed=signed, offer=offer)))
        self.denied(controller, confirm, dict(reference, signed=signed), "PreconditionFailed")
        self.denied(controller, attest, reference, "PreconditionFailed")

        export = "Cluster.JoinChallenge.ExportEvidence"
        evidence_request = {"challenge": accepted["reference"]}
        self.denied(controller, export, reference, "PreconditionFailed")
        self.denied(controller, export, evidence_request, "PermissionDenied", observer["token"])
        accepted_file = controller.base / "confirmation.json"
        accepted_file.write_text(json.dumps(accepted))
        exported = controller.cli(controller.witness / "owner.token", "cluster-join-challenge", "evidence",
                                  str(accepted_file))
        self.assertEqual(exported["reference"], accepted["reference"])
        self.assertEqual(exported["confirmation"], accepted["confirmation"])
        self.assertEqual(exported["transcript"], dict(
            cluster=cluster, controller=controller_key, peer=peer_key, offer=offer, peer_proof=signed))
        self.assertNotIn("authenticated_transcript", accepted)
        membership = controller.call("Cluster.Member.Enroll", {
            "controller": cluster["reference"], "confirmation": accepted["reference"],
        })

        legacy = controller.call(prepare, dict(credential=peer_key, ttl_seconds=120))
        legacy_signed = peer.call("Node.Credential.Prove",
                                  {key: legacy[key] for key in ("credential", "audience", "challenge")})
        legacy_receipt = controller.call(confirm, dict(challenge=legacy["reference"], signed=legacy_signed))
        self.denied(controller, export, {"challenge": legacy_receipt["reference"]}, "UnsupportedCapability")

        peer.call("Node.Credential.Rotate", {"expected_version": peer_key["reference"]["version"]})
        self.denied(peer, prove, request, "PreconditionFailed")
        controller.call("Node.Credential.Rotate", {"expected_version": controller_key["reference"]["version"]})
        controller.stop(signal.SIGKILL)
        controller.start()
        self.assertEqual(exported, controller.call(export, evidence_request))
        verify = [*controller.daemon, "verify", "--scratch-dir", str(controller.base)]
        controller.stop()
        healthy = json.loads(subprocess.check_output(verify, timeout=20))
        self.assertEqual(healthy["witness"], "Confirmed")
        controller.start()

        resource = accepted["reference"]["resource_id"]
        with closing(sqlite3.connect(controller.state / "state.db")) as conn, conn:
            revision, current = conn.execute("SELECT rev, body FROM current WHERE id=?", (resource,)).fetchone()
            body = json.loads(current)
            proof = body["authenticated_transcript"]["peer_proof"]
            signature = proof["signature"]
            proof["signature"] = ("A" if signature[0] != "A" else "B") + signature[1:]
            encoded = json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
            conn.execute("UPDATE versions SET body=? WHERE id=? AND rev=?", (encoded, resource, revision))
        damaged = dict(accepted["reference"], digest="sha256:" + hashlib.sha256(encoded.encode()).hexdigest())
        self.denied(controller, export, {"challenge": damaged}, "RecoveryRequired")
        controller.stop()
        invalid = subprocess.run(verify, capture_output=True, text=True, timeout=20)
        self.assertNotEqual(invalid.returncode, 0)
        self.assertIn("stored Cluster join transcript failed verification", invalid.stderr)
        with closing(sqlite3.connect(controller.state / "state.db")) as conn, conn:
            conn.execute("UPDATE versions SET body=? WHERE id=? AND rev=?", (current, resource, revision))
            member_id = membership["reference"]["resource_id"]
            conn.execute("UPDATE versions SET body=json_set(body, '$.node_id', ?) WHERE id=?",
                         (other_key["node_id"], member_id))
        invalid = subprocess.run(verify, capture_output=True, text=True, timeout=20)
        self.assertNotEqual(invalid.returncode, 0)
        self.assertIn("stored Member disagrees with the original confirmed proof", invalid.stderr)


if __name__ == "__main__":
    unittest.main()
