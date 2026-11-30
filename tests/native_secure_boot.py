"""Boot an enrolled UEFI firmware with a signed native UKI and reject altered boot media."""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import select
import shutil
import subprocess
import sys
import tempfile
import time
import uuid

import pefile

from native_disk import Console, REPO, password, sha
from native_upgrade import trial_report

EFI_FILE = "::/EFI/BOOT/BOOTX64.EFI"


@contextmanager
def secure_vm(work, image, *, disk_format="raw", vars_file="vars.fd", pace_commands=False, vars_source=None):
    shutil.copyfile(vars_source or work / "enrolled.fd", work / vars_file)
    cmd = ["qemu-system-x86_64", "-nodefaults", "-no-user-config", "-no-reboot", "-machine", "q35,smm=on",
           "-accel", "tcg", "-m", "768", "-smp", "2", "-display", "none", "-monitor", "none", "-serial", "stdio",
           "-global", "driver=cfi.pflash01,property=secure,value=on", "-nic", "none",
           "-drive", "if=pflash,format=raw,unit=0,readonly=on,file=code.fd",
           "-drive", f"if=pflash,format=raw,unit=1,file={vars_file}",
           "-drive", f"if=virtio,format={disk_format},file={image.name}", "-boot", "order=c,strict=on"]
    with subprocess.Popen(cmd, cwd=work, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as vm:
        try:
            yield Console(vm, pace_commands=pace_commands)
        finally:
            if vm.poll() is None:
                vm.kill()
            vm.wait(15)


def require_setup_mode_refusal(args, work, image, *, disk_format="raw", trial=False):
    before = sha(image)
    with secure_vm(work, image, disk_format=disk_format, vars_file="setup-boot.fd",
                   vars_source=args.ovmf_dir / "OVMF_VARS_4M.fd") as c:
        output = c.until(b"PsiOS boot stopped at secure-boot-not-enforced", timeout=100,
                         phase="refusal before mounting persistent state")
        rest, _ = c.vm.communicate(timeout=35)
        output += c.buf + rest
        assert c.vm.returncode == 0, output[-1024:]
        for marker in (b"psios login:", b"psiosd ready", b"PSIOS-SECURE-BOOT/1 Enforced", b'"status":"Ready"'):
            assert marker not in output, output[-1024:]
        if trial:
            assert b'PSIOS-TRIAL/1 {"status":"Failed","stage":"secure-boot-not-enforced"}' in output
    assert sha(image) == before, "guest modified persistent state in Setup Mode"


def create_signer(work, name):
    key, cert = work / (name + ".key"), work / (name + ".pem")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-sha256", "-nodes", "-batch",
                    "-subj", f"/CN=PsiOS {name} acceptance/", "-keyout", key, "-out", cert, "-days", "1"],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
    key.chmod(0o600)
    return key, cert


def check_firmware(c):
    available = c.run("grep -qw efivarfs /proc/filesystems || modprobe efivarfs 2>/dev/null; "
                      "if grep -qw efivarfs /proc/filesystems; then echo available; fi")
    if available != "available":
        state = c.run("dmesg | grep -Ei 'secure.boot|lockdown' || true")
        assert "secure boot enabled" in state.lower() or "locked down from EFI Secure Boot" in state, state
        return
    c.run("grep -qw efivarfs /proc/mounts || mount -t efivarfs efivarfs /sys/firmware/efi/efivars")
    for label, expected in [("SecureBoot", "1"), ("SetupMode", "0")]:
        marker = c.run(f"od -An -j 4 -N 1 -t u1 /sys/firmware/efi/efivars/{label}-*")
        assert marker == expected, (label, marker)


def rejected_by_firmware(c):
    seen = b""
    until = time.monotonic() + 45
    while (remaining := until - time.monotonic()) > 0 and select.select([c.vm.stdout], [], [], remaining)[0]:
        chunk = os.read(c.vm.stdout.fileno(), 8192)
        if not chunk:
            break
        seen = (seen + chunk)[-32768:]
        if b"psios login:" in seen or b"psiosd ready" in seen:
            raise AssertionError("firmware ran the modified signed image")
        if b"Security Violation" in seen or b"Access Denied" in seen:
            return
    raise AssertionError(f"OVMF did not report signature rejection: {seen[-1024:]!r}")


def installer(args, image, archive, program=None):
    return [sys.executable, program or args.installer, image, "--kernel-iso", args.kernel_iso,
            "--core-archive", archive, "--core-sha256", sha(archive)]


def signing_args(args, key, cert):
    return ["--secure-boot-key", key, "--secure-boot-cert", cert,
            "--efi-stub", args.efi_stub, "--efi-stub-sha256", sha(args.efi_stub)]


def exercise_signed_trial(args, work, upgrade, security, original):
    trial = work / "signed-trial.raw"
    receipt = json.loads(subprocess.check_output(
        [*installer(args, trial, args.archive), *upgrade, *security, "--trial-boot"], timeout=330
    ))
    assert (receipt["format"], receipt["boot_mode"]) == (7, "IsolatedTrial"), receipt
    assert receipt["secure_boot"] == original["secure_boot"], receipt
    assert receipt["secure_boot_enforcement_required"] is True, receipt
    initial_vars = sha(work / "enrolled.fd")
    overlay = work / "signed-trial.qcow2"
    subprocess.run(["qemu-img", "create", "-q", "-f", "qcow2", "-F", "raw", "-b", str(trial), overlay],
                   check=True, timeout=30)
    require_setup_mode_refusal(args, work, overlay, disk_format="qcow2", trial=True)
    with secure_vm(work, overlay, disk_format="qcow2", vars_file="trial-vars.fd") as c:
        report = trial_report(c)
        assert report == {
            "status": "Ready", "deployment_manifest_sha256": receipt["deployment_manifest_sha256"]
        }, report
    assert sha(trial) == receipt["initial_image_sha256"] and sha(work / "enrolled.fd") == initial_vars

    # A modified trial initrd cannot change the signed early boot decision.
    signed = work / "original.efi"
    subprocess.run(["mcopy", "-i", f"{trial}@@1048576", EFI_FILE, signed], check=True)
    assert sha(signed) == receipt["efi_application_sha256"]
    pe = pefile.PE(str(signed), fast_load=True)
    initrd, = [section for section in pe.sections if section.Name.rstrip(b"\x00") == b".initrd"]
    content = bytearray(signed.read_bytes())
    content[initrd.PointerToRawData + 32] ^= 1
    altered = work / "altered.efi"
    altered.write_bytes(content)
    damaged = work / "damaged.raw"
    subprocess.run(["qemu-img", "convert", "-m", "1", "-f", "raw", "-O", "raw", trial, damaged],
                   check=True, timeout=90)
    subprocess.run(["mcopy", "-o", "-i", f"{damaged}@@1048576", altered, EFI_FILE], check=True)
    damaged_digest = sha(damaged)
    with secure_vm(work, damaged, vars_file="trial-vars.fd") as c:
        rejected_by_firmware(c)
    assert sha(damaged) == damaged_digest and sha(work / "enrolled.fd") == initial_vars
    damaged.unlink()
    print("PASS enrolled Secure Boot trial and firmware rejection of its altered initrd", flush=True)


def exercise(args, work):
    operator, op_hash = password(work, "operator.hash")
    admin, root_hash = password(work, "root.hash")
    key, cert = create_signer(work, "enrolled")
    owner = str(uuid.uuid4())
    shutil.copyfile(args.ovmf_dir / "OVMF_CODE_4M.secboot.fd", work / "code.fd")
    subprocess.run(["virt-fw-vars", "-i", args.ovmf_dir / "OVMF_VARS_4M.fd", "-o", work / "enrolled.fd",
                    "--set-pk", owner, cert, "--add-kek", owner, cert, "--add-db", owner, cert, "--sb"], check=True)
    image = work / "signed.raw"
    security = signing_args(args, key, cert)
    receipt = json.loads(subprocess.check_output([*installer(args, image, args.previous_archive),
                                                  "--console-hash", op_hash, "--root-console-hash", root_hash,
                                                  *security]))
    assert receipt["format"] == 3 and receipt["initial_image_sha256"] == sha(image), receipt
    assert receipt["secure_boot"]["efi_stub_sha256"] == sha(args.efi_stub), receipt
    assert receipt["secure_boot_enforcement_required"] is True, receipt
    require_setup_mode_refusal(args, work, image)
    with secure_vm(work, image) as c:
        c.login("root", admin)
        check_firmware(c)
        c.send("exit")
        c.login("psios", operator)
        manifest = json.loads(c.run("cat /psios-deployment.json"))
        assert manifest["secure_boot"] == receipt["secure_boot"], manifest
        assert manifest["secure_boot_enforcement_required"] is True, manifest
        assert c.run("sha256sum /psios-deployment.json").split()[0] == receipt["deployment_manifest_sha256"]
        identity = json.loads(c.run("psiosctl whoami"))["authority_id"]
        c.send("exit")
        c.login("root", admin)
        c.send("poweroff")
        assert c.vm.wait(35) == 0

    before = sha(image)
    receipt_path = work / "previous.json"
    receipt_path.write_text(json.dumps(receipt))
    upgraded = work / "upgraded.raw"
    upgrade = ["--upgrade-from", image, "--previous-receipt", receipt_path]
    base = installer(args, upgraded, args.archive)
    other_key, other_cert = create_signer(work, "untrusted")
    for invalid in ([], signing_args(args, other_key, other_cert)):
        result = subprocess.run([*base, *upgrade, *invalid], capture_output=True, text=True)
        assert result.returncode and "requires the existing signing certificate" in result.stderr, result
        assert not upgraded.exists() and sha(image) == before
    older = subprocess.run([*installer(args, upgraded, args.archive, args.previous_installer), *upgrade],
                           capture_output=True, text=True)
    assert older.returncode and "unsupported previous build receipt format" in older.stderr, older
    assert not upgraded.exists() and sha(image) == before
    exercise_signed_trial(args, work, upgrade, security, receipt)
    assert sha(image) == before
    new = json.loads(subprocess.check_output([*base, *upgrade, *security]))
    assert new["format"] == 3 and new["secure_boot"] == receipt["secure_boot"], new
    assert new["source_commit"] != receipt["source_commit"], new
    assert new["state_uuid"] == receipt["state_uuid"] and new["home_uuid"] == receipt["home_uuid"], new
    assert new["upgrade"]["verified_authority"]["node_id"] == identity and sha(image) == before, new
    assert new["secure_boot_enforcement_required"] is True, new
    require_setup_mode_refusal(args, work, upgraded)
    with secure_vm(work, upgraded) as c:
        c.login("root", admin)
        check_firmware(c)
        c.send("exit")
        c.login("psios", operator)
        assert json.loads(c.run("psiosctl whoami"))["authority_id"] == identity
        assert json.loads(c.run("cat /psios-deployment.json"))["core_source_commit"] == new["source_commit"]
        status = json.loads(c.run("psiosctl native-status"))
        assert status["secure_boot_required"] is True and status["secure_boot_observation"] == "Enforced", status
    print(f"PASS enrolled Secure Boot and Setup Mode refusal on factory, trial and upgraded media for authority {identity}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--installer", default=REPO / "images/native/create.py", type=Path)
    parser.add_argument("--ovmf-dir", default=Path("/usr/share/OVMF"), type=Path)
    for arg in ("--efi-stub", "--kernel-iso", "--archive", "--previous-archive", "--previous-installer"):
        parser.add_argument(arg, required=True, type=Path)
    with tempfile.TemporaryDirectory(prefix="psios-secure-boot-") as directory:
        exercise(parser.parse_args(), Path(directory))
