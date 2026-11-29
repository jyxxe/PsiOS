"""Verify native disk identity on virtio, PCIe NVMe, and SATA AHCI storage."""
import argparse
import binascii
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import uuid

from native_disk import REPO, boot, call, check_clean_shutdown, password, replace_partition, sha


def replace_with_unrelated_partition(work, image, name, start, size):
    partition = work / name
    with partition.open("xb") as handle:
        handle.truncate(size * 1024 * 1024)
    subprocess.run(["mkfs.ext4", "-q", "-F", partition], check=True)
    replace_partition(image, partition, start)
    partition.unlink()


def check_gpt_report(args, image, receipt, expected):
    command = [sys.executable, args.installer.with_name("inspect_gpt.py"), image,
               "--receipt", receipt, "--receipt-sha256", sha(receipt)]
    result = subprocess.run(command, capture_output=True, text=True, timeout=20)
    assert result.returncode == int(expected != ("Matched", "Matched")), result.stderr
    report = json.loads(result.stdout)
    assert (report["primary"]["status"], report["backup"]["status"]) == expected, report
    assert report["size_bytes"] == image.stat().st_size
    assert report["protective_mbr"] == "Valid"
    return command


def check_disagreeing_gpt_geometry(work, installed, command):
    from create import ESP, GPT_HEADER, MIB, SECTOR_BYTES

    image = work / "split-gpt-geometry.raw"
    subprocess.run(["cp", "--sparse=always", installed, image], check=True)
    with image.open("r+b") as disk:
        disk.seek(-SECTOR_BYTES, 2)
        header = bytearray(disk.read(SECTOR_BYTES))
        fields = list(GPT_HEADER.unpack_from(header))
        first, size = fields[7], fields[2]
        last_allowed = ESP[0] * MIB // SECTOR_BYTES
        different = first + 1 if first < last_allowed else first - 1
        assert 34 <= different <= last_allowed and different != first
        fields[7], fields[3] = different, 0
        GPT_HEADER.pack_into(header, 0, *fields)
        fields[3] = binascii.crc32(header[:size])
        GPT_HEADER.pack_into(header, 0, *fields)
        disk.seek(-SECTOR_BYTES, 2)
        disk.write(header)
    before = sha(image)
    result = subprocess.run([*command[:2], image, *command[3:]], capture_output=True, text=True, timeout=20)
    assert result.returncode == 1, (result.stdout, result.stderr)
    report = json.loads(result.stdout)
    assert report["status"] == "RecoveryRequired" and report["protective_mbr"] == "Valid", report
    assert report["primary"]["status"] == report["backup"]["status"] == "Matched", report
    assert report["primary"]["first_usable_lba"] == first, report
    assert report["backup"]["first_usable_lba"] == different, report
    assert sha(image) == before
    image.unlink()


def repair_copy(args, damaged, output, receipt, before, *, good=None, repaired_sha=None, error=None):
    command = [sys.executable, args.installer.with_name("repair_gpt.py"), damaged, output,
               "--receipt", receipt, "--receipt-sha256", sha(receipt)]
    result = subprocess.run(command, capture_output=True, text=True, timeout=150)
    assert sha(damaged) == before
    if error is not None:
        assert result.returncode == 1 and error in result.stderr, result.stderr
        assert not output.exists()
        return
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report == {"format": 1, "status": "Repaired", "authoritative_copy": good,
                      "source_sha256": before, "image_sha256": repaired_sha,
                      "boot_gpt": json.loads(receipt.read_bytes())["boot_gpt"]}, report
    assert sha(output) == repaired_sha and output.stat().st_mode & 0o777 == 0o600
    check_gpt_report(args, output, receipt, ("Matched", "Matched"))
    duplicate = subprocess.run(command, capture_output=True, text=True, timeout=20)
    assert duplicate.returncode == 1 and "output already exists" in duplicate.stderr, duplicate.stderr
    assert sha(output) == repaired_sha


def check_changed_gpt(args, work, installed, receipt_path):
    sys.path.insert(0, str(args.installer.resolve().parent))
    from activation_storage import BootStorage

    storage = BootStorage.from_receipt(receipt_path, sha(receipt_path), installed.stat().st_size)
    with installed.open("rb") as disk:
        storage.verify_shutdown(work, disk.fileno())
    original = sha(installed)
    command = check_gpt_report(args, installed, receipt_path, ("Matched", "Matched"))
    rejected = subprocess.run([*command[:-1], "f" * 64], capture_output=True, text=True, timeout=20)
    assert rejected.returncode == 1 and "receipt SHA-256 does not match" in rejected.stderr
    ambiguous = "requires exactly one copy matching the trusted receipt"
    repair_copy(args, installed, work / "unneeded.raw", receipt_path, original, error=ambiguous)
    check_disagreeing_gpt_geometry(work, installed, command)
    repaired = work / "repaired-from-backup.raw"
    for change in ("disk-id", "part-uuid", "backup"):
        changed = work / f"{change}.raw"
        subprocess.run(["cp", "--sparse=always", installed, changed], check=True)
        if change == "backup":
            # Damage only an unused byte in the backup entry array. The valid
            # primary copy still lets Linux expose the original partitions.
            with changed.open("r+b") as disk:
                disk.seek(-33 * 512 + 16383, 2)
                assert disk.read(1) == b"\0"
                disk.seek(-1, 1)
                disk.write(b"\x01")
        else:
            command = ["sfdisk", f"--{change}", changed]
            if change == "part-uuid":
                command.append("2")
            subprocess.run([*command, str(uuid.uuid4())], check=True, stdout=subprocess.DEVNULL)
            subprocess.run(["sfdisk", "--verify", changed], check=True, stdout=subprocess.DEVNULL)
        before = sha(changed)
        expected = ("Matched", "Invalid") if change == "backup" else ("Mismatch", "Mismatch")
        check_gpt_report(args, changed, receipt_path, expected)
        shutil.copyfile(args.ovmf_dir / "OVMF_VARS_4M.fd", work / "vars.fd")
        with changed.open("rb") as disk:
            try:
                storage.gpt(work, disk.fileno())
            except ValueError as error:
                assert "managed candidate GPT" in str(error), error
            else:
                raise AssertionError(f"managed boot accepted changed GPT: {change}")
        # Keep backup damage visible to the kernel even when OVMF can repair it.
        with boot(work, changed, disk_readonly=change == "backup") as console:
            try:
                console.until(b"PsiOS boot stopped at deployment-gpt", reject=b" login: ")
                assert console.vm.wait(25) == 0
            except AssertionError as error:
                raise AssertionError(f"native boot did not refuse changed GPT: {change}") from error
        if change == "part-uuid":
            rejected = work / "rejected-upgrade.raw"
            result = subprocess.run([sys.executable, args.installer, rejected, "--kernel-iso", args.kernel_iso,
                                     "--core-archive", args.archive, "--core-sha256", sha(args.archive),
                                     "--upgrade-from", changed, "--previous-receipt", receipt_path],
                                    capture_output=True, text=True, timeout=150)
            assert result.returncode != 0 and "GPT identity does not match" in result.stderr, result.stderr
            assert not rejected.exists()
            repair_copy(args, changed, work / "no-authoritative-copy.raw", receipt_path, before, error=ambiguous)
            # Keep a valid but wrong primary table alongside the original backup.
            with installed.open("rb") as healthy, changed.open("r+b") as damaged:
                healthy.seek(-33 * 512, 2)
                damaged.seek(-33 * 512, 2)
                damaged.write(healthy.read(33 * 512))
            before = sha(changed)
            check_gpt_report(args, changed, receipt_path, ("Mismatch", "Matched"))
            repair_copy(args, changed, repaired, receipt_path, before, good="backup", repaired_sha=original)
        elif change == "backup":
            output = work / "repaired-from-primary.raw"
            repair_copy(args, changed, output, receipt_path, before, good="primary", repaired_sha=original)
            output.unlink()
            with changed.open("r+b") as disk:
                disk.seek(510)
                assert disk.read(1) == b"\x55"
                disk.seek(510)
                disk.write(b"\0")
            repair_copy(args, changed, output, receipt_path, sha(changed), error="requires a valid protective MBR")
            with changed.open("r+b") as disk:
                disk.seek(510)
                disk.write(b"\x55")
            assert sha(changed) == before
            replace_with_unrelated_partition(work, changed, "foreign-gpt-home.ext4", 257, 64)
            before = sha(changed)
            repair_copy(args, changed, output, receipt_path, before, error="does not match the previous deployment UUID")
        assert sha(changed) == before
        changed.unlink()
    assert sha(installed) == original
    return repaired


def exercise(args, work):
    shutil.copyfile(args.ovmf_dir / "OVMF_CODE_4M.fd", work / "code.fd")
    shutil.copyfile(args.ovmf_dir / "OVMF_VARS_4M.fd", work / "vars.fd")
    operator, op_hash = password(work, "operator.hash")
    admin, root_hash = password(work, "root.hash")
    installed = work / "installed.raw"
    receipt_path = work / "installed.json"
    with receipt_path.open("xb") as receipt:
        subprocess.run([sys.executable, args.installer, installed, "--kernel-iso", args.kernel_iso,
                        "--core-archive", args.archive, "--core-sha256", sha(args.archive),
                        "--console-hash", op_hash, "--root-console-hash", root_hash],
                       stdout=receipt, check=True, timeout=150)
    identity = json.loads(receipt_path.read_bytes())["boot_gpt"]
    table = json.loads(subprocess.check_output(["sfdisk", "--json", installed]))["partitiontable"]
    assert identity["disk_uuid"] == table["id"].lower()
    with installed.open("rb") as disk:
        disk.seek(2 * 512)
        assert hashlib.sha256(disk.read(32 * 512)).hexdigest() == identity["partition_table_sha256"]
    extra = work / "unrelated.raw"
    with extra.open("xb") as handle:
        handle.write(b"unrelated persistent data\n")
        handle.truncate(installed.stat().st_size)
    extra_digest = sha(extra)
    with boot(work, installed, extra_disk=extra) as c:
        try:
            c.login("psios", operator)
        except AssertionError as failure:
            raise AssertionError(c.buf[-2048:].decode(errors="replace")) from failure
        assert json.loads(c.run("psiosctl whoami"))["principal_id"] == "local-owner"
        assert json.loads(c.run("cat /psios-deployment.json"))["boot_gpt"] == identity
        node = call(c, "Node.Get", {})["reference"]["resource_id"]
        task = json.loads(c.run("printf '{}' | psiosctl submit system.status --key native-storage-layout"))["task_id"]
        result = call(c, "Task.Wait", {"id": task, "timeout_ms": 5000})
        assert result["lifecycle"] == "Succeeded", result
        output = work / "busy-gpt-repair.raw"
        repair = subprocess.run([sys.executable, args.installer.with_name("repair_gpt.py"), installed, output,
                                 "--receipt", receipt_path, "--receipt-sha256", sha(receipt_path)],
                                capture_output=True, text=True, timeout=40)
        assert repair.returncode == 1 and "lock" in repair.stderr.lower(), repair.stderr
        assert not output.exists()
        c.run("printf 'native storage round trip\\n' > ~/layout-evidence")
        c.run('test "$(ls -d /sys/class/block/vd? | wc -l)" -eq 2')
        state = c.run("awk '$2 == \"/var/lib\" { print $1 }' /proc/mounts")
        homes = c.run("awk '$2 == \"/mnt/psios-homes\" { print $1 }' /proc/mounts")
        assert state.endswith("2") and homes == state[:-1] + "3", (state, homes)
        c.send("exit")
        c.login("root", admin)
        c.send("poweroff")
        assert c.vm.wait(35) == 0
    check_clean_shutdown(installed)
    assert sha(extra) == extra_digest

    for bus, disk, additional in (("nvme", "/dev/nvme0n1p", "virtio"), ("ahci", "/dev/sda", "nvme")):
        with boot(work, installed, extra_disk=extra, disk_bus=bus, extra_bus=additional, pace_commands=True) as c:
            c.login("psios", operator)
            assert json.loads(c.run("psiosctl whoami"))["principal_id"] == "local-owner"
            assert c.run("awk '$2 == \"/var/lib\" { print $1 }' /proc/mounts") == disk + "2"
            assert c.run("awk '$2 == \"/mnt/psios-homes\" { print $1 }' /proc/mounts") == disk + "3"
            assert call(c, "Node.Get", {})["reference"]["resource_id"] == node
            assert call(c, "Task.Wait", {"id": task, "timeout_ms": 5000})["result"] == result["result"]
            assert c.run("cat ~/layout-evidence") == "native storage round trip"
            c.send("exit")
            c.login("root", admin)
            c.send("poweroff")
            assert c.vm.wait(35) == 0
        check_clean_shutdown(installed)
        assert sha(extra) == extra_digest

    duplicate = work / "duplicate.raw"
    subprocess.run(["cp", "--sparse=always", installed, duplicate], check=True)
    original = sha(installed)
    for first, second in (("virtio", "virtio"), ("nvme", "virtio"), ("nvme", "nvme"),
                          ("virtio", "ahci"), ("ahci", "nvme"), ("ahci", "ahci")):
        with boot(work, installed, extra_disk=duplicate, disk_bus=first, extra_bus=second) as c:
            c.until(b"PsiOS boot stopped at deployment-ambiguity", reject=b" login: ")
            assert c.vm.wait(25) == 0
        assert sha(installed) == sha(duplicate) == original

    repaired = check_changed_gpt(args, work, installed, receipt_path)
    with boot(work, repaired, disk_bus="nvme", pace_commands=True) as c:
        c.login("psios", operator)
        assert call(c, "Node.Get", {})["reference"]["resource_id"] == node
        assert call(c, "Task.Wait", {"id": task, "timeout_ms": 5000})["result"] == result["result"]
        assert c.run("cat ~/layout-evidence") == "native storage round trip"
        c.send("exit")
        c.login("root", admin)
        c.send("poweroff")
        assert c.vm.wait(35) == 0
    check_clean_shutdown(repaired)
    replace_with_unrelated_partition(work, installed, "first-home.ext4", 257, 64)
    replace_with_unrelated_partition(work, duplicate, "second-state.ext4", 65, 192)
    before = (sha(installed), sha(duplicate))
    with boot(work, installed, extra_disk=duplicate, disk_bus="ahci") as c:
        c.until(b"PsiOS boot stopped at home-device")
        assert c.vm.wait(25) == 0
    assert (sha(installed), sha(duplicate)) == before
    print("Verified three storage buses, unchanged duplicate and split disks, and early GPT identity refusal.")
    print("Rebuilt each GPT copy from trusted evidence and independently booted the recovered disk.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kernel-iso", type=Path, required=True)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--installer", type=Path, default=REPO / "images/native/create.py")
    parser.add_argument("--ovmf-dir", type=Path, default=Path("/usr/share/OVMF"))
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="psios-native-storage-") as root:
        exercise(args, Path(root))
