"""Check distinct identities and a persistent join proof on two native UEFI guests."""
import argparse
import json
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import time

from native_disk import REPO, boot, check_clean_shutdown, check_machine_identity, check_state, password, sha


def write_json(console, name, value):
    data = shlex.quote(json.dumps(value, separators=(",", ":")))
    console.run(f"umask 077; printf '%s' {data} > {shlex.quote(name)}")


def poweroff(console, administrator):
    console.send("exit")
    console.login("root", administrator)
    console.send("poweroff")
    serial = console.until(b"Power down", timeout=45)
    assert b"PsiOS shutdown could not close" not in serial
    assert console.vm.wait(20) == 0


def exchange_proof(controller, peer, challenge, name, authenticated):
    challenge_file = f"{name}.json"
    proof_file = f"{name}-proof.json"
    write_json(controller, challenge_file, challenge)
    if authenticated:
        offer_file = f"{name}-offer.json"
        offer = json.loads(controller.run(f"psiosctl cluster-join-challenge attest {challenge_file}"))
        assert offer["challenge"] == challenge
        for console in (controller, peer):
            write_json(console, offer_file, offer)
        prove = (f"psiosctl node-credential prove-from-cluster {offer_file} "
                 "--cluster controller.json --controller-key controller-key.json")
        confirm = f"psiosctl cluster-join-challenge confirm-offer --offer {offer_file} --proof {proof_file}"
    else:
        write_json(peer, challenge_file, challenge)
        prove = f"psiosctl node-credential prove {challenge_file}"
        confirm = f"psiosctl cluster-join-challenge confirm --challenge {challenge_file} --proof {proof_file}"
    controller.run(f"! {prove} >/dev/null 2>&1")
    proof = json.loads(peer.run(prove))
    write_json(controller, proof_file, proof)
    return confirm


def exercise(args, work):
    operator, operator_hash = password(work, "operator.hash")
    administrator, administrator_hash = password(work, "root.hash")
    factory = work / "factory.raw"
    receipt = json.loads(subprocess.check_output([
        sys.executable, args.installer.resolve(), factory, "--kernel-iso", args.kernel_iso,
        "--core-archive", args.archive, "--core-sha256", sha(args.archive),
        "--console-hash", operator_hash, "--root-console-hash", administrator_hash,
    ], timeout=180))
    factory_digest = sha(factory)
    assert factory_digest == receipt["initial_image_sha256"]

    guests = [work / name for name in ("controller", "peer")]
    for guest in guests:
        guest.mkdir()
        shutil.copyfile(args.ovmf_dir / "OVMF_CODE_4M.fd", guest / "code.fd")
        shutil.copyfile(args.ovmf_dir / "OVMF_VARS_4M.fd", guest / "vars.fd")
        subprocess.run(["cp", "--sparse=always", factory, guest / "disk.raw"], check=True, timeout=120)
        assert sha(guest / "disk.raw") == factory_digest
    controller, peer = guests

    with boot(controller, controller / "disk.raw", pace_commands=True) as first, \
            boot(peer, peer / "disk.raw", pace_commands=True) as second:
        first.login("psios", operator)
        second.login("psios", operator)
        first_node, _, _, first_boot = check_state(first)
        second_node, _, _, second_boot = check_state(second)
        assert first_node != second_node
        assert check_machine_identity(first) != check_machine_identity(second)
        keys = []
        for console, node in ((first, first_node), (second, second_node)):
            console.run("! psiosctl node-credential get >/dev/null 2>&1")
            credential = json.loads(console.run("psiosctl node-credential rotate"))
            assert credential["node_id"] == node and credential["generation"] == 1
            keys.append(credential)
        assert keys[0]["public_key"] != keys[1]["public_key"]

        write_json(first, "peer.json", keys[1])
        prepare = "psiosctl cluster-join-challenge prepare peer.json --ttl-seconds 120"
        audience = first_node
        if args.authenticated_offer:
            write_json(first, "controller-key.json", keys[0])
            identity = json.loads(first.run("psiosctl cluster-controller initialize controller-key.json"))
            assert identity["controller_node"] == first_node
            audience = identity["cluster_id"]
            write_json(second, "controller-key.json", keys[0])
            for console in (first, second):
                write_json(console, "controller.json", identity)
            prepare += " --controller controller.json"
        challenge = json.loads(first.run(prepare))
        assert challenge["peer_node_id"] == second_node and challenge["audience"] == audience
        confirm = exchange_proof(first, second, challenge, "challenge", args.authenticated_offer)
        accepted = json.loads(first.run(confirm))
        assert accepted["lifecycle"] == "Consumed"
        assert accepted["confirmation"]["challenge_ref"] == challenge["reference"]
        assert ("offer_digest" in accepted["confirmation"]) == args.authenticated_offer

        member = None
        evidence = None
        compatibility_evidence = None
        enroll = "psiosctl cluster-member enroll --controller controller.json --confirmation confirmed.json"
        evidence_command = "psiosctl cluster-join-challenge evidence confirmed.json"
        if args.member_enrollment or args.export_transcript:
            write_json(first, "confirmed.json", accepted)
        if args.export_transcript:
            evidence = json.loads(first.run(evidence_command))
            assert evidence["confirmation"] == accepted["confirmation"]
            assert evidence["transcript"]["controller"] == keys[0]
            assert evidence["transcript"]["peer"] == keys[1]
        if args.member_enrollment:
            member = json.loads(first.run(enroll))
            assert member["lifecycle"] == "Joining"
            assert member["node_id"] == second_node and member["confirmation"] == accepted["reference"]
            write_json(first, "member.json", member)
            if args.signed_compatibility:
                signed = json.loads(second.run(
                    "psiosctl node-credential profile-from-cluster challenge-offer.json "
                    "--cluster controller.json --controller-key controller-key.json"))
                profile = signed["profile"]
                assert profile["boot_id"] == second_boot and profile["platform"] == "linux"
                assert profile["architecture"] == second.run("uname -m").strip()
                if args.signed_work_availability:
                    availability = profile["work_availability"]
                    node_status = json.loads(second.run("printf '{}' | psiosctl call Node.Get"))
                    admission = json.loads(second.run("psiosctl node-work-admission"))
                    assert availability["node_revision"] == node_status["reference"]
                    assert availability["admission_revision"] == admission["reference"]
                    assert (availability["scheduling"], availability["admission"], availability["ordinary_queue_has_capacity"]) == (
                        node_status["state"]["scheduling"], admission["admission"]["mode"], True)
                write_json(first, "profile.json", signed)
                record = ("psiosctl cluster-member record-compatibility --member member.json "
                          "--controller controller.json --confirmation confirmed.json --profile profile.json")
                member = json.loads(first.run(record))
                assert member["lifecycle"] == "Joining" and member["compatibility"]["verdict"] == "Compatible"
                assert member["compatibility"]["profile"] == profile
                write_json(first, "compatible-member.json", member)
                if args.export_compatibility_evidence:
                    compatibility_command = "psiosctl cluster-member compatibility-evidence"
                    compatibility_evidence = json.loads(first.run(compatibility_command + " compatible-member.json"))
                    assert compatibility_evidence["member"] == member["reference"]
                    assert compatibility_evidence["compatibility"]["profile"] == profile
                    assert compatibility_evidence["proof"] == signed["proof"]
                    assert compatibility_evidence["join"]["confirmation"] == accepted["confirmation"]

        pending_started = time.monotonic()
        pending = json.loads(first.run(prepare))
        pending_confirm = exchange_proof(first, second, pending, "pending", args.authenticated_offer)
        poweroff(second, administrator)
        poweroff(first, administrator)

    for guest in guests:
        check_clean_shutdown(guest / "disk.raw")
    with boot(controller, controller / "disk.raw", pace_commands=True) as restarted:
        restarted.login("psios", operator)
        assert restarted.run("cat /proc/sys/kernel/random/boot_id") != first_boot
        assert json.loads(restarted.run("psiosctl node-credential get")) == keys[0]
        assert json.loads(restarted.run(confirm)) == accepted
        pending_id = shlex.quote(pending["reference"]["resource_id"])
        expired = json.loads(restarted.run(f"psiosctl cluster-join-challenge get {pending_id}"))
        assert time.monotonic() - pending_started < 115, "test exceeded the original challenge's validity window"
        assert expired["lifecycle"] == "Expired"
        error = restarted.run(f"output=$({pending_confirm} 2>&1) && exit 1; printf '%s' \"$output\"")
        assert "DeadlineExceeded" in error
        if evidence is not None:
            assert json.loads(restarted.run(evidence_command)) == evidence
        if member is not None:
            member_id = shlex.quote(member["reference"]["resource_id"])
            assert json.loads(restarted.run(f"psiosctl cluster-member get {member_id}")) == member
            member_file = "member.json"
            if args.signed_compatibility:
                assert json.loads(restarted.run(record)) == member
                if compatibility_evidence is not None:
                    assert json.loads(restarted.run(compatibility_command + " compatible-member.json")) == compatibility_evidence
                member_file = "compatible-member.json"
            left = json.loads(restarted.run(f"psiosctl cluster-member withdraw {member_file}"))
            assert left["lifecycle"] == "Left"
            if compatibility_evidence is not None:
                write_json(restarted, "withdrawn-member.json", left)
                last = json.loads(restarted.run(compatibility_command + " withdrawn-member.json"))
                assert last == dict(compatibility_evidence, member=left["reference"])
            assert json.loads(restarted.run(enroll)) == left
            listed = json.loads(restarted.run("psiosctl cluster-member list --limit 1"))
            assert listed["items"] == [left] and listed["next_after_id"] is None
        poweroff(restarted, administrator)
    check_clean_shutdown(controller / "disk.raw")
    assert sha(factory) == factory_digest
    print("Both native guests kept distinct identities. Reboot recovered the consumed receipt and expired the pending proof.")
    if args.member_enrollment:
        print("The native Member persisted across reboot and the withdrawn record resisted replay.")
    if args.export_transcript:
        print("The exact historical signed transcript remained exportable after native reboot.")
    if args.signed_compatibility:
        print("A real Worker profile matched its boot and platform. Native restart preserved the signed compatibility decision.")
    if args.signed_work_availability:
        print("The signed Worker revisions and local admission state agreed with the installed guest.")
    if args.export_compatibility_evidence:
        print("The exact Worker compatibility signature remained verifiable after native reboot and withdrawal.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kernel-iso", type=Path, required=True)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--authenticated-offer", action="store_true")
    parser.add_argument("--member-enrollment", action="store_true")
    parser.add_argument("--export-transcript", action="store_true")
    parser.add_argument("--signed-compatibility", action="store_true")
    parser.add_argument("--signed-work-availability", action="store_true")
    parser.add_argument("--export-compatibility-evidence", action="store_true")
    parser.add_argument("--ovmf-dir", type=Path, default=Path("/usr/share/OVMF"))
    parser.add_argument("--installer", type=Path, default=REPO / "images/native/create.py")
    args = parser.parse_args()
    if (args.member_enrollment or args.export_transcript) and not args.authenticated_offer:
        parser.error("member enrollment and transcript export require --authenticated-offer")
    if args.signed_compatibility and not args.member_enrollment:
        parser.error("signed compatibility requires --member-enrollment")
    if args.signed_work_availability and not args.signed_compatibility:
        parser.error("signed work availability requires --signed-compatibility")
    if args.export_compatibility_evidence and not args.signed_compatibility:
        parser.error("compatibility evidence export requires --signed-compatibility")
    with tempfile.TemporaryDirectory(prefix="psios-native-join-") as directory:
        exercise(args, Path(directory))
