"""Upgrade real Cluster authentication and membership records through three Core formats."""
import argparse
from contextlib import ExitStack
import json
from pathlib import Path
import signal
import subprocess

from support import Failure, Node


def node_id(node):
    return node.call("Node.Get", {})["reference"]["resource_id"]


def verify(node):
    return json.loads(subprocess.check_output(
        [*node.daemon, "verify", "--scratch-dir", node.base], timeout=25))


def upgrade(node, binaries, previous_format, next_format, identity):
    old_writer = node.daemon.copy()
    node.stop(signal.SIGKILL)
    node.binaries = binaries.resolve()
    node.daemon[0] = str(node.binaries / "psiosd")
    before = verify(node)
    assert (before["node_id"], before["database_format"], before["migration_required"]) == (
        identity, previous_format, True), before
    node.start()
    assert node_id(node) == identity
    node.stop()
    after = verify(node)
    assert (after["node_id"], after["database_format"], after["migration_required"]) == (
        identity, next_format, False), after
    head = (node.witness / "head").read_bytes()
    refused = subprocess.run([*old_writer, "serve"], capture_output=True, timeout=15)
    assert refused.returncode != 0 and b"SchemaVersionUnsupported" in refused.stderr, refused
    assert (node.witness / "head").read_bytes() == head
    node.start()


def authenticate(controller, peer, cluster, controller_key, peer_key):
    challenge = controller.call("Cluster.JoinChallenge.Prepare", {
        "controller": cluster["reference"], "credential": peer_key, "ttl_seconds": 120,
    })
    reference = {"challenge": challenge["reference"]}
    offer = controller.call("Cluster.JoinChallenge.Attest", reference)
    proof = peer.call("Node.Credential.ProveForCluster", {
        "offer": offer, "cluster": cluster, "controller": controller_key,
    })
    receipt = controller.call("Cluster.JoinChallenge.Confirm", dict(reference, signed=proof, offer=offer))
    assert receipt["lifecycle"] == "Consumed" and "offer_digest" in receipt["confirmation"], receipt
    return receipt


def original_receipt(controller, receipt):
    return controller.call("Cluster.JoinChallenge.Get", {"id": receipt["reference"]["resource_id"]})


def enroll(controller, cluster, receipt):
    return controller.call("Cluster.Member.Enroll", {
        "controller": cluster["reference"], "confirmation": receipt["reference"],
    })


def exercise(first, membership, transcript):
    with ExitStack() as cleanup:
        controller = Node(first)
        cleanup.callback(controller.close)
        peer = Node(transcript)
        cleanup.callback(peer.close)
        identity = node_id(controller)
        controller_key = controller.call("Node.Credential.Rotate", {})
        peer_key = peer.call("Node.Credential.Rotate", {})
        cluster = controller.call("Cluster.Controller.Initialize", {"credential": controller_key["reference"]})
        task_id = controller.submit("system.status", {})
        task = controller.wait(task_id)
        assert task["lifecycle"] == "Succeeded", task
        artifact, = task["result"]["artifact_refs"]
        saved = controller.call("Artifact.Read", {"reference": artifact})
        first_receipt = authenticate(controller, peer, cluster, controller_key, peer_key)

        upgrade(controller, membership, 156, 157, identity)
        assert original_receipt(controller, first_receipt) == first_receipt
        joining = enroll(controller, cluster, first_receipt)
        assert joining["lifecycle"] == "Joining" and joining["node_id"] == peer_key["node_id"]
        second_receipt = authenticate(controller, peer, cluster, controller_key, peer_key)

        upgrade(controller, transcript, 157, 158, identity)
        assert controller.call("Task.Get", {"id": task_id}) == task
        assert controller.call("Artifact.Read", {"reference": artifact}) == saved
        assert controller.call("Cluster.Controller.Get", {}) == cluster
        assert enroll(controller, cluster, first_receipt) == joining
        for receipt in (first_receipt, second_receipt):
            assert original_receipt(controller, receipt) == receipt
            try:
                controller.call("Cluster.JoinChallenge.ExportEvidence", {"challenge": receipt["reference"]})
            except Failure as error:
                assert error.code == "UnsupportedCapability", error
            else:
                raise AssertionError("pre-upgrade confirmation returned a transcript it had never stored")

        left = controller.call("Cluster.Member.Withdraw", {"member": joining["reference"]})
        assert left["lifecycle"] == "Left"
        assert enroll(controller, cluster, first_receipt) == left
        third_receipt = authenticate(controller, peer, cluster, controller_key, peer_key)
        evidence = controller.call("Cluster.JoinChallenge.ExportEvidence", {"challenge": third_receipt["reference"]})
        assert evidence["confirmation"] == third_receipt["confirmation"]
        assert evidence["transcript"]["cluster"] == cluster
        fresh = enroll(controller, cluster, third_receipt)
        assert fresh["lifecycle"] == "Joining" and fresh["reference"]["resource_id"] != left["reference"]["resource_id"]
        print("Formats 156, 157 and 158 preserved the exact Cluster, receipts, Member, Task and Artifact.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--format-156", type=Path, required=True)
    parser.add_argument("--format-157", type=Path, required=True)
    parser.add_argument("--format-158", type=Path, required=True)
    args = parser.parse_args()
    exercise(args.format_156, args.format_157, args.format_158)
