#!/usr/bin/env python3
"""Start a prepared PsiOS guest with its own disk, seed and firmware state."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("instance", type=Path)
    parser.add_argument("--ssh-port", type=int, default=2222)
    parser.add_argument("--accel", choices=["auto", "kvm", "tcg"], default="auto")
    parser.add_argument("--serial-log", type=Path, help="write serial output to this file instead of the terminal")
    args = parser.parse_args()
    if not 1 <= args.ssh_port <= 65535:
        parser.error("SSH port must be between 1 and 65535")
    serial = "file:" + str(args.serial_log.resolve()) if args.serial_log else "stdio"
    os.chdir(args.instance)
    manifest = json.loads(Path("manifest.json").read_text())
    if manifest["architecture"] != "amd64":
        parser.error("expected an amd64 instance")
    expected_seed = manifest.get("seed_sha256")
    if not isinstance(expected_seed, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_seed):
        parser.error("expected a lowercase SHA-256 for the prepared NoCloud seed")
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
    if manifest["firmware"] == "OVMF":
        with Path("uefi-code.fd").open("rb") as code:
            if hashlib.file_digest(code, "sha256").hexdigest() != manifest["ovmf"]["code_sha256"]:
                parser.error("OVMF code differs from the prepared instance")
        # The minimal kernel already needs virtio-blk for its root. Present the
        # NoCloud ISO as a read-only block disk on q35 as well.
        seed = "file=seed.iso,format=raw,if=virtio,readonly=on"
        firmware = ["-machine", "q35", "-drive", "if=pflash,format=raw,unit=0,readonly=on,file=uefi-code.fd",
                    "-drive", "if=pflash,format=raw,unit=1,file=uefi-vars.fd"]
    elif manifest["firmware"] != "SeaBIOS":
        parser.error("unknown instance firmware")
    accel = args.accel
    if accel == "auto":
        accel = "kvm" if os.access("/dev/kvm", os.R_OK | os.W_OK) else "tcg"
    command = ["qemu-system-x86_64", "-accel", accel, "-cpu", "host" if accel == "kvm" else "max",
               "-m", "1536", "-smp", "2", "-display", "none", "-monitor", "none", "-serial", serial, *firmware,
               "-drive", "file=system.qcow2,format=qcow2,if=virtio",
               "-drive", seed,
               "-nic", f"user,model=virtio-net-pci,restrict=on,hostfwd=tcp:127.0.0.1:{args.ssh_port}-:22"]
    os.execvp(command[0], command)


if __name__ == "__main__":
    main()
