"""Exercise real cluster-scoped challenges and controller key changes."""
import json
import signal
import unittest

from support import Failure, Node


class ClusterController(unittest.TestCase):
    def setUp(self):
        self.controller = Node()
        self.addCleanup(self.controller.close)
        self.peer = Node()
        self.addCleanup(self.peer.close)
        self.peer_key = self.peer.call("Node.Credential.Rotate", {})

    def denied(self, method, params, code, token=None):
        with self.assertRaises(Failure) as error:
            self.controller.call(method, params, token)
        self.assertEqual(error.exception.code, code)

    def test_real_cluster_binding_stays_stable_and_rejects_stale_issued_proofs(self):
        owner = self.controller
        token = owner.witness / "owner.token"
        initialize = "Cluster.Controller.Initialize"
        rebind = "Cluster.Controller.RebindCredential"
        read = "Cluster.Controller.Get"
        prepare = "Cluster.JoinChallenge.Prepare"
        confirm = "Cluster.JoinChallenge.Confirm"
        cancel = "Cluster.JoinChallenge.Cancel"
        self.denied(read, {}, "NotFound")
        self.denied(initialize, {"credential": self.peer_key["reference"]}, "PreconditionFailed")
        key = owner.call("Node.Credential.Rotate", {})
        actor, _ = owner.agent(["task.read"])
        self.denied(initialize, {"credential": key["reference"]}, "PermissionDenied", actor["token"])
        local_file = owner.base / "local-key.json"
        local_file.write_text(json.dumps(key))
        binding = owner.cli(token, "cluster-controller", "initialize", str(local_file))
        self.assertEqual(binding["controller_node"], key["node_id"])
        self.assertEqual(binding["lifecycle"], "Active")
        self.assertEqual(binding["mode"], "SingleController")
        self.assertNotEqual(binding["cluster_id"], key["node_id"])
        self.denied(initialize, {"credential": key["reference"]}, "Conflict")
        self.denied(read, {}, "PermissionDenied", actor["token"])

        def proof(challenge):
            fields = {key: challenge[key] for key in ("credential", "audience", "challenge")}
            return self.peer.call("Node.Credential.Prove", fields)

        input_params = dict(controller=binding["reference"], credential=self.peer_key, ttl_seconds=120)
        controller_file = owner.base / "controller.json"
        controller_file.write_text(json.dumps(binding))
        peer_file = owner.base / "peer.json"
        peer_file.write_text(json.dumps(self.peer_key))
        pending = owner.cli(token, "cluster-join-challenge", "prepare", str(peer_file),
                            "--controller", str(controller_file), "--ttl-seconds", "120")
        self.assertEqual(pending["audience"], binding["cluster_id"])
        self.assertEqual(pending["controller"], binding["reference"])
        original_proof = proof(pending)
        signed = dict(challenge=pending["reference"], signed=original_proof)

        rotated = owner.call("Node.Credential.Rotate", {"expected_version": key["reference"]["version"]})
        self.assertEqual(owner.call(read, {})["lifecycle"], "RebindRequired")
        self.denied(confirm, signed, "PreconditionFailed")
        self.denied(prepare, input_params, "PreconditionFailed")
        self.denied(rebind, dict(controller=binding["reference"], credential=key["reference"]), "PreconditionFailed")
        local_file.write_text(json.dumps(rotated))
        replacement = owner.cli(token, "cluster-controller", "rebind", "--controller", str(controller_file),
                                "--credential", str(local_file))
        self.assertEqual(replacement["lifecycle"], "Active")
        self.assertEqual(replacement["cluster_id"], binding["cluster_id"])
        self.assertNotEqual(replacement["reference"], binding["reference"])
        self.denied(confirm, signed, "PreconditionFailed")
        self.assertEqual(owner.call(cancel, {"challenge": pending["reference"]})["lifecycle"], "Cancelled")

        valid = owner.call(prepare, dict(input_params, controller=replacement["reference"]))
        self.denied(confirm, dict(challenge=valid["reference"], signed=original_proof), "PreconditionFailed")
        confirmed = owner.call(confirm, dict(challenge=valid["reference"], signed=proof(valid)))
        self.assertEqual(confirmed["lifecycle"], "Consumed")
        owner.stop(signal.SIGKILL)
        owner.start()
        self.assertEqual(owner.cli(token, "cluster-controller", "get"), replacement)
        self.assertEqual(owner.call("Cluster.JoinChallenge.Get", {"id": valid["reference"]["resource_id"]}), confirmed)


if __name__ == "__main__":
    unittest.main()
