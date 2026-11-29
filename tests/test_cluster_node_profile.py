"""Record a real peer capability observation and reject stale or invalid signatures."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import platform
import signal
import unittest

from support import Failure, Node


class ClusterNodeProfile(unittest.TestCase):
    def node(self):
        node = Node()
        self.addCleanup(node.close)
        return node, node.call("Node.Credential.Rotate", {})

    def denied(self, node, method, params, code):
        with self.assertRaises(Failure) as error:
            node.call(method, params)
        self.assertEqual(error.exception.code, code)

    def test_profiles_are_signed_ordered_and_persisted_without_admitting_the_member(self):
        controller, controller_key = self.node()
        peer, peer_key = self.node()
        cluster = controller.call("Cluster.Controller.Initialize", {"credential": controller_key["reference"]})
        record = "Cluster.Member.RecordCompatibility"

        def exchange():
            pending = controller.call("Cluster.JoinChallenge.Prepare", dict(
                credential=peer_key, controller=cluster["reference"], ttl_seconds=120))
            challenge = {"challenge": pending["reference"]}
            offer = controller.call("Cluster.JoinChallenge.Attest", challenge)
            signed = peer.call("Node.Credential.ProveForCluster", dict(
                offer=offer, cluster=cluster, controller=controller_key))
            receipt = controller.call("Cluster.JoinChallenge.Confirm", dict(challenge, signed=signed, offer=offer))
            return offer, receipt

        def write(node, name, value):
            path = node.base / name
            path.write_text(json.dumps(value))
            return str(path)

        offer, accepted = exchange()
        controller_ref = cluster["reference"]
        member = controller.call("Cluster.Member.Enroll", dict(
            controller=controller_ref, confirmation=accepted["reference"]))
        signed = peer.cli(peer.witness / "owner.token", "node-credential", "profile-from-cluster",
                          write(peer, "offer.json", offer),
                          "--cluster", write(peer, "controller.json", cluster),
                          "--controller-key", write(peer, "controller-key.json", controller_key))
        self.assertEqual(signed["profile"]["boot_id"], Path("/proc/sys/kernel/random/boot_id").read_text().strip())
        self.assertEqual(signed["profile"]["platform"], "linux")
        self.assertEqual(signed["profile"]["architecture"], platform.machine())
        request = dict(member=member["reference"], controller=controller_ref,
                       confirmation=accepted["reference"], signed=signed)
        tampered = deepcopy(request)
        tampered["signed"]["profile"]["api_version"] = "7.0.0"
        self.denied(controller, record, tampered, "PreconditionFailed")
        positive = controller.cli(controller.witness / "owner.token", "cluster-member", "record-compatibility",
                                  "--member", write(controller, "member.json", member),
                                  "--controller", write(controller, "controller.json", cluster),
                                  "--confirmation", write(controller, "confirmed.json", accepted),
                                  "--profile", write(controller, "profile.json", signed))
        self.assertEqual(positive["lifecycle"], "Joining")
        self.assertEqual(positive["compatibility"]["verdict"], "Compatible")
        self.assertEqual(positive["compatibility"]["profile"], signed["profile"])
        self.assertEqual(controller.call(record, request), positive)

        next_offer, next_receipt = exchange()
        incompatible = dict(signed["profile"], api_version="7.0.0")
        statement = dict(domain="psios/cluster-node-profile/1", offer=next_offer, profile=incompatible)
        canonical = json.dumps(statement, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
        proof = peer.call("Node.Credential.Prove", dict(
            credential=peer_key["reference"], audience=cluster["cluster_id"],
            challenge=hashlib.sha256(canonical).hexdigest()))
        mismatch = controller.call(record, dict(
            member=positive["reference"], controller=controller_ref,
            confirmation=next_receipt["reference"], signed={"profile": incompatible, "proof": proof}))
        self.assertEqual(mismatch["compatibility"]["verdict"], "Incompatible")
        self.assertEqual(mismatch["lifecycle"], "Joining")
        self.denied(controller, record, dict(request, member=mismatch["reference"]), "PreconditionFailed")
        controller.stop(signal.SIGKILL)
        controller.start()
        self.assertEqual(controller.call("Cluster.Member.Get", {"id": member["reference"]["resource_id"]}), mismatch)


if __name__ == "__main__":
    unittest.main()
