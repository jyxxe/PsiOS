#!/usr/bin/env python3
"""Verify owner token binding against three actual Linux socket peer UIDs."""

import argparse
import json
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile

from native_disk import REPO, boot, check_clean_shutdown, check_state, password, sha
from native_upgrade import shutdown


FIXTURE = "/run/psios-owner-qa"
CONFIG = f"{FIXTURE}/core.json"
SERVICE = "psios-core-qa"
OUTSIDER = "psios-outsider-qa"
SERVICE_UID = 1100


def as_user(user, command):
    return f"su -s /bin/sh {user} -c {shlex.quote(command)}"


def client(user, credential, command, *, service_uid=SERVICE_UID):
    return as_user(user, f"psiosctl --config {CONFIG} --service-uid {service_uid} "
                         f"--token-file {FIXTURE}/{credential}.token {command}")


def verify_denial(console, command, message):
    result = f"{FIXTURE}/denied"
    console.run(f"if {command} >{result} 2>&1; then exit 1; fi; "
                f"grep -Fq {shlex.quote(message)} {result}")


def install_fixture(console):
    console.run(f"/bin/busybox adduser -D -H -u {SERVICE_UID} -G psios {SERVICE}; "
                f"/bin/busybox adduser -D -H -u 1101 -G psios {OUTSIDER}; "
                f"mkdir -m 755 {FIXTURE}; mkdir -m 700 {FIXTURE}/private; "
                f"mkdir -m 750 {FIXTURE}/socket; chown {SERVICE}:psios {FIXTURE}/private {FIXTURE}/socket")
    config = {"state_dir": f"{FIXTURE}/private/state", "witness_dir": f"{FIXTURE}/private/witness",
              "socket": f"{FIXTURE}/socket/api.sock", "owner_peer_uid": 1000,
              "owner_client": {"service_uid": SERVICE_UID, "credential_file": f"{FIXTURE}/owner.token"}}
    data = shlex.quote(json.dumps(config, separators=(",", ":")))
    console.run(f"umask 022; printf '%s' {data} >{CONFIG}; chmod 0664 {CONFIG}")
    initialize = as_user(SERVICE, f"psiosd --config {CONFIG} init")
    verify_denial(console, initialize, "owner UID binding requires a root-owned configuration")
    console.run(f"chmod 0644 {CONFIG}; {initialize} >/dev/null")
    for credential, user in [("owner", "psios"), ("outsider", OUTSIDER), ("service", SERVICE)]:
        console.run(f"umask 077; cp {FIXTURE}/private/witness/owner.token {FIXTURE}/{credential}.token; "
                    f"chown {user}:psios {FIXTURE}/{credential}.token")
    console.run(as_user("psios", f"test ! -r {FIXTURE}/private/state/state.db && "
                                  f"test ! -r {FIXTURE}/private/witness/owner.token"))


def start_service(console):
    serve = as_user(SERVICE, f"exec psiosd --config {CONFIG} serve")
    probe = client("psios", "owner", "whoami")
    console.run(f"{serve} >{FIXTURE}/service.log 2>&1 </dev/null & echo $! >{FIXTURE}/pid")
    console.run(f"for i in $(seq 1 80); do {probe} >/dev/null 2>&1 && exit 0; sleep .1; done; exit 1")


def stop_service(console):
    console.run(f"pid=$(cat {FIXTURE}/pid); kill -TERM \"$pid\"; "
                "for i in $(seq 1 80); do kill -0 \"$pid\" 2>/dev/null || exit 0; sleep .1; done; exit 1")


def exercise(args, work):
    operator, operator_hash = password(work, "operator.hash")
    admin, root_hash = password(work, "root.hash")
    image = work / "installed.raw"
    subprocess.run([sys.executable, args.installer, image, "--kernel-iso", args.kernel_iso,
                    "--core-archive", args.archive, "--core-sha256", sha(args.archive),
                    "--console-hash", operator_hash, "--root-console-hash", root_hash],
                   check=True, stdout=subprocess.DEVNULL)
    for source, target in [("OVMF_CODE_4M.fd", "code.fd"), ("OVMF_VARS_4M.fd", "vars.fd")]:
        shutil.copyfile(args.ovmf_dir / source, work / target)
    with boot(work, image) as console:
        console.login("psios", operator)
        stock_authority, *_ = check_state(console)
        console.send("exit")
        console.login("root", admin)
        install_fixture(console)
        start_service(console)

        report = json.loads(console.run(client("psios", "owner", "whoami")))
        assert report["principal_id"] == "local-owner" and report["authority_id"] != stock_authority
        assert json.loads(console.run(as_user("psios", f"psiosctl --config {CONFIG} whoami"))) == report
        verify_denial(console, client(SERVICE, "service", "whoami"), "PermissionDenied")
        verify_denial(console, client(OUTSIDER, "outsider", "whoami"), "PermissionDenied")
        verify_denial(console, client("psios", "owner", "whoami", service_uid=1000), "UID")

        command = client("psios", "owner", "submit system.status --key separate-owner")
        submitted = json.loads(console.run(f"printf '{{}}' | {command}"))
        task_id = shlex.quote(submitted["task_id"])
        wait = client("psios", "owner", f"wait {task_id}")
        task = json.loads(console.run(wait))
        assert task["lifecycle"] == "Succeeded", task
        stop_service(console)
        start_service(console)
        assert json.loads(console.run(client("psios", "owner", "whoami"))) == report
        assert json.loads(console.run(wait)) == task
        stop_service(console)

        console.run(as_user(SERVICE, f"psiosd --config {CONFIG} recover-owner") + " >/dev/null")
        console.run(f"umask 077; mv {FIXTURE}/owner.token {FIXTURE}/old-owner.token; "
                    f"cp {FIXTURE}/private/witness/owner.token {FIXTURE}/owner.token; "
                    f"chown psios:psios {FIXTURE}/owner.token")
        start_service(console)
        verify_denial(console, client("psios", "old-owner", "whoami"), "AuthenticationRequired")
        recovered = json.loads(console.run(client("psios", "owner", "whoami")))
        expected = {**report, "authorization_epoch": str(int(report["authorization_epoch"]) + 1)}
        assert recovered == expected, recovered
        assert json.loads(console.run(wait)) == task
        stop_service(console)
        console.send("exit")
        console.login("psios", operator)
        assert check_state(console)[0] == stock_authority
        shutdown(console, admin)
    check_clean_shutdown(image)
    print("PASS separate Linux owner UID, two mismatched peers refused, original Task survives credential recovery")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--installer", type=Path, default=REPO / "images/native/create.py")
    parser.add_argument("--kernel-iso", type=Path, required=True)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--ovmf-dir", type=Path, default=Path("/usr/share/OVMF"))
    with tempfile.TemporaryDirectory(prefix="psios-native-owner-peer-") as directory:
        exercise(parser.parse_args(), Path(directory))
