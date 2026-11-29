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
        second_node, _, _, _ = check_state(second)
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
        challenge = json.loads(first.run("psiosctl cluster-join-challenge prepare peer.json --ttl-seconds 120"))
        assert challenge["peer_node_id"] == second_node and challenge["audience"] == first_node
        for console in (first, second):
            write_json(console, "challenge.json", challenge)
        first.run("! psiosctl node-credential prove challenge.json >/dev/null 2>&1")
        proof = json.loads(second.run("psiosctl node-credential prove challenge.json"))
        write_json(first, "proof.json", proof)
        confirm = "psiosctl cluster-join-challenge confirm --challenge challenge.json --proof proof.json"
        accepted = json.loads(first.run(confirm))
        assert accepted["lifecycle"] == "Consumed"
        assert accepted["confirmation"]["challenge_ref"] == challenge["reference"]

        pending_started = time.monotonic()
        pending = json.loads(first.run("psiosctl cluster-join-challenge prepare peer.json --ttl-seconds 120"))
        for console in (first, second):
            write_json(console, "pending.json", pending)
        pending_proof = json.loads(second.run("psiosctl node-credential prove pending.json"))
        write_json(first, "pending-proof.json", pending_proof)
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
        error = restarted.run("output=$(psiosctl cluster-join-challenge confirm --challenge pending.json "
                              "--proof pending-proof.json 2>&1) && exit 1; printf '%s' \"$output\"")
        assert "DeadlineExceeded" in error
        poweroff(restarted, administrator)
    check_clean_shutdown(controller / "disk.raw")
    assert sha(factory) == factory_digest
    print("Both native guests kept distinct identities. Reboot recovered the consumed receipt and expired the pending proof.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kernel-iso", type=Path, required=True)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--ovmf-dir", type=Path, default=Path("/usr/share/OVMF"))
    parser.add_argument("--installer", type=Path, default=REPO / "images/native/create.py")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="psios-native-join-") as directory:
        exercise(args, Path(directory))
