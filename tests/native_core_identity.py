#!/usr/bin/env python3
"""Boot and stage updates for a native installation with a separate Core UID."""

import argparse
import json
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile

from native_disk import REPO, boot, check_clean_shutdown, check_state, password, sha
from native_upgrade import shutdown


PROFILE = "SeparateOwnerV1"
CORE_UID = 1001


def check_owner(console):
    console.run("test ! -r /var/lib/psios/state.db && test ! -r /var/lib/psios.witness/owner.token")
    assert console.run("stat -c '%u:%g:%a' /run/psios /run/psios/api.sock /run/psios-owner/token").splitlines() == [
        "1001:1000:2750", "1001:1000:660", "1000:1000:600"]
    assert console.run("stat -c '%u:%g:%a' /var/lib/psios /var/lib/psios.witness").splitlines() == [
        "1001:1001:700", "1001:1001:700"]
    manifest = json.loads(console.run("cat /psios-deployment.json"))
    assert manifest["core_service_identity"] == PROFILE
    assert "/psios-core-service-identity" in manifest["payload_sha256"]
    return check_state(console, core_uid=CORE_UID)


def check_task_is_retained(console, baseline):
    node, task, artifact, boot_id = check_owner(console)
    assert node == baseline[0] and task["task_id"] == baseline[1]["task_id"] and artifact == baseline[2]
    assert task["deduplicated"] is True and boot_id != baseline[3]
    return boot_id


def exercise(args, work):
    operator, op_hash = password(work, "operator.hash")
    admin, root_hash = password(work, "root.hash")
    code, variables = work / "code.fd", work / "vars.fd"
    shutil.copyfile(args.ovmf_dir / "OVMF_CODE_4M.fd", code)
    shutil.copyfile(args.ovmf_dir / "OVMF_VARS_4M.fd", variables)
    source, receipt = work / "source.raw", work / "source.json"
    common = ["--kernel-iso", args.kernel_iso, "--core-archive", args.archive, "--core-sha256", sha(args.archive)]
    limits = ["--core-cpu-millicores", "700", "--core-memory-mib", "192", "--core-pids-max", "48"] if args.limited else []
    receipt.write_bytes(subprocess.check_output([sys.executable, "-B", args.installer, source, *common,
        "--console-hash", op_hash, "--root-console-hash", root_hash, "--separate-core-owner", *limits], timeout=180))
    receipt.chmod(0o600)
    assert json.loads(receipt.read_bytes())["core_service_identity"] == PROFILE
    with tempfile.TemporaryDirectory(prefix="installer-profile-", dir=work) as directory:
        validate_factory = """
import sys
import hashlib
import json
from pathlib import Path
from install_source import stage_image

folder, image, receipt = map(Path, sys.argv[1:4])
_, facts = stage_image(folder, image, receipt, sys.argv[4])
assert facts['core_service_identity'] == 'SeparateOwnerV1'
inconsistent = json.loads(receipt.read_bytes())
del inconsistent['core_service_identity']
bad_receipt = folder / 'inconsistent.json'
payload = json.dumps(inconsistent).encode()
bad_receipt.write_bytes(payload)
fresh = folder / 'bad-install'
fresh.mkdir()
try:
    stage_image(fresh, image, bad_receipt, hashlib.sha256(payload).hexdigest())
except ValueError as error:
    assert 'missing from the build receipt' in str(error), error
else:
    raise AssertionError('installer accepted a profile absent from its receipt')
"""
        subprocess.run([sys.executable, "-B", "-c", validate_factory, directory, source, receipt, sha(receipt)],
                       cwd=args.installer.resolve().parent, check=True, timeout=120)

    with boot(work, source, pace_commands=True) as console:
        console.login("psios", operator)
        baseline = check_owner(console)
        if args.limited:
            assert console.run("cat /proc/$(pidof psiosd)/cgroup") == "0::/psios-core"
        console.send("exit")
        console.login("root", admin)
        console.run("grep -q '^psios-core:!:' /etc/shadow")
        console.vm.kill()
        assert console.vm.wait(15) == -signal.SIGKILL

    with boot(work, source, pace_commands=True) as console:
        console.login("psios", operator)
        recovered_boot = check_task_is_retained(console, baseline)
        shutdown(console, admin)
    check_clean_shutdown(source)
    print("PASS installed with separate service ownership, normal CLI, and Task recovery after power loss", flush=True)
    if args.boot_only:
        return

    protected = {path: sha(path) for path in (source, receipt, code, variables)}
    staged = work / "staged"
    report = json.loads(subprocess.check_output([sys.executable, "-B", args.controller, staged, *common,
        "--upgrade-from", source, "--previous-receipt", receipt, "--previous-receipt-sha256", protected[receipt],
        "--ovmf-code", code, "--ovmf-code-sha256", protected[code],
        "--ovmf-vars", variables, "--ovmf-vars-sha256", protected[variables]], timeout=500))
    assert report["trial"]["status"] == "Verified", report
    new_receipt = json.loads((staged / "candidate-build.json").read_bytes())
    assert new_receipt["core_service_identity"] == PROFILE
    assert new_receipt["upgrade"]["verified_authority"]["node_id"] == baseline[0]
    candidate = staged / "candidate.raw"
    shutil.copyfile(variables, work / "next-vars.fd")
    with boot(work, candidate, vars_file="next-vars.fd", pace_commands=True) as console:
        console.login("psios", operator)
        assert check_task_is_retained(console, baseline) != recovered_boot
        shutdown(console, admin)
    check_clean_shutdown(candidate)
    assert {path: sha(path) for path in protected} == protected
    print("PASS staged trial and independently booted candidate preserve the split identity and original authority", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--installer", type=Path, default=REPO / "images/native/create.py")
    parser.add_argument("--controller", type=Path, default=REPO / "images/native/stage_update.py")
    parser.add_argument("--ovmf-dir", type=Path, default=Path("/usr/share/OVMF"))
    parser.add_argument("--kernel-iso", type=Path, required=True)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--limited", action="store_true")
    parser.add_argument("--boot-only", action="store_true")
    with tempfile.TemporaryDirectory(prefix="psios-native-core-identity-") as directory:
        exercise(parser.parse_args(), Path(directory).resolve())
