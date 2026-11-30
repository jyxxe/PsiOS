"""Verify real Node keys with OpenSSL and exercise the local credential lifecycle."""
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import unittest

from support import Failure, Node, target


@unittest.skipUnless(shutil.which("openssl"), "requires OpenSSL for independent signature verification")
class NodeCredentials(unittest.TestCase):
    def node(self):
        node = Node()
        self.addCleanup(node.close)
        return node

    def denied(self, node, method, request, code, token=None):
        with self.assertRaises(Failure) as error:
            node.call("Node.Credential." + method, request, token)
        self.assertEqual(error.exception.code, code)

    def verified(self, node, public, signed, changes=None):
        proof = dict(signed["proof"], **(changes or {}))
        key = node.base / "node-public.der"
        message = node.base / "node-proof.json"
        signature = node.base / "node-proof.sig"
        key.write_bytes(bytes.fromhex("302a300506032b6570032100") + base64.b64decode(public))
        message.write_text(json.dumps(proof, sort_keys=True, ensure_ascii=False, separators=(",", ":")))
        signature.write_bytes(base64.b64decode(signed["signature"]))
        result = subprocess.run(["openssl", "pkeyutl", "-verify", "-pubin", "-keyform", "DER", "-inkey", key,
                                 "-rawin", "-in", message, "-sigfile", signature],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
        return result.returncode == 0

    def test_distinct_nodes_sign_pinned_challenges_and_rotate_without_double_commit(self):
        first, second = self.node(), self.node()
        self.denied(first, "Get", {}, "NotFound")
        binding = first.call("Node.Credential.Rotate", {"expected_version": None})
        peer = second.call("Node.Credential.Rotate", {"expected_version": None})
        self.assertEqual(binding["node_id"], first.call("Node.Get", {})["reference"]["resource_id"])
        self.assertNotEqual(binding["node_id"], peer["node_id"])
        self.assertNotEqual(binding["public_key"], peer["public_key"])
        self.assertEqual((binding["generation"], binding["algorithm"], binding["lifecycle"]), (1, "Ed25519", "Active"))
        challenge = dict(credential=binding["reference"], audience="qa-cluster-authority", challenge=os.urandom(32).hex())
        signed = first.call("Node.Credential.Prove", challenge)
        self.assertEqual(signed["proof"], dict(challenge, node_id=binding["node_id"], domain="psios/node-join-proof/1"))
        self.assertTrue(self.verified(first, binding["public_key"], signed))
        self.assertFalse(self.verified(first, binding["public_key"], signed, {"audience": "other-cluster"}))
        self.assertFalse(self.verified(first, peer["public_key"], signed))
        self.denied(first, "Prove", dict(challenge, challenge="f" * 63), "InvalidArgument")
        self.denied(first, "Prove", dict(challenge, credential=peer["reference"]), "PreconditionFailed")
        agent = first.call("Agent.Register", {"name": "credential-reader", "peer_uid": os.getuid()})
        self.denied(first, "Prove", challenge, "PermissionDenied", agent["token"])

        first.stop(signal.SIGKILL)
        first.start()
        self.assertEqual(first.call("Node.Credential.Get", {}), binding)
        self.assertEqual(first.call("Node.Credential.Prove", challenge), signed)

        def rotate():
            try:
                return first.call("Node.Credential.Rotate", {"expected_version": binding["reference"]["version"]})
            except Failure as error:
                return error.code

        with ThreadPoolExecutor(2) as threads:
            results = list(threads.map(lambda _: rotate(), range(2)))
        [rotated] = [result for result in results if isinstance(result, dict)]
        self.assertIn("PreconditionFailed", results)
        self.assertEqual(rotated["generation"], 2)
        self.assertNotEqual(rotated["public_key"], binding["public_key"])
        self.denied(first, "Prove", challenge, "PreconditionFailed")
        renewed = first.call("Node.Credential.Prove", dict(challenge, credential=rotated["reference"]))
        self.assertTrue(self.verified(first, rotated["public_key"], renewed))
        self.assertFalse(self.verified(first, binding["public_key"], renewed))

    def test_vault_payload_is_reserved_and_revocation_survives_restart(self):
        node = self.node()
        credential = node.call("Node.Credential.Rotate", {})
        reference = credential["reference"]
        for method, params in (("Secret.Rotate", dict(target(reference), value="replacement")),
                               ("Secret.Revoke", target(reference))):
            with self.assertRaises(Failure) as refused:
                node.call(method, params)
            self.assertEqual(refused.exception.code, "PermissionDenied")
        mac = node.wait(node.submit("secret.mac", {"secret_id": reference["resource_id"], "message": "qa"}))
        self.assertEqual((mac["lifecycle"], mac["conditions"][0]["type"]), ("Failed", "PermissionDenied"))
        with closing(sqlite3.connect(node.state / "state.db")) as conn:
            self.assertEqual(conn.execute("SELECT length(nonce), length(ciphertext) FROM secrets WHERE id=?",
                                          (reference["resource_id"],)).fetchall(), [(12, 60)])
        revoked = node.call("Node.Credential.Revoke", {"expected_version": reference["version"]})
        self.assertEqual(revoked["lifecycle"], "Revoked")
        with closing(sqlite3.connect(node.state / "state.db")) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM secrets WHERE id=?",
                                          (reference["resource_id"],)).fetchone(), (0,))
        node.stop(signal.SIGKILL)
        node.start()
        self.assertEqual(node.call("Node.Credential.Get", {}), revoked)
        self.denied(node, "Prove", dict(credential=revoked["reference"], audience="qa-cluster", challenge=os.urandom(32).hex()),
                    "PreconditionFailed")
        active = node.call("Node.Credential.Rotate", {"expected_version": revoked["reference"]["version"]})
        self.assertEqual((active["generation"], active["lifecycle"]), (2, "Active"))

    def test_public_key_mismatch_never_returns_a_signature(self):
        node = self.node()
        credential = node.call("Node.Credential.Rotate", {})
        reference = credential["reference"]
        verify = [*node.daemon, "verify", "--scratch-dir", str(node.base)]
        node.stop()
        healthy = json.loads(subprocess.check_output(verify, timeout=15))
        self.assertEqual(healthy["witness"], "Confirmed")
        node.start()
        with closing(sqlite3.connect(node.state / "state.db")) as conn, conn:
            revision, current = conn.execute("SELECT rev, body FROM current WHERE id=?",
                                             (reference["resource_id"],)).fetchone()
            body = json.loads(current)
            body["public_key"] = base64.b64encode(os.urandom(32)).decode()
            encoded = json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
            conn.execute("UPDATE versions SET body=? WHERE id=? AND rev=?",
                         (encoded, reference["resource_id"], revision))
        damaged = dict(reference, digest="sha256:" + hashlib.sha256(encoded.encode()).hexdigest())
        challenge = dict(credential=damaged, audience="qa-cluster", challenge=os.urandom(32).hex())
        self.denied(node, "Prove", challenge, "RecoveryRequired")
        node.stop()
        inspected = subprocess.run(verify, capture_output=True, text=True, timeout=15)
        self.assertNotEqual(inspected.returncode, 0)
        self.assertIn("RecoveryRequired", inspected.stderr)
        self.assertIn("public key disagrees with the vault", inspected.stderr)


if __name__ == "__main__":
    unittest.main()
