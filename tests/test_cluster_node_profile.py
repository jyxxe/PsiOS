"""Record a real peer capability observation and reject stale or invalid signatures."""
from contextlib import closing
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import platform
import signal
import sqlite3
import subprocess
import unittest

from support import Failure, Node, target


class ClusterNodeProfile(unittest.TestCase):
    def node(self, binaries=None):
        node = Node(binaries)
        self.addCleanup(node.close)
        return node, node.call("Node.Credential.Rotate", {})

    def denied(self, node, method, params, code, token=None):
        with self.assertRaises(Failure) as error:
            node.call(method, params, token)
        self.assertEqual(error.exception.code, code)

    def exchange(self, controller, peer, controller_key, peer_key, cluster):
        pending = controller.call("Cluster.JoinChallenge.Prepare", dict(
            credential=peer_key, controller=cluster["reference"], ttl_seconds=120))
        challenge = {"challenge": pending["reference"]}
        offer = controller.call("Cluster.JoinChallenge.Attest", challenge)
        signed = peer.call("Node.Credential.ProveForCluster", dict(
            offer=offer, cluster=cluster, controller=controller_key))
        receipt = controller.call("Cluster.JoinChallenge.Confirm", dict(challenge, signed=signed, offer=offer))
        return offer, receipt

    def test_profiles_are_signed_ordered_and_persisted_without_admitting_the_member(self):
        controller, controller_key = self.node()
        peer, peer_key = self.node()
        cluster = controller.call("Cluster.Controller.Initialize", {"credential": controller_key["reference"]})
        record = "Cluster.Member.RecordCompatibility"

        def write(node, name, value):
            path = node.base / name
            path.write_text(json.dumps(value))
            return str(path)

        offer, accepted = self.exchange(controller, peer, controller_key, peer_key, cluster)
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

        next_offer, next_receipt = self.exchange(controller, peer, controller_key, peer_key, cluster)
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


    def test_actual_queue_cordon_and_drain_are_bound_to_the_signed_profile(self):
        controller, controller_key = self.node()
        peer, peer_key = self.node()
        cluster = controller.call("Cluster.Controller.Initialize", {"credential": controller_key["reference"]})
        volume = peer.perform("volume.create", {"name": "cluster-profile-work"})
        peer.stop()
        settings = json.loads(peer.config.read_text())
        peer.config.write_text(json.dumps(dict(settings, queue_limit=1)))
        peer.start()
        method = "Cluster.Member.RecordCompatibility"
        private_reason = "private maintenance reason"
        member = None

        def observe():
            nonlocal member
            offer, receipt = self.exchange(controller, peer, controller_key, peer_key, cluster)
            signed = peer.call("Node.Credential.ProfileForCluster", dict(
                offer=offer, cluster=cluster, controller=controller_key))
            if member is None:
                member = controller.call("Cluster.Member.Enroll", dict(
                    controller=cluster["reference"], confirmation=receipt["reference"]))
            request = dict(member=member["reference"], controller=cluster["reference"],
                           confirmation=receipt["reference"], signed=signed)
            work = signed["profile"]["work_availability"]
            tampered = deepcopy(request)
            wrong = tampered["signed"]["profile"]["work_availability"]
            wrong["ordinary_queue_has_capacity"] = not work["ordinary_queue_has_capacity"]
            self.denied(controller, method, tampered, "PreconditionFailed")
            member = controller.call(method, request)
            self.assertEqual(member["lifecycle"], "Joining")
            self.assertEqual(member["compatibility"]["profile"], signed["profile"])
            self.assertNotIn(private_reason, json.dumps(signed))
            self.assertEqual(work["node_revision"], peer.call("Node.Get", {})["reference"])
            self.assertEqual(work["admission_revision"], peer.call("Node.WorkAdmission.Get", {})["reference"])
            return work

        def expect(scheduling, admission, capacity):
            work = observe()
            self.assertEqual((work["scheduling"], work["admission"], work["ordinary_queue_has_capacity"]),
                             (scheduling, admission, capacity))

        expect("Enabled", "Open", True)
        blocker = peer.submit("volume.write", {**target(volume), "name": "pending", "content": "held"})
        waiting = peer.wait(blocker)
        self.assertEqual(waiting["lifecycle"], "WaitingApproval")
        expect("Enabled", "Open", False)

        node = peer.call("Node.Get", {})["reference"]
        peer.call("Node.Configure", {"expected_resource_version": node["version"], "scheduling": "Cordoned"})
        admission = peer.call("Node.WorkAdmission.Get", {})["reference"]
        peer.call("Node.WorkAdmission.Set", dict(expected_resource_version=admission["version"],
                                                mode="Draining", reason=private_reason))
        expect("Cordoned", "Draining", False)

        peer.call("Task.Cancel", dict(id=blocker, expected_resource_version=waiting["task_revision"]))
        expect("Cordoned", "Draining", True)
        controller.stop(signal.SIGKILL)
        controller.start()
        self.assertEqual(controller.call("Cluster.Member.Get", {"id": member["reference"]["resource_id"]}), member)


    def test_retained_compatibility_evidence_survives_rotation_restart_and_withdrawal(self):
        controller, controller_key = self.node()
        peer, peer_key = self.node()
        cluster = controller.call("Cluster.Controller.Initialize", {"credential": controller_key["reference"]})
        offer, receipt = self.exchange(controller, peer, controller_key, peer_key, cluster)
        method = "Cluster.Member.ExportCompatibilityEvidence"
        member = controller.call("Cluster.Member.Enroll", dict(
            controller=cluster["reference"], confirmation=receipt["reference"]))
        self.denied(controller, method, {"member": member["reference"]}, "NotFound")
        signed = peer.call("Node.Credential.ProfileForCluster", dict(
            offer=offer, cluster=cluster, controller=controller_key))
        recorded = controller.call("Cluster.Member.RecordCompatibility", dict(
            member=member["reference"], controller=cluster["reference"],
            confirmation=receipt["reference"], signed=signed))
        exact = {"member": recorded["reference"]}
        self.assertNotIn("compatibility_proof", recorded)
        self.denied(controller, method, {"member": member["reference"]}, "PreconditionFailed")
        agent, _ = controller.agent(["resource.read"])
        self.denied(controller, method, exact, "PermissionDenied", agent["token"])

        path = controller.base / "recorded-member.json"
        path.write_text(json.dumps(recorded))
        exported = controller.cli(controller.witness / "owner.token", "cluster-member",
                                  "compatibility-evidence", str(path))
        self.assertEqual(exported["member"], exact["member"])
        self.assertEqual(exported["compatibility"], recorded["compatibility"])
        self.assertEqual(exported["proof"], signed["proof"])
        join = controller.call("Cluster.JoinChallenge.ExportEvidence", {"challenge": receipt["reference"]})
        self.assertEqual(exported["join"], join)

        for node, key in ((controller, controller_key), (peer, peer_key)):
            node.call("Node.Credential.Rotate", {"expected_version": key["reference"]["version"]})
        controller.stop(signal.SIGKILL)
        controller.start()
        self.assertEqual(controller.call(method, exact), exported)
        left = controller.call("Cluster.Member.Withdraw", exact)
        self.denied(controller, method, exact, "PreconditionFailed")
        evidence = controller.call(method, {"member": left["reference"]})
        self.assertEqual(evidence, dict(exported, member=left["reference"]))

        verify = [*controller.daemon, "verify", "--scratch-dir", controller.base]
        controller.stop()
        self.assertEqual(json.loads(subprocess.check_output(verify, timeout=20))["witness"], "Confirmed")
        controller.start()
        resource = left["reference"]["resource_id"]
        with closing(sqlite3.connect(controller.state / "state.db")) as conn, conn:
            revision, stored = conn.execute("SELECT rev, body FROM current WHERE id=?", (resource,)).fetchone()
            body = json.loads(stored)
            signature = body["compatibility_proof"]["signature"]
            body["compatibility_proof"]["signature"] = ("A" if signature[0] != "A" else "B") + signature[1:]
            encoded = json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
            conn.execute("UPDATE versions SET body=? WHERE id=? AND rev=?", (encoded, resource, revision))
        changed = dict(left["reference"], digest="sha256:" + hashlib.sha256(encoded.encode()).hexdigest())
        self.denied(controller, method, {"member": changed}, "RecoveryRequired")
        controller.stop()
        invalid = subprocess.run(verify, capture_output=True, text=True, timeout=20)
        self.assertNotEqual(invalid.returncode, 0)
        self.assertIn("stored Member compatibility evidence failed verification", invalid.stderr)

        with closing(sqlite3.connect(controller.state / "state.db")) as conn, conn:
            body = json.loads(stored)
            body["compatibility"]["confirmation_sequence"] = "0"
            encoded = json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
            conn.execute("UPDATE versions SET body=? WHERE id=? AND rev=?", (encoded, resource, revision))
        invalid = subprocess.run(verify, capture_output=True, text=True, timeout=20)
        self.assertNotEqual(invalid.returncode, 0)
        self.assertIn("stored compatibility disagrees with its historical", invalid.stderr)


    @unittest.skipUnless(os.getenv("PSIOS_TEST_PREVIOUS_CLUSTER_PROFILE_BIN_DIR"),
                         "requires exact format 160 Core binaries")
    def test_upgraded_member_keeps_the_old_digest_and_retains_new_signatures(self):
        from cluster_profile_upgrade import current_format, upgrade

        previous = os.environ["PSIOS_TEST_PREVIOUS_CLUSTER_PROFILE_BIN_DIR"]
        controller, controller_key = self.node(previous)
        peer, peer_key = self.node(previous)
        cluster = controller.call("Cluster.Controller.Initialize", {"credential": controller_key["reference"]})
        export = "Cluster.Member.ExportCompatibilityEvidence"

        def observation():
            offer, receipt = self.exchange(controller, peer, controller_key, peer_key, cluster)
            signed = peer.call("Node.Credential.ProfileForCluster", dict(
                offer=offer, cluster=cluster, controller=controller_key))
            return dict(controller=cluster["reference"], confirmation=receipt["reference"], signed=signed)

        original = observation()
        member = controller.call("Cluster.Member.Enroll", {
            "controller": original["controller"], "confirmation": original["confirmation"],
        })
        record = "Cluster.Member.RecordCompatibility"
        request = dict(original, member=member["reference"])
        recorded = controller.call(record, request)
        current = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug"))
        upgrade(controller, current, previous_format=160, next_format=current_format(current, 161))
        self.assertEqual(controller.call(record, request), recorded)
        self.denied(controller, export, {"member": recorded["reference"]}, "UnsupportedCapability")
        fresh = observation()
        updated = controller.call(record, dict(fresh, member=recorded["reference"]))
        evidence = controller.call(export, {"member": updated["reference"]})
        self.assertEqual(evidence["proof"], fresh["signed"]["proof"])
        self.assertEqual(evidence["compatibility"], updated["compatibility"])


if __name__ == "__main__":
    unittest.main()
