"""Capture and restore a real stopped native disk with the original Core facts."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from native_disk import REPO, boot, call, check_clean_shutdown, password, sha


def exercise(args, work):
    for kind, name in (("CODE", "code.fd"), ("VARS", "vars.fd")):
        shutil.copyfile(args.ovmf_dir / f"OVMF_{kind}_4M.fd", work / name)
    operator, operator_hash = password(work, "operator.hash")
    admin, root_hash = password(work, "root.hash")
    disk, receipt, bundle, restored = (work / name for name in ("native.raw", "build.json", "backup", "restored.raw"))
    with receipt.open("xb") as output:
        subprocess.run([sys.executable, args.installer, disk, "--kernel-iso", args.kernel_iso,
                        "--core-archive", args.archive, "--core-sha256", sha(args.archive),
                        "--console-hash", operator_hash, "--root-console-hash", root_hash],
                       stdout=output, check=True, timeout=150)
    backup = [sys.executable, args.installer.with_name("backup.py")]
    capture = [*backup, "capture", disk, bundle, "--receipt", receipt, "--receipt-sha256", sha(receipt)]
    with boot(work, disk) as console:
        console.login("psios", operator)
        node = call(console, "Node.Get", {})["reference"]["resource_id"]
        task = json.loads(console.run("printf '{}' | psiosctl submit system.status --key native-cold-backup"))["task_id"]
        result = call(console, "Task.Wait", {"id": task, "timeout_ms": 5000})
        assert result["lifecycle"] == "Succeeded", result
        console.run("printf 'backup persistent home\n' > ~/backup-evidence; sync")
        refused = subprocess.run(capture, capture_output=True, text=True, timeout=150)
        assert refused.returncode == 1 and "lock" in refused.stderr.lower(), refused.stderr
        assert not bundle.exists()
        console.send("exit")
        console.login("root", admin)
        console.send("poweroff")
        assert console.vm.wait(35) == 0

    check_clean_shutdown(disk)
    original = sha(disk)
    captured = json.loads(subprocess.check_output(capture, timeout=210))
    digest = captured["backup_sha256"]
    assert captured["status"] == "Captured" and captured["image_sha256"] == original
    assert digest == sha(bundle / "backup.json")
    assert (bundle.stat().st_mode & 0o777) == 0o700
    files = {p.name: sha(p) for p in bundle.iterdir()}
    assert set(files) == {"disk.raw", "build-receipt.json", "backup.json"}
    assert all((p.stat().st_mode & 0o777) == 0o600 for p in bundle.iterdir())

    verify = [*backup, "verify", bundle, "--backup-sha256", digest]
    recover = [*backup, "restore-copy", bundle, "--backup-sha256", digest, restored]
    assert json.loads(subprocess.check_output(verify, timeout=210))["status"] == "Verified"
    assert json.loads(subprocess.check_output(recover, timeout=210))["status"] == "Restored"
    assert sha(restored) == sha(disk) == original
    assert {p.name: sha(p) for p in bundle.iterdir()} == files
    for command, message in ((capture, "output already exists"), (recover, "restore output already exists"),
                             ([*verify[:-1], "f" * 64], "manifest SHA-256 mismatch")):
        refused = subprocess.run(command, capture_output=True, text=True, timeout=30)
        assert refused.returncode == 1 and message in refused.stderr, refused.stderr

    shutil.copyfile(args.ovmf_dir / "OVMF_VARS_4M.fd", work / "vars.fd")
    with boot(work, restored) as console:
        console.login("psios", operator)
        assert call(console, "Node.Get", {})["reference"]["resource_id"] == node
        assert call(console, "Task.Wait", {"id": task, "timeout_ms": 5000})["result"] == result["result"]
        assert console.run("cat ~/backup-evidence") == "backup persistent home"
        console.send("exit")
        console.login("root", admin)
        console.send("poweroff")
        assert console.vm.wait(35) == 0
    check_clean_shutdown(restored)
    assert sha(disk) == original and {p.name: sha(p) for p in bundle.iterdir()} == files

    with boot(work, restored) as console:
        console.login("psios", operator)
        console.run("printf 'after restore\n' >> ~/backup-evidence; sync")
        console.vm.kill()
        console.vm.wait(15)
    dirty = sha(restored)
    dirty_output = work / "must-not-publish-dirty"
    refused = subprocess.run([*backup, "capture", restored, dirty_output, *capture[-4:]],
                             capture_output=True, text=True, timeout=160)
    assert refused.returncode == 1 and "filesystem must be clean" in refused.stderr, refused.stderr
    assert not dirty_output.exists() and sha(restored) == dirty and sha(disk) == original

    unavailable = work / "missing-recovery-tool"
    empty_path = work / "empty-path"
    empty_path.mkdir()
    refused = subprocess.run([*backup, "capture", work / "unopened.raw", unavailable, *capture[-4:],
                              "--replay-journals"], env={**os.environ, "PATH": str(empty_path)},
                             capture_output=True, text=True, timeout=30)
    assert refused.returncode == 1 and "utility is unavailable: e2fsck" in refused.stderr, refused.stderr
    assert not unavailable.exists()

    recovered_bundle = work / "journal-recovered"
    clean = work / "journal-restored.raw"
    recovery = json.loads(subprocess.check_output(
        [*backup, "capture", restored, recovered_bundle, *capture[-4:], "--replay-journals"], timeout=210))
    assert recovery["format"] == 2 and recovery["journal_recovery"]["source_image_sha256"] == dirty
    assert 3 in recovery["journal_recovery"]["replayed_partitions"], recovery
    assert recovery["journal_recovery"]["e2fsck_sha256"] == sha(Path(shutil.which("e2fsck")).resolve())
    assert recovery["image_sha256"] != dirty and sha(restored) == dirty
    recovery_pin = recovery["backup_sha256"]
    assert recovery_pin == sha(recovered_bundle / "backup.json")
    verify_recovery = [*backup, "verify", recovered_bundle, "--backup-sha256", recovery_pin]
    recover_clean = [*backup, "restore-copy", recovered_bundle, "--backup-sha256", recovery_pin, clean]
    verified = json.loads(subprocess.check_output(verify_recovery, timeout=210))
    assert verified["status"] == "Verified" and verified["journal_recovery"] == recovery["journal_recovery"]
    assert json.loads(subprocess.check_output(recover_clean, timeout=210))["status"] == "Restored"
    assert sha(clean) == recovery["image_sha256"]
    check_clean_shutdown(clean)
    shutil.copyfile(args.ovmf_dir / "OVMF_VARS_4M.fd", work / "vars.fd")
    with boot(work, clean) as console:
        console.login("psios", operator)
        assert call(console, "Node.Get", {})["reference"]["resource_id"] == node
        assert call(console, "Task.Wait", {"id": task, "timeout_ms": 5000})["result"] == result["result"]
        assert console.run("cat ~/backup-evidence") == "backup persistent home\nafter restore"
        console.send("exit")
        console.login("root", admin)
        console.send("poweroff")
        assert console.vm.wait(35) == 0
    check_clean_shutdown(clean)
    assert sha(restored) == dirty

    rejected = work / "rejected.raw"
    contents = bundle / "disk.raw"
    with contents.open("r+b") as raw:
        raw.seek(-17, 2)
        value = raw.read(1)
        raw.seek(-1, 1)
        raw.write(bytes((value[0] ^ 1,)))
    changed = sha(contents)
    for command in (verify, [*recover[:-1], rejected]):
        refused = subprocess.run(command, capture_output=True, text=True, timeout=150)
        assert refused.returncode == 1 and "backup image SHA-256 mismatch" in refused.stderr, refused.stderr
    assert not rejected.exists() and sha(contents) == changed and sha(disk) == original
    print("PASS clean native restore and explicit journal recovery of the untouched power-cut disk")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kernel-iso", type=Path, required=True)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--installer", type=Path, default=REPO / "images/native/create.py")
    parser.add_argument("--ovmf-dir", type=Path, default=Path("/usr/share/OVMF"))
    with tempfile.TemporaryDirectory(prefix="psios-native-cold-backup-") as directory:
        exercise(parser.parse_args(), Path(directory))
