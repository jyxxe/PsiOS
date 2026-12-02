#!/usr/bin/env python3
"""Install to a disposable Virtio, NVMe or SATA AHCI disk and boot the installed PsiOS."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import socket
import struct
import subprocess
import sys
import tarfile
import tempfile
import time

from native_core_identity import PROFILE, check_owner
from native_disk import REPO, boot as boot_native, check_clean_shutdown, check_state, password, sha
from native_install import sparse
from qemu_boot import boot as boot_ubuntu, identity


TARGET_SERIAL = "PSIOS-INSTALL-001"
REPLACEMENT_SERIAL = "PSIOS-REPLACE-002"
BAD_SERIAL = {"virtio": "PSIOS BAD SERIAL", "nvme": "  ", "ahci": "PSIOS-NO-WWN"}
COLLISION_SERIAL = "PSIOS-COLLISION-"
NVME_WEAK_SERIAL = "PSIOS-WEAK-NVME-001"
NVME_RECOVERY_EUI = "5254001234567890"
GUEST = Path("/var/lib/psios-virtio-acceptance")
OPERATION = GUEST / "operation"
BAD_OPERATION = GUEST / "bad-operation"
REPLACEMENT_OPERATION = GUEST / "replacement-operation"
INSTALLER = GUEST / "native/install.py"
MIB = 1024 * 1024
TOOLS = {
    "native/ca-certificates.LICENSE", "native/core-cgroup", "native/create.py", "native/dhcp", "native/dhcp-event",
    "native/enroll", "native/init", "native/inspect_gpt.py", "native/install.py", "native/install_source.py",
    "native/install_target.py", "native/ipv4", "native/ipv6", "native/maintenance", "native/shutdown",
    "native/static", "native/storage", "rescue/base.json", "rescue/boot_media.py",
}
BOOT_ASSET_DIRS = ("native", "rescue")
BOOT_ASSET = re.compile(r"(?:native|rescue)/[A-Za-z0-9_][A-Za-z0-9_.-]*\Z")

# Read kernel evidence independently of the installer. Select by transport
# identity before comparing the installer plan with the kernel observations.
PROBE_DEVICE = """
import json, os, stat, sys
from pathlib import Path

def read(path):
    return path.read_text(encoding="ascii").removesuffix("\\n")

bus, serial = sys.argv[1:]
if bus == "nvme":
    serial = serial.strip(" ")
    disk, = (p.resolve(strict=True) for p in Path("/sys/block").glob("nvme*n*")
             if read(p.resolve(strict=True).parent / "serial").strip(" ") == serial)
    controller = disk.parent
    assert read(controller / "transport") == "pcie"
    assert (controller.parent.parent / "driver").resolve() == Path("/sys/bus/pci/drivers/nvme")
    transport = dict(kind="NVMeNamespace", serial=serial, namespace_id=int(read(disk / "nsid")),
                     wwid=read(disk / "wwid"), sysfs_path=str(controller))
elif bus == "ahci":
    disk, = (p.resolve(strict=True) for p in Path("/sys/block").glob("sd*")
             if (p / "device/vpd_pg80").is_file()
             and (p / "device/vpd_pg80").read_bytes()[4:].decode("ascii").strip(" ") == serial)
    device = disk.parent.parent
    assert (device / "driver").resolve() == Path("/sys/bus/scsi/drivers/sd")
    controller = device.parent.parent.parent.parent
    assert read(controller / "class") == "0x010601"
    assert (controller / "driver").resolve() == Path("/sys/bus/pci/drivers/ahci")
    transport = dict(kind="SataAhciDisk", serial=serial, wwid=read(device / "wwid"), sysfs_path=str(device))
else:
    disk, = (p.resolve(strict=True) for p in Path("/sys/block").glob("vd*") if read(p / "serial") == serial)
    assert (disk.parent.parent / "driver").resolve() == Path("/sys/bus/virtio/drivers/virtio_blk")
    transport = dict(kind="VirtioBlock", serial=serial, sysfs_path=str(disk.parent.parent))
device = Path("/dev") / disk.name
info = device.lstat()
assert stat.S_ISBLK(info.st_mode), info
major_minor = f"{os.major(info.st_rdev)}:{os.minor(info.st_rdev)}"
assert major_minor == read(disk / "dev"), major_minor
print(json.dumps(dict(
    path=str(device), major_minor=major_minor, sysfs_path=str(disk),
    boot_id=read(Path("/proc/sys/kernel/random/boot_id")),
    disk_sequence=int(read(disk / "diskseq")), size_bytes=int(read(disk / "size")) * 512,
    logical_block_bytes=int(read(disk / "queue/logical_block_size")),
    physical_block_bytes=int(read(disk / "queue/physical_block_size")),
    read_only=bool(int(read(disk / "ro"))),
    transport=transport,
)))
"""

# Linux normally discards namespace identifiers exposed by QEMU's emulated
# controller. Reprobe only the identified disposable fixture controller with
# generic PCI properties so the installed kernel can read the configured EUI.
REPROBE_NVME_FIXTURE = """
from pathlib import Path
import sys
import time

bdf, serial, eui = sys.argv[1:]
driver = Path("/sys/bus/pci/drivers/nvme")
device = (driver / bdf).resolve(strict=True)
assert bdf in ("0000:00:07.0", "0000:00:08.0")
assert (device / "driver").resolve(strict=True) == driver
assert (device / "vendor").read_text().strip() == "0x1b36"
assert (device / "device").read_text().strip() == "0x0010"

def identity():
    controller, = (device / "nvme").glob("nvme[0-9]*")
    assert (controller / "serial").read_text().strip() == serial
    assert (controller / "model").read_text().strip() == "QEMU NVMe Ctrl"
    return (controller / (controller.name + "n1") / "wwid").read_text().strip()

old = identity()
if old != eui:
    assert old.startswith("nvme."), old
    (driver / "new_id").write_text("1b36 0010 ffffffff ffffffff 0 0 0\\n")
    (driver / "unbind").write_text(bdf + "\\n")
    (driver / "bind").write_text(bdf + "\\n")
    for _ in range(100):
        try:
            if identity() == eui:
                break
        except (FileNotFoundError, ValueError):
            pass
        time.sleep(.1)
    else:
        raise AssertionError("Linux did not expose the configured fixture EUI")
print(eui)
"""


PROBE_GPT_CHANGE = """
import os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import inspect_gpt

device, receipt = map(Path, sys.argv[2:4])
collect = inspect_gpt.inspect_gpt
position = 2 * 512 + 16383
with os.fdopen(os.open(device, os.O_RDWR | os.O_NOFOLLOW), "rb+", buffering=0) as writer:
    original = os.pread(writer.fileno(), 1, position)
    assert len(original) == 1

    def collect_and_change(*args):
        assert os.pwrite(writer.fileno(), bytes([original[0] ^ 1]), position) == 1
        os.fsync(writer.fileno())
        report = collect(*args)
        assert report["status"] == "Matched", report
        return report

    inspect_gpt.inspect_gpt = collect_and_change
    try:
        try:
            inspect_gpt.inspect(device, receipt, sys.argv[4], block_device=True)
        except ValueError as error:
            assert str(error) == "block device GPT bytes changed during native inspection", error
        else:
            raise AssertionError("concurrent GPT change was accepted")
    finally:
        assert os.pwrite(writer.fileno(), original, position) == 1
        os.fsync(writer.fileno())
"""


def remote(run, *args, **options):
    return run(shlex.join(map(str, args)), **options)


def upload(run, source, destination, *, sparse_image=False):
    expected = sha(source)
    receive = ('umask 077; dd of="$1" bs=1M iflag=fullblock conv=sparse status=none' if sparse_image
               else 'umask 077; cat > "$1"')
    with source.open("rb") as data:
        remote(run, "sudo", "-n", "sh", "-c", receive, "sh", destination, stdin=data, timeout=180)
    readback = remote(run, "sudo", "-n", "sha256sum", "--", destination).stdout.split()[0]
    assert readback == expected, f"streamed input differs in Ubuntu: {destination.name}"
    return expected


def upload_tools(run, work):
    paths = sorted(TOOLS)
    with tempfile.TemporaryFile(dir=work) as stream:
        with tarfile.open(fileobj=stream, mode="w") as archive:
            for path in paths:
                archive.add(work / path, arcname=path, recursive=False)
        stream.seek(0)
        remote(run, "sudo", "-n", "sh", "-c",
               'umask 077; exec tar -xf - -C "$1" --no-same-owner --no-same-permissions',
               "sh", GUEST, stdin=stream)
    checksums = "".join(f"{sha(work / path)}  {GUEST / path}\n" for path in paths)
    remote(run, "sudo", "-n", "sha256sum", "--strict", "--check", "-", data=checksums)


def extract_tools(archive, work):
    # Factory assembly needs its packaged sibling assets. Guest installation
    # uses the fixed tool set transferred below.
    extracted = set()
    with tarfile.open(archive, "r|gz") as bundle:
        for member in bundle:
            name = member.name
            if name in BOOT_ASSET_DIRS and member.isdir():
                continue
            if name != "SHA256SUMS" and name.split("/", 1)[0] not in BOOT_ASSET_DIRS:
                continue
            assert name == "SHA256SUMS" or BOOT_ASSET.fullmatch(name), name
            assert name not in extracted and member.isfile() and 0 < member.size <= MIB, name
            with bundle.extractfile(member) as source, (work / name).open("xb") as destination:
                shutil.copyfileobj(source, destination)
            extracted.add(name)
    missing = (TOOLS | {"SHA256SUMS"}) - extracted
    assert not missing, f"portable archive lacks native installer tools: {sorted(missing)}"
    sums = {}
    for line in (work / "SHA256SUMS").read_text().splitlines():
        expected, name = line.split(maxsplit=1)
        assert name not in sums, f"duplicate portable archive digest: {name}"
        sums[name] = expected
    assets = extracted - {"SHA256SUMS"}
    assert assets == {name for name in sums if BOOT_ASSET.fullmatch(name)}, "portable archive assets differ from checksums"
    for name in sorted(assets):
        assert sha(work / name) == sums[name], f"portable archive tool digest differs: {name}"


def make_source(args, work, *, separate_core_owner=False):
    for directory in BOOT_ASSET_DIRS:
        (work / directory).mkdir()
    extract_tools(args.archive, work)
    operator, operator_hash = password(work, "operator.hash")
    admin, admin_hash = password(work, "admin.hash")
    image = work / "factory.raw"
    receipt = work / "factory.json"
    profile_args = ["--separate-core-owner"] if separate_core_owner else []
    with receipt.open("xb") as output:
        subprocess.run([sys.executable, "-B", work / "native/create.py", image,
                        "--kernel-iso", args.kernel_iso, "--core-archive", args.archive,
                        "--core-sha256", args.archive_sha256, "--console-hash", operator_hash,
                        "--root-console-hash", admin_hash, *profile_args], check=True, stdout=output, timeout=240)
    return image, receipt, operator, admin


def ubuntu_command(instance, target, rejected, port, serial_log, bus="virtio", collisions=(), replacement=None,
                   *, move_target=False, recovery_fallback=None):
    accel = "kvm" if os.access("/dev/kvm", os.R_OK | os.W_OK) else "tcg"
    manifest = json.loads((instance / "manifest.json").read_bytes())
    assert manifest["firmware"] == "OVMF" and manifest["architecture"] == "amd64"
    assert sha(instance / "uefi-code.fd") == manifest["ovmf"]["code_sha256"]
    cmd = ["qemu-system-x86_64", "-nodefaults", "-no-user-config", "-no-reboot",
           "-machine", "q35", "-accel", accel, "-cpu", "host" if accel == "kvm" else "max",
           "-smp", "1", "-m", "1024", "-display", "none", "-monitor", "none",
           "-serial", f"file:{serial_log.name}", "-boot", "strict=on",
           "-drive", "if=pflash,format=raw,unit=0,readonly=on,file=uefi-code.fd",
           "-drive", "if=pflash,format=raw,unit=1,file=uefi-vars.fd",
           "-netdev", f"user,id=management,restrict=on,hostfwd=tcp:127.0.0.1:{port}-:22",
           "-device", "virtio-net-pci,netdev=management,romfile="]
    if replacement is not None:
        assert bus == "nvme"
        cmd += ["-qmp", "unix:control.sock,server=on,wait=off",
                "-device", "pcie-root-port,id=install-port,bus=pcie.0,slot=1",
                "-drive", f"if=none,id=replacement,format=raw,file=../{replacement.name}"]
    for name, path, fmt, serial, options in (
        ("ubuntu", "system.qcow2", "qcow2", "PSIOS-UBUNTU", ",bootindex=1"),
        ("seed", "seed.iso", "raw", "PSIOS-SEED", ""),
        ("installed", f"../{target.name}", "raw", TARGET_SERIAL, ""),
        ("rejected", f"../{rejected.name}", "raw", BAD_SERIAL[bus], ""),
    ):
        if name == "installed" and recovery_fallback is not None:
            address = "0x08" if move_target else "0x07"
            cmd += ["-drive", f"if=none,id={name},format={fmt},file={path}",
                    "-device", f"nvme,id=recovery-nvme,serial={serial},addr={address}",
                    "-device", f"nvme-ns,bus=recovery-nvme,drive={name},nsid=1,eui64=0x{NVME_RECOVERY_EUI},"
                               "uuid=00000000-0000-0000-0000-000000000000"]
            continue
        read_only = ",readonly=on" if name == "seed" else ""
        device = "virtio-blk-pci"
        if name in ("installed", "rejected"):
            if bus == "nvme":
                device = "nvme"
                if name == "installed" and replacement is not None:
                    options += ",id=planned-disk,bus=install-port"
            elif bus == "ahci":
                port = 0 if name == "installed" else 1
                if move_target:
                    port = 1 - port
                device = f"ide-hd,bus=ide.{port}"
                if name == "installed":
                    options += ",wwn=0x5000c500f0120001"
        cmd += ["-drive", f"if=none,id={name},format={fmt},file={path}{read_only}",
                "-device", f"{device},drive={name},serial={serial}{options}"]
    for index, collision in enumerate(collisions):
        cmd += ["-drive", f"if=none,id=collision{index},format=raw,file=../{collision.name}",
                "-device", f"ide-hd,bus=ide.{index + 2},drive=collision{index},"
                           f"serial={COLLISION_SERIAL}{index},wwn=0x5000c500f0120002"]
    if recovery_fallback is not None:
        cmd += ["-drive", f"if=none,id=weak,format=raw,file=../{recovery_fallback.name}",
                "-device", f"nvme,drive=weak,serial={NVME_WEAK_SERIAL}"]
    return cmd


def replace_nvme(run, control, original):
    # Bound QMP responses and wait for PCIe eject acknowledgement from the guest.
    with socket.socket(socket.AF_UNIX) as monitor:
        monitor.settimeout(15)
        monitor.connect(str(control))
        with monitor.makefile("rb") as incoming:
            def receive():
                line = incoming.readline(64 * 1024)
                assert line.endswith(b"\n"), "invalid QMP message"
                return json.loads(line)

            def execute(name, **arguments):
                message = {"execute": name, "arguments": arguments, "id": name}
                monitor.sendall(json.dumps(message).encode("ascii") + b"\r\n")

            assert "QMP" in receive()
            execute("qmp_capabilities")
            reply = receive()
            assert reply == {"return": {}, "id": "qmp_capabilities"}, reply
            execute("device_del", id="planned-disk")
            reply = receive()
            assert reply == {"return": {}, "id": "device_del"}, reply
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                message = receive()
                if message.get("event") == "DEVICE_DELETED" and message["data"].get("device") == "planned-disk":
                    break
            else:
                raise AssertionError("guest did not acknowledge removal of the planned disk")
            remote(run, "sudo", "-n", "udevadm", "settle", "--timeout=20")
            remote(run, "test", "!", "-e", original["path"])
            execute("device_add", driver="nvme", drive="replacement", serial=REPLACEMENT_SERIAL,
                    id="replacement-disk", bus="install-port")
            reply = receive()
            assert reply == {"return": {}, "id": "device_add"}, reply

    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        result = remote(run, "python3", "-c", PROBE_DEVICE, "nvme", REPLACEMENT_SERIAL, check=False)
        if result.returncode == 0:
            observed = json.loads(result.stdout)
            break
        time.sleep(1)
    else:
        raise AssertionError("the replacement NVMe did not appear in the guest")
    for field in ("path", "sysfs_path", "boot_id", "size_bytes", "logical_block_bytes"):
        assert original[field] == observed[field], (field, original, observed)
    assert original["disk_sequence"] != observed["disk_sequence"], (original, observed)
    assert original["transport"]["wwid"] != observed["transport"]["wwid"], (original, observed)
    return observed


def inspect_block_gpt(run, path, receipt, receipt_digest, **options):
    return remote(run, "sudo", "-n", "python3", "-B", GUEST / "native/inspect_gpt.py", path, "--block-device",
                  "--receipt", receipt, "--receipt-sha256", receipt_digest, timeout=30, **options)


def check_installed_gpt(run, target, receipt, receipt_digest, expected):
    device = target["path"]
    for readonly in (False, True):
        if readonly:
            remote(run, "sudo", "-n", "blockdev", "--setro", device)
        try:
            report = json.loads(inspect_block_gpt(run, device, receipt, receipt_digest).stdout)
            assert report["status"] == "Matched" and report["expected"] == expected, report
            assert report["target"] == {**target, "read_only": readonly}, report
            assert report["primary"]["status"] == report["backup"]["status"] == "Matched", report
        finally:
            if readonly:
                remote(run, "sudo", "-n", "blockdev", "--setrw", device)
    remote(run, "sudo", "-n", "blockdev", "--rereadpt", device)
    partition = device + ("p2" if device.startswith("/dev/nvme") else "2")
    remote(run, "sudo", "-n", "udevadm", "settle", "--timeout=15")
    mount = GUEST / "mounted-state"
    remote(run, "sudo", "-n", "mkdir", "-m", "0700", mount)
    remote(run, "sudo", "-n", "mount", "-t", "ext4", "-o", "ro,noload", partition, mount)
    try:
        busy = inspect_block_gpt(run, device, receipt, receipt_digest, check=False)
        assert busy.returncode == 1 and "Device or resource busy" in busy.stderr and not busy.stdout, busy.stderr
    finally:
        remote(run, "sudo", "-n", "umount", mount)
    remote(run, "sudo", "-n", "python3", "-B", "-c", PROBE_GPT_CHANGE, GUEST / "native", device,
           receipt, receipt_digest, timeout=30)


def install_in_guest(run, tool_debs, work, source, receipt, source_digest, blank_digest, bus, target_size, control=None,
                     *, interrupt_receipt=False, core_identity=None):
    remote(run, "sudo", "-n", "install", "-d", "-m", "0700",
           GUEST, GUEST / "native", GUEST / "rescue", OPERATION, BAD_OPERATION)
    if control is not None:
        remote(run, "sudo", "-n", "install", "-d", "-m", "0700", REPLACEMENT_OPERATION)
    packages = []
    for index, package in enumerate(tool_debs):
        path = GUEST / f"tool-{index}.deb"
        upload(run, package, path)
        packages.append(path)
    if packages:
        remote(run, "sudo", "-n", "dpkg", "-i", *packages, timeout=120)
    remote(run, "sudo", "-n", "sh", "-c", "for tool in python3 sfdisk mcopy e2fsck debugfs blkid blockdev udevadm; do "
           "command -v \"$tool\" >/dev/null || { echo \"missing offline installer tool: $tool\" >&2; exit 1; }; done")
    if interrupt_receipt:
        remote(run, "sudo", "-n", "strace", "--version")
    upload_tools(run, work)
    guest_image, guest_receipt = GUEST / source.name, GUEST / receipt.name
    uploaded_image = upload(run, source, guest_image, sparse_image=True)
    assert uploaded_image == source_digest
    receipt_digest = upload(run, receipt, guest_receipt)

    def install(operation, verb, *args, **options):
        return remote(run, "sudo", "-n", "python3", "-B", INSTALLER, verb, "--state-dir", operation,
                      *args, timeout=180, **options)

    evidence = json.loads(remote(run, "python3", "-c", PROBE_DEVICE, bus, TARGET_SERIAL).stdout)
    bad_evidence = json.loads(remote(run, "python3", "-c", PROBE_DEVICE, bus, BAD_SERIAL[bus]).stdout)
    assert evidence["path"] != bad_evidence["path"]
    assert evidence["size_bytes"] == bad_evidence["size_bytes"] == target_size
    assert evidence["disk_sequence"] > 0 and evidence["disk_sequence"] != bad_evidence["disk_sequence"]
    assert evidence["logical_block_bytes"] == 512 and not evidence["read_only"]
    no_gpt = inspect_block_gpt(run, evidence["path"], guest_receipt, receipt_digest, check=False)
    assert no_gpt.returncode == 1 and json.loads(no_gpt.stdout)["status"] == "RecoveryRequired"
    plan_options = ("--source-image", guest_image, "--receipt", guest_receipt,
                    "--receipt-sha256", receipt_digest, "--target")
    remote(run, "sudo", "-n", "blockdev", "--setro", evidence["path"])
    try:
        protected = install(BAD_OPERATION, "plan", *plan_options, evidence["path"], check=False)
        assert protected.returncode == 1 and "installation target is read-only" in protected.stderr
        remote(run, "sudo", "-n", "test", "!", "-e", BAD_OPERATION / "operation.json")
    finally:
        remote(run, "sudo", "-n", "blockdev", "--setrw", evidence["path"])
    probe = ("sudo", "-n", "python3", "-B", INSTALLER, "inspect-target", "--target")
    observed = json.loads(remote(run, *probe, evidence["path"]).stdout)
    canonical = json.dumps(evidence, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")
    target_digest = hashlib.sha256(canonical).hexdigest()
    assert observed == {"format": 1, "status": "Observed", "target": evidence, "target_digest": target_digest}, observed
    bad_identity = "registered NAA WWID" if bus == "ahci" else "stable printable serial"
    invalid = remote(run, *probe, bad_evidence["path"], check=False)
    assert invalid.returncode == 1 and bad_identity in invalid.stderr and not invalid.stdout, invalid
    boot_disk = json.loads(remote(run, "python3", "-c", PROBE_DEVICE, "virtio", "PSIOS-UBUNTU").stdout)
    busy = remote(run, *probe, boot_disk["path"], check=False)
    assert busy.returncode == 1 and not busy.stdout, busy
    assert "Device or resource busy" in busy.stderr or "existing partition" in busy.stderr, busy.stderr
    mismatch = install(BAD_OPERATION, "plan", *plan_options, evidence["path"],
                       "--target-digest", "0" * 64, check=False)
    assert mismatch.returncode == 1 and "target differs from the inspected disk" in mismatch.stderr, mismatch
    print(f"PASS {bus} inspection matches independent kernel evidence; incompatible, mounted and mismatched targets refused",
          flush=True)
    bad = install(BAD_OPERATION, "plan", *plan_options, bad_evidence["path"], check=False)
    assert bad.returncode == 1 and bad_identity in bad.stderr, bad.stderr
    remote(run, "sudo", "-n", "test", "!", "-e", BAD_OPERATION / "operation.json")
    if bus == "ahci":
        collision = json.loads(remote(run, "python3", "-c", PROBE_DEVICE, bus, COLLISION_SERIAL + "0").stdout)
        duplicate = install(BAD_OPERATION, "plan", *plan_options, collision["path"], check=False)
        assert duplicate.returncode == 1 and "SATA installation disk identity is not unique" in duplicate.stderr, duplicate.stderr
        remote(run, "sudo", "-n", "test", "!", "-e", BAD_OPERATION / "operation.json")

    larger = target_size > source.stat().st_size
    options = ("--allow-larger-target",) if larger else ()
    if larger:
        default = install(OPERATION, "plan", "--source-image", GUEST / "unneeded-source.raw",
                          "--receipt", guest_receipt, "--receipt-sha256", receipt_digest,
                          "--target", evidence["path"], check=False)
        assert default.returncode == 1 and "same exact size" in default.stderr, default.stderr
        remote(run, "sudo", "-n", "test", "!", "-e", OPERATION / "operation.json")
    planned = json.loads(install(OPERATION, "plan", *plan_options, evidence["path"], *options,
                                 "--target-digest", target_digest).stdout)
    assert planned["status"] == "Planned" and planned["plan"]["allow_loop"] is False, planned
    assert planned["plan"]["target"] == evidence, planned
    assert planned["plan"]["blank_sha256"] == blank_digest, planned
    assert planned["plan"]["source"]["image_sha256"] == source_digest, planned
    assert planned["plan"]["source"]["receipt_sha256"] == receipt_digest, planned
    assert planned["plan"]["source"].get("core_service_identity") == core_identity, planned
    expected_image = source_digest
    if larger:
        deployment = planned["plan"]["deployment_image"]
        assert deployment["size_bytes"] == target_size and deployment["backup_gpt_offset"] == target_size - 33 * 512
        expected_image = deployment["image_sha256"]
        assert expected_image != source_digest
    else:
        assert "deployment_image" not in planned["plan"]
    refused = install(OPERATION, "apply", "--plan-digest", "0" * 64, check=False)
    assert refused.returncode == 1 and "approval does not match" in refused.stderr, refused.stderr
    assert json.loads(install(OPERATION, "inspect").stdout) == planned
    before = remote(run, "sudo", "-n", "sha256sum", "--", evidence["path"], timeout=90).stdout
    assert before.split()[0] == blank_digest, "wrong approval wrote to the blank target"

    operation = OPERATION
    if control is not None:
        replacement = replace_nvme(run, control, evidence)
        stale = install(OPERATION, "apply", "--plan-digest", planned["plan_digest"], check=False)
        assert stale.returncode == 1 and "target disk identity or generation differs from plan" in stale.stderr, stale.stderr
        assert json.loads(install(OPERATION, "inspect").stdout) == planned
        after = remote(run, "sudo", "-n", "sha256sum", "--", replacement["path"], timeout=90).stdout
        assert after.split()[0] == blank_digest, "stale plan wrote to the replacement disk"
        print(f"PASS NVMe path {evidence['path']} reused, WWID {evidence['transport']['wwid']} → "
              f"{replacement['transport']['wwid']}, kernel sequence {evidence['disk_sequence']} → "
              f"{replacement['disk_sequence']}; stale plan refused with unchanged bytes {blank_digest}", flush=True)
        operation = REPLACEMENT_OPERATION
        evidence = replacement
        stale_probe = install(operation, "plan", *plan_options, evidence["path"], *options,
                              "--target-digest", target_digest, check=False)
        assert stale_probe.returncode == 1 and "target differs from the inspected disk" in stale_probe.stderr, stale_probe
        remote(run, "sudo", "-n", "test", "!", "-e", operation / "operation.json")
        replacement_probe = json.loads(remote(run, *probe, evidence["path"]).stdout)
        assert replacement_probe["target"] == evidence and replacement_probe["target_digest"] != target_digest
        updated = json.loads(install(operation, "plan", *plan_options, evidence["path"], *options,
                                     "--target-digest", replacement_probe["target_digest"]).stdout)
        assert updated["status"] == "Planned", updated
        assert updated["plan"]["id"] != planned["plan"]["id"], updated
        assert updated["plan"] == {**planned["plan"], "id": updated["plan"]["id"], "target": evidence}, updated
        assert updated["plan_digest"] != planned["plan_digest"], updated
        planned = updated

    if interrupt_receipt:
        interrupt_install_receipt(run, planned, evidence["path"], expected_image)
        return evidence, expected_image

    verified = json.loads(install(operation, "apply", "--plan-digest", planned["plan_digest"]).stdout)
    assert verified["status"] == "Verified" and verified["plan"] == planned["plan"], verified
    assert verified["plan_digest"] == planned["plan_digest"], verified
    assert verified["image_readback_sha256"] == expected_image, verified
    assert json.loads(install(operation, "inspect").stdout) == verified
    assert json.loads(install(operation, "apply", "--plan-digest", planned["plan_digest"]).stdout) == verified
    check_installed_gpt(run, evidence, guest_receipt, receipt_digest, json.loads(receipt.read_bytes())["boot_gpt"])
    return evidence, expected_image


def recover_install(run, approval, target, **options):
    return remote(run, "sudo", "-n", "python3", "-B", INSTALLER, "reconcile-after-reboot",
                  "--state-dir", OPERATION, "--plan-digest", approval, "--target", target,
                  timeout=180, **options)


def install_journal(run):
    for _ in range(5):
        receipt = remote(run, "sudo", "-n", "cat", OPERATION / "operation.json", check=False)
        if receipt.returncode == 0:
            return receipt.stdout
        if receipt.returncode != 255:
            break
        # Reconnect for the read alone. The original installer process may have
        # issued its writes even if the SSH transport then becomes unavailable.
        time.sleep(.5)
    raise AssertionError(f"could not read the installation journal: {receipt.stderr.strip()}")


def recognize_nvme_fixture(run, *, moved=False):
    bdf = "0000:00:08.0" if moved else "0000:00:07.0"
    eui = "eui." + NVME_RECOVERY_EUI
    report = remote(run, "sudo", "-n", "python3", "-B", "-c", REPROBE_NVME_FIXTURE,
                    bdf, TARGET_SERIAL, eui, timeout=45)
    assert report.stdout.strip() == eui, report


def interrupt_install_receipt(run, planned, target, expected_image):
    approval = planned["plan_digest"]
    premature = recover_install(run, approval, target, check=False)
    assert premature.returncode == 1 and "previously issued write" in premature.stderr, premature
    # The first rename publishes WriteIssued. Fail the second after the installer has flushed
    # and read back the real target, leaving the persistent journal without its Verified receipt.
    failed = remote(run, "sudo", "-n", "strace", "-qq", "-e", "trace=renameat",
                    "-e", "inject=renameat:error=EIO:when=2",
                    "python3", "-B", INSTALLER, "apply", "--state-dir", OPERATION,
                    "--plan-digest", approval, timeout=180, check=False)
    assert failed.returncode == 1 and '"operation.json") = -1 EIO' in failed.stderr, failed.stderr
    journal = install_journal(run)
    issued = json.loads(journal)
    assert issued == {**planned, "status": "WriteIssued", "write_issued_at": issued["write_issued_at"]}, issued
    same_boot = recover_install(run, approval, target, check=False)
    status = json.loads(same_boot.stdout)
    assert same_boot.returncode == 1 and status["status"] == "RecoveryRequired"
    assert "different Linux boot" in status["reason"], status
    assert remote(run, "sudo", "-n", "sha256sum", "--", target, timeout=90).stdout.split()[0] == expected_image
    assert install_journal(run) == journal
    print(f"PASS real disk data flushed with journal left at WriteIssued, image {expected_image}", flush=True)


def check_reboot_reconciliation(instance, key, launch, target, source, receipt, original, expected_image, bus):
    offset = 64 * 512
    with target.open("r+b", buffering=0) as disk:
        old = os.pread(disk.fileno(), 1, offset)
        assert len(old) == 1
        assert os.pwrite(disk.fileno(), bytes([old[0] ^ 1]), offset) == 1
        os.fsync(disk.fileno())
    damaged = sha(target)
    assert damaged != expected_image
    refused_serial = NVME_WEAK_SERIAL if bus == "nvme" else COLLISION_SERIAL + "0"
    with boot_ubuntu(instance, key, 2, launch=launch) as run:
        if bus == "nvme":
            recognize_nvme_fixture(run)
        journal = install_journal(run)
        approval = json.loads(journal)["plan_digest"]
        device = json.loads(remote(run, "python3", "-c", PROBE_DEVICE, bus, TARGET_SERIAL).stdout)
        damaged_boot = device["boot_id"]
        assert damaged_boot != original["boot_id"]
        bad_approval = recover_install(run, "0" * 64, device["path"], check=False)
        assert bad_approval.returncode == 1 and "approval does not match" in bad_approval.stderr
        inspect = remote(run, "sudo", "-n", "strace", "-qq", "-e", "trace=open,openat,openat2",
                         "python3", "-B", INSTALLER, "inspect", "--state-dir", OPERATION, check=False)
        report = json.loads(inspect.stdout)
        assert inspect.returncode == 1 and report["status"] == "RecoveryRequired", report
        assert report["reason"] == "installation plan belongs to a different Linux boot", report
        assert report["plan_digest"] == approval and report["plan"] == json.loads(journal)["plan"], report
        assert f'"{original["path"]}"' not in inspect.stderr, "inspect opened a path saved on another boot"
        assert install_journal(run) == journal
        replay = remote(run, "sudo", "-n", "python3", "-B", INSTALLER, "apply", "--state-dir", OPERATION,
                        "--plan-digest", approval, check=False)
        assert replay.returncode == 1 and "writes were already issued" in replay.stderr
        other = json.loads(remote(run, "python3", "-c", PROBE_DEVICE, bus, refused_serial).stdout)
        refusal = recover_install(run, approval, other["path"], check=False)
        reason = json.loads(refusal.stdout)["reason"]
        assert refusal.returncode == 1
        if bus == "nvme":
            assert other["transport"]["wwid"].startswith("nvme.")
            assert "requires a registered namespace EUI, NGUID, or UUID" in reason, reason
        else:
            assert "identity is not unique" in reason, reason
        mismatch = recover_install(run, approval, device["path"], check=False)
        result = json.loads(mismatch.stdout)
        assert mismatch.returncode == 1 and result["status"] == "RecoveryRequired"
        assert result["reason"] == "device bytes do not match the verified image", result
        assert install_journal(run) == journal
        remote(run, "sudo", "-n", "rm", "--", GUEST / source.name, GUEST / receipt.name)
    assert sha(target) == damaged, "reconciliation rewrote an incomplete target"
    with target.open("r+b", buffering=0) as disk:
        assert os.pwrite(disk.fileno(), old, offset) == 1
        os.fsync(disk.fileno())
    assert sha(target) == expected_image
    with boot_ubuntu(instance, key, 3, launch=lambda port, log: launch(port, log, move_target=True)) as run:
        if bus == "nvme":
            recognize_nvme_fixture(run, moved=True)
        device = json.loads(remote(run, "python3", "-c", PROBE_DEVICE, bus, TARGET_SERIAL).stdout)
        assert device["boot_id"] not in (original["boot_id"], damaged_boot)
        assert device["sysfs_path"] != original["sysfs_path"], (original, device)
        recovered = json.loads(recover_install(run, approval, device["path"]).stdout)
        expected = {**json.loads(journal), "status": "Verified", "reconciled": True,
                    "verified_at": recovered["verified_at"], "reconciled_target": device,
                    "image_readback_sha256": expected_image}
        assert recovered == expected == json.loads(install_journal(run)), recovered
        assert json.loads(recover_install(run, approval, device["path"]).stdout) == expected
        other = json.loads(remote(run, "python3", "-c", PROBE_DEVICE, bus, refused_serial).stdout)
        rejected = recover_install(run, approval, other["path"], check=False)
        assert rejected.returncode == 1 and "recorded cross-boot result" in rejected.stderr
    assert sha(target) == expected_image, "reconciliation changed the installed disk"
    print(f"PASS reboot {original['boot_id']} to {device['boot_id']} with WWID {device['transport']['wwid']}; "
          "refused a mismatched disk, settled the original approval by read-back without source files", flush=True)


def check_larger_disk(factory, installed):
    subprocess.run(["sfdisk", "--verify", installed], check=True, stdout=subprocess.DEVNULL, timeout=30)

    def table(path):
        return json.loads(subprocess.check_output(["sfdisk", "--json", path], timeout=30))["partitiontable"]

    before, after = table(factory), table(installed)
    assert before["id"] == after["id"] and before["firstlba"] == after["firstlba"]
    capacity = installed.stat().st_size
    assert after["lastlba"] == capacity // 512 - 34
    fields = ("start", "size", "type", "uuid")
    assert [[item[key] for key in fields] for item in before["partitions"]] == [
        [item[key] for key in fields] for item in after["partitions"]]
    with factory.open("rb") as original, installed.open("rb") as result:
        protective = result.read(512)
        assert struct.unpack_from("<I", protective, 458)[0] == capacity // 512 - 1
        result.seek(capacity - 512)
        assert result.read(8) == b"EFI PART"
        old_backup = (before["lastlba"] + 1) * 512
        result.seek(old_backup)
        gap = result.read((after["lastlba"] + 1) * 512 - old_backup)
        assert gap and not any(gap), "the unused space contains old GPT bytes"
        for partition in before["partitions"]:
            start = partition["start"] * 512
            original.seek(start)
            result.seek(start)
            for offset in range(0, partition["size"] * 512, MIB):
                length = min(MIB, partition["size"] * 512 - offset)
                left, right = original.read(length), result.read(length)
                assert len(left) == length and left == right, (start, offset)


def boot_installed(args, work, target, receipt, operator, admin):
    deployment = json.loads(receipt.read_bytes())
    for source, target_name in (("OVMF_CODE_4M.fd", "code.fd"), ("OVMF_VARS_4M.fd", "vars.fd")):
        shutil.copyfile(args.ovmf_dir / source, work / target_name)

    def sample():
        with boot_native(work, target, vcpus=1, disk_bus=args.target_bus, pace_commands=True) as console:
            console.login("psios", operator)
            assert console.run("sha256sum /psios-deployment.json").split()[0] == deployment["deployment_manifest_sha256"]
            state = check_owner(console) if args.separate_core_owner else check_state(console)
            assert state[2]["availability"] == "Available", state[2]
            console.send("exit")
            console.login("root", admin)
            console.send("cd /; exec poweroff")
            assert console.vm.wait(60) == 0, "installed guest did not shut down cleanly"
        check_clean_shutdown(target)
        return state

    authority, first, result, boot = sample()
    same_authority, replay, same_result, next_boot = sample()
    assert authority == same_authority and boot != next_boot
    assert first["task_id"] == replay["task_id"] and replay["deduplicated"] and result == same_result
    return authority, first["task_id"]


def exercise(args, work):
    key = work / "admin"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", key],
                   check=True, timeout=15)
    instance = work / "ubuntu"
    subprocess.run([sys.executable, "-B", REPO / "images/qemu/create.py", "--base", args.base,
                    "--package", args.package, "--authorized-key", key.with_suffix(".pub"),
                    "--output", instance, "--firmware", "uefi", "--ovmf-dir", args.ovmf_dir],
                   check=True, timeout=80)
    manifest = json.loads((instance / "manifest.json").read_bytes())
    assert manifest["package_sha256"] == sha(args.package)
    # Verify the initial NVRAM before QEMU writes its persistent boot variables.
    assert sha(instance / "uefi-vars.fd") == manifest["ovmf"]["initial_vars_sha256"]
    image, receipt, operator, admin = make_source(args, work, separate_core_owner=args.separate_core_owner)
    source_digest = sha(image)
    factory_receipt = json.loads(receipt.read_bytes())
    core_identity = PROFILE if args.separate_core_owner else None
    assert source_digest == factory_receipt["initial_image_sha256"]
    assert factory_receipt.get("core_service_identity") == core_identity, factory_receipt
    target_size = image.stat().st_size + (4 * MIB + 17 * 512 if args.larger_target else 0)
    target = sparse(work, "installed.raw", target_size)
    rejected = sparse(work, "rejected.raw", target_size)
    replacement = None
    recovery_fallback = None
    if args.target_bus == "nvme":
        if args.reconcile_after_reboot:
            recovery_fallback = sparse(work, "weak-nvme-identity.raw", target_size)
        else:
            replacement = sparse(work, "replacement.raw", target_size)
    collisions = (tuple(sparse(work, f"collision-{index}.raw", target_size) for index in range(2))
                  if args.target_bus == "ahci" else ())
    blank = sha(target)
    assert sha(rejected) == blank

    def launch(port, serial_log, *, move_target=False):
        return ubuntu_command(instance, target, rejected, port, serial_log, args.target_bus, collisions, replacement,
                              move_target=move_target, recovery_fallback=recovery_fallback)

    with boot_ubuntu(instance, key, 1, launch=launch, readiness_timeout=600,
                     power_cut=args.reconcile_after_reboot) as run:
        print("Ubuntu installer host provisioned from the verified Core package", flush=True)
        ubuntu = identity(run)
        run("test -d /sys/firmware/efi")
        package = remote(run, "dpkg-query", "-W", "-f=${Version}", "psios-core").stdout.strip()
        assert package == manifest["package_version"], package
        if recovery_fallback is not None:
            recognize_nvme_fixture(run)
        control = instance / "control.sock" if replacement is not None else None
        evidence, installed_digest = install_in_guest(run, args.tool_deb, work, image, receipt, source_digest,
                                                      blank, args.target_bus, target_size, control,
                                                      interrupt_receipt=args.reconcile_after_reboot, core_identity=core_identity)
        assert evidence["boot_id"] == ubuntu[2], evidence
    if replacement is not None:
        assert sha(target) == blank, "the removed NVMe changed"
        target = replacement
    assert sha(image) == source_digest and sha(target) == installed_digest, "installed raw bytes differ after shutdown"
    assert sha(rejected) == blank, "refused block device changed"
    assert all(sha(disk) == blank for disk in collisions), "duplicate-identity disk changed"
    if args.reconcile_after_reboot:
        if recovery_fallback is not None:
            assert evidence["transport"]["wwid"] == "eui." + NVME_RECOVERY_EUI, evidence
        check_reboot_reconciliation(instance, key, launch, target, image, receipt, evidence, installed_digest,
                                    args.target_bus)
        assert recovery_fallback is None or sha(recovery_fallback) == blank, "weak-identity disk changed"
    if args.larger_target:
        check_larger_disk(image, target)
    authority, task = boot_installed(args, work, target, receipt, operator, admin)
    assert authority != ubuntu[0], "the installed raw disk reused the Ubuntu authority"
    print(f"PASS {evidence['transport']['kind']} {evidence['transport']['serial']}, full raw image {installed_digest}, "
          f"Ubuntu kernel disk sequence {evidence['disk_sequence']}, native Task {task} survived reboot")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", type=Path, required=True, help="pinned Ubuntu minimal QCOW2")
    parser.add_argument("--package", type=Path, required=True, help="tested PsiOS Core amd64 DEB")
    parser.add_argument("--archive", type=Path, required=True, help="authenticated portable Core archive")
    parser.add_argument("--archive-sha256", required=True, help="expected digest of the portable Core archive")
    parser.add_argument("--kernel-iso", type=Path, required=True, help="pinned kernel ISO")
    parser.add_argument("--target-bus", choices=("virtio", "nvme", "ahci"), default="virtio")
    parser.add_argument("--larger-target", action="store_true", help="install to a larger, sector-aligned blank test disk")
    parser.add_argument("--reconcile-after-reboot", action="store_true",
                        help="verify cross-boot SATA or NVMe receipt recovery, with strace installed in the guest")
    parser.add_argument("--separate-core-owner", action="store_true", help="test the separate Core service identity")
    parser.add_argument("--tool-deb", type=Path, action="append", default=[],
                        help="trusted offline Ubuntu tool or dependency package, repeat as needed")
    parser.add_argument("--ovmf-dir", type=Path, default=Path("/usr/share/OVMF"))
    args = parser.parse_args()
    if args.reconcile_after_reboot and args.target_bus not in ("ahci", "nvme"):
        parser.error("cross-boot reconciliation requires the AHCI or NVMe test bus")
    for name in ("base", "package", "archive", "kernel_iso", "ovmf_dir"):
        setattr(args, name, getattr(args, name).resolve(strict=True))
    args.tool_deb = [path.resolve(strict=True) for path in args.tool_deb]
    if len(args.tool_deb) > 16 or any(not path.is_file() or path.suffix != ".deb"
                                     or not 0 < path.stat().st_size <= 32 * MIB for path in args.tool_deb):
        parser.error("expected at most 16 local tool DEBs of at most 32 MiB each")
    if not (re.fullmatch(r"[0-9a-f]{64}", args.archive_sha256) and args.archive.is_file()
            and sha(args.archive) == args.archive_sha256):
        parser.error("portable Core archive differs from its expected SHA-256")
    with tempfile.TemporaryDirectory(prefix=f"psios-native-install-{args.target_bus}-") as work:
        exercise(args, Path(work).resolve())


if __name__ == "__main__":
    main()
