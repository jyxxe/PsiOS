#!/usr/bin/env python3
"""Start a prepared PsiOS guest with its own disk, seed and firmware state."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("instance", type=Path)
    parser.add_argument("--ssh-port", type=int, default=2222)
    parser.add_argument("--accel", choices=["auto", "kvm", "tcg"], default="auto")
    parser.add_argument("--serial-log", type=Path, help="write serial output to this file instead of the terminal")
    args = parser.parse_args()
    if not 1 <= args.ssh_port <= 65535:
        parser.error("SSH port must be between 1 and 65535")
    serial = "stdio"
    if args.serial_log:
        try:
            log = args.serial_log.resolve()
            for name in ("manifest.json", "system.qcow2", "seed.iso", "uefi-code.fd", "uefi-vars.fd"):
                source = args.instance.absolute() / name
                collision = log == source.resolve()
                if not collision:
                    try:
                        collision = log.samefile(source)
                    except FileNotFoundError:
                        pass
                if collision:
                    parser.error(f"--serial-log {log} conflicts with instance input {source}")
        except (OSError, RuntimeError) as error:
            parser.error(f"cannot validate --serial-log {args.serial_log}: {error}")
        serial = "file:" + str(log)
    manifest_path = args.instance.absolute() / "manifest.json"
    try:
        os.chdir(args.instance)
        manifest = json.loads(Path(manifest_path.name).read_text(encoding="utf-8"))
    except OSError as error:
        parser.error(f"cannot read instance manifest {manifest_path}: {error.strerror}")
    except UnicodeDecodeError:
        parser.error(f"invalid UTF-8 in instance manifest {manifest_path}")
    except (ValueError, RecursionError) as error:
        parser.error(f"invalid JSON in instance manifest {manifest_path}: {error}")
    if not isinstance(manifest, dict):
        parser.error(f"{manifest_path}: expected a JSON object")
    if manifest.get("architecture") != "amd64":
        parser.error(f"{manifest_path}: expected architecture 'amd64'")
    firmware_name = manifest.get("firmware")
    if firmware_name not in ("SeaBIOS", "OVMF"):
        parser.error(f"{manifest_path}: expected firmware 'SeaBIOS' or 'OVMF'")
    expected_seed = manifest.get("seed_sha256")
    if not isinstance(expected_seed, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_seed):
        parser.error(f"{manifest_path}: expected a lowercase SHA-256 for the prepared NoCloud seed (seed_sha256)")
    try:
        # Check the type without waiting for a writer if seed.iso was replaced by a FIFO.
        fd = os.open("seed.iso", os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as seed_file:
            if not stat.S_ISREG(os.fstat(seed_file.fileno()).st_mode):
                parser.error("NoCloud seed must be a regular file")
            observed_seed = hashlib.file_digest(seed_file, "sha256").hexdigest()
    except OSError as error:
        parser.error(f"cannot read prepared NoCloud seed: {error.strerror}")
    if observed_seed != expected_seed:
        parser.error("NoCloud seed differs from the prepared instance")
    firmware = []
    seed = "file=seed.iso,format=raw,media=cdrom,readonly=on"
    if firmware_name == "OVMF":
        ovmf = manifest.get("ovmf")
        expected_code = ovmf.get("code_sha256") if isinstance(ovmf, dict) else None
        if not isinstance(expected_code, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_code):
            parser.error(f"{manifest_path}: expected a lowercase SHA-256 for ovmf.code_sha256")
        code_path = manifest_path.with_name("uefi-code.fd")
        try:
            # Preserve symlink support but avoid blocking on a FIFO or hashing a device.
            fd = os.open(code_path.name, os.O_RDONLY | os.O_NONBLOCK)
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    parser.error(f"OVMF code must be a regular file: {code_path}")
                with os.fdopen(fd, "rb", closefd=False) as code:
                    observed_code = hashlib.file_digest(code, "sha256").hexdigest()
            finally:
                os.close(fd)
        except OSError as error:
            parser.error(f"cannot read prepared OVMF code {code_path}: {error.strerror}")
        if observed_code != expected_code:
            parser.error("OVMF code differs from the prepared instance")
        # The minimal kernel already needs virtio-blk for its root. Present the
        # NoCloud ISO as a read-only block disk on q35 as well.
        seed = "file=seed.iso,format=raw,if=virtio,readonly=on"
        firmware = ["-machine", "q35", "-drive", "if=pflash,format=raw,unit=0,readonly=on,file=uefi-code.fd",
                    "-drive", "if=pflash,format=raw,unit=1,file=uefi-vars.fd"]
    accel = args.accel
    if accel == "auto":
        accel = "kvm" if os.access("/dev/kvm", os.R_OK | os.W_OK) else "tcg"
    command = ["qemu-system-x86_64", "-accel", accel, "-cpu", "host" if accel == "kvm" else "max",
               "-m", "1536", "-smp", "2", "-display", "none", "-monitor", "none", "-serial", serial, *firmware,
               "-drive", "file=system.qcow2,format=qcow2,if=virtio",
               "-drive", seed,
               "-nic", f"user,model=virtio-net-pci,restrict=on,hostfwd=tcp:127.0.0.1:{args.ssh_port}-:22"]
    try:
        os.execvp(command[0], command)
    except OSError as error:
        parser.error(f"cannot execute {command[0]}: {error.strerror}")


def discard_stdout():
    """Point stdout at /dev/null so a failed buffer cannot re-raise while exiting."""
    try:
        null = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(null, sys.stdout.fileno())
        finally:
            os.close(null)
    except (OSError, ValueError):
        pass


def stdout_error(error):
    reason = error.strerror or str(error)
    return f"cannot write result to stdout: {reason} (os error {error.errno})"


def flush_stdout():
    try:
        sys.stdout.flush()
    except OSError as error:
        discard_stdout()
        sys.exit(stdout_error(error))


if __name__ == "__main__":
    try:
        status = main()
    except SystemExit:
        flush_stdout()
        raise
    flush_stdout()
    sys.exit(status)
