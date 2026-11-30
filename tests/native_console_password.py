"""Verify native operator credential changes against the Linux login path."""
import argparse
import json
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile

from native_disk import REPO, boot, check_clean_shutdown, check_state, password, sha
from native_hostname import refused
from native_upgrade import shutdown


def log_in(console, previous, current):
    console.credentials("psios", previous)
    console.until(b"Login incorrect")
    console.login("psios", current)


def check_original_state(console, baseline):
    node, task, artifact, boot_id = check_state(console)
    assert node == baseline[0] and task["task_id"] == baseline[1]["task_id"] and artifact == baseline[2]
    assert task["deduplicated"] is True
    return boot_id


def exercise(args, work):
    previous, old_hash = password(work, "operator.hash")
    current, new_hash = password(work, "replacement.hash")
    admin, admin_hash = password(work, "admin.hash")
    replace = "printf '%s\\n' " + shlex.quote(new_hash.read_text().strip()) + " | psios-console-password"
    code, variables = work / "code.fd", work / "vars.fd"
    shutil.copyfile(args.ovmf_dir / "OVMF_CODE_4M.fd", code)
    shutil.copyfile(args.ovmf_dir / "OVMF_VARS_4M.fd", variables)
    source, receipt = work / "source.raw", work / "source.json"
    common = ["--kernel-iso", args.kernel_iso, "--core-archive", args.archive, "--core-sha256", sha(args.archive)]
    receipt.write_bytes(subprocess.check_output([sys.executable, "-B", args.installer, source, *common,
        "--console-hash", old_hash, "--root-console-hash", admin_hash], timeout=180))
    receipt.chmod(0o600)

    with boot(work, source, pace_commands=True) as console:
        console.login("psios", previous)
        baseline = check_state(console)
        console.run("grep -q ' /usr/bin/psios-console-password$' /psios-payload.sha256")
        refused(console, "psios-console-password </dev/null", "requires a local root session")
        console.send("exit")
        console.login("root", admin)
        before = console.run("sha256sum /etc/passwd /etc/shadow")
        root_entry = console.run("awk -F: '$1 == \"root\"' /etc/shadow | sha256sum")
        refused(console, "printf 'bad\\n' | psios-console-password", "expected one SHA-512 crypt password hash")
        refused(console, "(umask 077; exec 8>>/run/psios-console-password.lock; flock -x 8; "
                + replace + ")", "another console password change is active")
        console.run("mv /etc/shadow /etc/shadow.original && ln -s shadow.original /etc/shadow")
        refused(console, replace, "unsafe native account database")
        console.run("mv -T /etc/shadow.original /etc/shadow")
        console.run("ln -s shadow /etc/.psios-shadow.pending")
        refused(console, replace, "unsafe pending shadow file")
        assert console.run("sha256sum /etc/passwd /etc/shadow") == before
        console.run("rm /etc/.psios-shadow.pending; umask 077; printf 'interrupted\\n' > /etc/.psios-shadow.pending")
        assert console.run(replace) == "Updated the psios console password."
        assert console.run("stat -c '%u:%g:%a:%h' /etc/shadow") == "0:0:600:1"
        console.run("test ! -e /etc/.psios-shadow.pending && test ! -e /etc/shadow-")
        assert console.run("sha256sum /etc/passwd") == before.splitlines()[0]
        assert console.run("awk -F: '$1 == \"root\"' /etc/shadow | sha256sum") == root_entry
        console.send("exit")
        log_in(console, previous, current)
        assert check_original_state(console, baseline) == baseline[3]
        console.vm.kill()
        assert console.vm.wait(15) == -signal.SIGKILL

    with boot(work, source, pace_commands=True) as console:
        log_in(console, previous, current)
        recovered_boot = check_original_state(console, baseline)
        assert recovered_boot != baseline[3]
        shutdown(console, admin)
    check_clean_shutdown(source)
    print("PASS console password changes authenticated login and survives abrupt power loss", flush=True)

    protected = {path: sha(path) for path in (source, receipt, code, variables)}
    staged = work / "staged"
    report = subprocess.check_output([sys.executable, "-B", args.controller, staged, *common,
        "--upgrade-from", source, "--previous-receipt", receipt, "--previous-receipt-sha256", protected[receipt],
        "--ovmf-code", code, "--ovmf-code-sha256", protected[code],
        "--ovmf-vars", variables, "--ovmf-vars-sha256", protected[variables]], timeout=500)
    assert json.loads(report)["trial"]["status"] == "Verified", report
    candidate = staged / "candidate.raw"
    shutil.copyfile(variables, work / "next-vars.fd")
    with boot(work, candidate, vars_file="next-vars.fd", pace_commands=True) as console:
        log_in(console, previous, current)
        assert check_original_state(console, baseline) != recovered_boot
        shutdown(console, admin)
    check_clean_shutdown(candidate)
    assert {path: sha(path) for path in protected} == protected
    print("PASS staged upgrade preserves login, node and Task and leaves the source unchanged", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--installer", type=Path, default=REPO / "images/native/create.py")
    parser.add_argument("--controller", type=Path, default=REPO / "images/native/stage_update.py")
    parser.add_argument("--ovmf-dir", type=Path, default=Path("/usr/share/OVMF"))
    parser.add_argument("--kernel-iso", type=Path, required=True)
    parser.add_argument("--archive", type=Path, required=True)
    with tempfile.TemporaryDirectory(prefix="psios-native-console-password-") as directory:
        exercise(parser.parse_args(), Path(directory).resolve())
