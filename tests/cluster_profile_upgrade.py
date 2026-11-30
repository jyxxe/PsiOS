"""Keep real signed Cluster profiles compatible across Core formats 159 and 160."""
import argparse
from contextlib import ExitStack
import json
from pathlib import Path
import signal
import subprocess

from support import Node


def verify(node):
    result = subprocess.check_output([*node.daemon, "verify", "--scratch-dir", node.base], timeout=30)
    return json.loads(result)


def current_format(binaries, minimum):
    node = Node(binaries)
    try:
        node.stop()
        observed = verify(node)
        version = observed["database_format"]
        assert type(version) is int and version >= minimum, observed
        assert (observed["witness"], observed["migration_required"]) == ("Confirmed", False), observed
        return version
    finally:
        node.close()


def upgrade(node, binaries, previous_format=159, next_format=160):
    old_daemon = node.daemon.copy()
    identity = node.call("Node.Get", {})["reference"]["resource_id"]
    node.stop(signal.SIGKILL)
    node.binaries = binaries.resolve()
    node.daemon[0] = str(node.binaries / "psiosd")
    before = verify(node)
    assert (before["database_format"], before["migration_required"]) == (previous_format, True), before
    node.start()
    assert node.call("Node.Get", {})["reference"]["resource_id"] == identity
    node.stop()
    after = verify(node)
    assert (after["database_format"], after["witness"], after["migration_required"]) == (
        next_format, "Confirmed", False), after
    head_path = node.witness / "head"
    previous_head = head_path.read_bytes()
    failed = subprocess.run([*old_daemon, "serve"], capture_output=True, timeout=15)
    assert failed.returncode and b"SchemaVersionUnsupported" in failed.stderr, failed
    assert head_path.read_bytes() == previous_head
    node.start()


def exercise(previous, current):
    source_format = current_format(previous, 159)
    target_format = current_format(current, 160)
    assert target_format > source_format, (source_format, target_format)
    with ExitStack() as cleanup:
        controller = Node(previous)
        cleanup.callback(controller.close)
        peer = Node(previous)
        cleanup.callback(peer.close)
        controller_key = controller.call("Node.Credential.Rotate", {})
        peer_key = peer.call("Node.Credential.Rotate", {})
        cluster = controller.call("Cluster.Controller.Initialize", {"credential": controller_key["reference"]})
        cluster_ref = cluster["reference"]

        def signed_profile():
            challenge = controller.call("Cluster.JoinChallenge.Prepare", {
                "controller": cluster_ref, "credential": peer_key, "ttl_seconds": 120,
            })
            reference = {"challenge": challenge["reference"]}
            offer = controller.call("Cluster.JoinChallenge.Attest", reference)
            request = {"offer": offer, "cluster": cluster, "controller": controller_key}
            proof = peer.call("Node.Credential.ProveForCluster", request)
            receipt = controller.call("Cluster.JoinChallenge.Confirm", dict(reference, signed=proof, offer=offer))
            profile = peer.call("Node.Credential.ProfileForCluster", request)
            return receipt["reference"], profile

        def record(member, receipt, profile):
            return controller.call("Cluster.Member.RecordCompatibility", {
                "member": member["reference"], "controller": cluster_ref,
                "confirmation": receipt, "signed": profile,
            })

        receipt, legacy = signed_profile()
        assert "work_availability" not in legacy["profile"]
        member = controller.call("Cluster.Member.Enroll", {"controller": cluster_ref, "confirmation": receipt})
        stored = record(member, receipt, legacy)
        pending_receipt, pending_profile = signed_profile()
        assert "work_availability" not in pending_profile["profile"]

        upgrade(controller, current, source_format, target_format)
        member_id = {"id": member["reference"]["resource_id"]}
        assert controller.call("Cluster.Member.Get", member_id) == stored
        assert record(member, receipt, legacy) == stored
        accepted = record(stored, pending_receipt, pending_profile)
        assert accepted["compatibility"]["profile"] == pending_profile["profile"]

        upgrade(peer, current, source_format, target_format)
        fresh_receipt, fresh_profile = signed_profile()
        assert fresh_profile["profile"]["work_availability"]["node_revision"] == peer.call("Node.Get", {})["reference"]
        updated = record(accepted, fresh_receipt, fresh_profile)
        assert updated["compatibility"]["profile"] == fresh_profile["profile"]
        assert updated["lifecycle"] == "Joining"
        print("Both Core formats verified old signatures, preserved the Member and rejected the previous writer.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--previous", type=Path, required=True)
    parser.add_argument("--current", type=Path, required=True)
    args = parser.parse_args()
    exercise(args.previous, args.current)
