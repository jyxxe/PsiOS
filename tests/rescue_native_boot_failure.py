"""Recover a real early native boot failure with no running Core or stored authority."""
import argparse
import base64
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import uuid

from native_disk import REPO, boot, check_clean_shutdown, extract_partition, password, set_machine_id_fixture, sha


def check_signed_export(args, work, disk, inspect, expected, *, logs=False):
    from native_secure_boot import create_signer, signing_args
    from rescue_secure_boot import reboot_cd

    mode = "boot-logs" if logs else "boot-failure"
    key, cert = create_signer(work, f"{mode}-rescue")
    owner = str(uuid.uuid4())
    blank = args.ovmf_dir / "OVMF_VARS_4M.fd"
    enrolled = work / f"{mode}-enrolled.fd"
    subprocess.run(["virt-fw-vars", "-i", blank, "-o", enrolled, "--set-pk", owner, cert,
                    "--add-kek", owner, cert, "--add-db", owner, cert, "--sb"], check=True, timeout=40)
    vars_digest = sha(enrolled)
    image = work / f"native-{mode}.iso"
    report = inspect("--firmware", "uefi", "--ovmf-dir", args.ovmf_dir, "--ovmf-vars", enrolled,
                     "--save-rescue-iso", image, *signing_args(args, key, cert), source_digest=expected["source_sha256"],
                     diagnostic=f"--{mode}-only")
    evidence = report.pop("secure_boot")
    assert report == expected and evidence["status"] == "Enforced", report
    assert evidence["efi_stub_sha256"] == sha(args.efi_stub)
    media_digest = sha(image)

    offline = reboot_cd(args, work, disk, image, enrolled, readonly=True)
    assert b"\nPSIOS-SECURE-BOOT/1\nEnforced\n" in offline
    assert f"\nPSIOS-SOURCE/1\n{expected['source_sha256']}\n".encode() in offline
    if logs:
        serialized = offline.split(b"\nPSIOS-RESCUE/1\nOK logs\n", 1)[1]
        for name, line in zip(("current", "previous"), serialized.strip().splitlines(), strict=True):
            record = expected["boot_logs"][name]
            raw = f"PSIOS-BOOT-LOG/1 {record['boot_id']} {record['stage']}\n{record['kernel_log']}".encode("ascii")
            assert line == name.encode() + b" " + base64.b64encode(raw)
    else:
        serialized = offline.split(b"\nPSIOS-RESCUE/1\nOK found\n", 1)[1]
        record, _ = json.JSONDecoder().raw_decode(serialized.decode())
        assert {"status": "Found", **record} == expected["boot_failure"], record
    disabled = reboot_cd(args, work, disk, image, blank, readonly=True)
    assert disabled.endswith(b"PSIOS-RESCUE/1\nERROR secure-boot-not-enforced\n"), disabled
    writable = reboot_cd(args, work, disk, image, enrolled, readonly=False)
    assert writable.endswith(b"PSIOS-RESCUE/1\nERROR block-device\n"), writable
    assert b"PSIOS-SOURCE/1" not in disabled and b"PSIOS-SOURCE/1" not in writable
    assert sha(disk) == expected["source_sha256"] and sha(enrolled) == vars_digest and sha(image) == media_digest
    print(f"PASS independently booted signed {mode} rescue CD with enforced firmware and read-only source")


def check_real_boot_logs(args, work, disk, inspect, identity, first):
    with boot(work, disk) as console:
        console.until(b"PsiOS boot stopped at machine-identity", reject=b"psios login:")
        assert console.vm.wait(35) == 0
    check_clean_shutdown(disk)
    state = work / "offline-boot-logs.ext4"
    extract_partition(disk, state, 65, 192)
    expected = {"filesystem_uuid": identity, "source_sha256": sha(disk), "boot_logs": {"status": "Found"}}
    for name in ("current", "previous"):
        snapshot = subprocess.check_output(["debugfs", "-R", f"cat /.psios-boot-logs/{name}", state], timeout=20)
        header, kernel = snapshot.decode("ascii").split("\n", 1)
        version, boot_id, stage = header.split()
        assert version == "PSIOS-BOOT-LOG/1" and stage == "machine-identity" and uuid.UUID(boot_id).int != 0
        assert b"Linux version" in snapshot and 0 < len(kernel) <= 65536
        expected["boot_logs"][name] = {"boot_id": boot_id, "stage": stage, "kernel_log": kernel}
    state.unlink()
    assert expected["boot_logs"]["previous"]["boot_id"] == first
    assert expected["boot_logs"]["current"]["boot_id"] != first
    assert inspect("--disk-transport", "nvme", source_digest=expected["source_sha256"],
                   diagnostic="--boot-logs-only") == expected
    assert inspect(source_digest=expected["source_sha256"], diagnostic="--boot-logs-only") == expected
    if args.efi_stub:
        check_signed_export(args, work, disk, inspect, expected, logs=True)
    set_machine_id_fixture(work, disk, "/.psios-boot-logs/current", "tampered\n", "0100644", replace=True)
    inspect(rejection="native-boot-logs", diagnostic="--boot-logs-only")


def exercise(args, work):
    _, operator_hash = password(work, "operator.hash")
    disk = work / "native.raw"
    build = json.loads(subprocess.check_output([
        sys.executable, "-B", args.builder, disk, "--kernel-iso", args.kernel_iso,
        "--core-archive", args.archive, "--core-sha256", sha(args.archive), "--console-hash", operator_hash,
    ], timeout=180))
    assert sha(disk) == build["initial_image_sha256"]
    identity = build["state_uuid"]

    def inspect(*options, filesystem=identity, rejection=None, source_digest=None, diagnostic="--boot-failure-only"):
        before = sha(disk)
        command = [sys.executable, "-B", args.inspector, disk, "--iso", args.kernel_iso,
                   diagnostic, "--partition", "2", "--filesystem-uuid", filesystem, *options]
        if source_digest is not None:
            command += ["--source-sha256", source_digest]
        result = subprocess.run(command, capture_output=True, text=True, timeout=240)
        assert sha(disk) == before, "offline rescue changed the source disk"
        if rejection is not None:
            assert result.returncode != 0 and not result.stdout and rejection in result.stderr, result.stderr
            return None
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    assert inspect() == {"filesystem_uuid": identity, "boot_failure": {"status": "Missing"}}
    assert inspect(diagnostic="--boot-logs-only") == {
        "filesystem_uuid": identity, "boot_logs": {"status": "Missing", "current": None, "previous": None},
    }
    set_machine_id_fixture(work, disk, "/etc/machine-id", "0" * 32 + "\n", "0100444")
    for source, target in (("OVMF_CODE_4M.fd", "code.fd"), ("OVMF_VARS_4M.fd", "vars.fd")):
        shutil.copyfile(args.ovmf_dir / source, work / target)
    with boot(work, disk) as console:
        console.until(b"PsiOS boot stopped at machine-identity", reject=b"psios login:")
        assert console.vm.wait(35) == 0
    check_clean_shutdown(disk)

    # Independently read the actual record and prove that the failed boot
    # never initialized a Core database.
    state = work / "offline-state.ext4"
    extract_partition(disk, state, 65, 192)
    report = subprocess.run(["debugfs", "-R", "cat /.psios-boot-failure", state],
                            text=True, capture_output=True, check=True, timeout=20)
    failure = json.loads(report.stdout)
    database = subprocess.run(["debugfs", "-R", "stat /psios/state.db", state],
                              capture_output=True, check=True, timeout=20)
    assert b"File not found" in database.stderr
    state.unlink()
    assert failure["stage"] == "machine-identity" and uuid.UUID(failure["boot_id"]).int != 0
    approved = sha(disk)
    expected = {
        "filesystem_uuid": identity, "source_sha256": approved, "boot_failure": {"status": "Found", **failure},
    }
    assert inspect("--disk-transport", "nvme", source_digest=approved) == expected
    if args.efi_stub:
        check_signed_export(args, work, disk, inspect, expected)
    inspect(filesystem=str(uuid.uuid4()), rejection="filesystem-identity")
    inspect("--journal-overlay-mib", "16", rejection="reads a clean source")
    if args.expect_boot_logs:
        check_real_boot_logs(args, work, disk, inspect, identity, failure["boot_id"])
    set_machine_id_fixture(work, disk, "/.psios-boot-failure", '{"status":"Missing"}\n',
                           "0100600", replace=True)
    inspect(rejection="invalid native boot failure record")
    set_machine_id_fixture(work, disk, "/.psios-boot-failure", json.dumps(failure), "0100644", replace=True)
    inspect(rejection="native-boot-failure-record")
    print("PASS offline rescue read the real native boot failure without Core, preserved the source, and rejected invalid evidence")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--builder", type=Path, default=REPO / "images/native/create.py")
    parser.add_argument("--inspector", type=Path, default=REPO / "images/rescue/inspect.py")
    parser.add_argument("--kernel-iso", type=Path, required=True)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--ovmf-dir", type=Path, default=Path("/usr/share/OVMF"))
    parser.add_argument("--efi-stub", type=Path, help="also export and boot the signed read-only diagnostic CD")
    parser.add_argument("--expect-boot-logs", action="store_true", help="test a builder that records native boot logs")
    with tempfile.TemporaryDirectory(prefix="psios-rescue-native-boot-") as work:
        exercise(parser.parse_args(), Path(work))
