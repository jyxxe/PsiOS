#!/usr/bin/env python3
"""Prepare one unbooted, standalone amd64 guest disk and its private NoCloud seed."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import uuid


HERE = Path(__file__).resolve().parent
PACKAGE_LIMIT = 128 * 1024 * 1024
MAX_AUTHORIZED_KEY_BYTES = 16 * 1024


class PackageInputError(ValueError):
    """The --package argument cannot be used to build the seed."""


class AuthorizedKeyError(ValueError):
    pass


class HostToolError(ValueError):
    """A required host executable is unavailable."""


class OutputInputError(ValueError):
    """The --output argument cannot be used to create the instance."""


def check_package(package):
    try:
        metadata = package.stat()
    except FileNotFoundError as error:
        raise PackageInputError(f"Core package {package} does not exist") from error
    except OSError as error:
        raise PackageInputError(f"cannot inspect Core package {package}: {error.strerror}") from error
    if not stat.S_ISREG(metadata.st_mode):
        raise PackageInputError(f"Core package {package} is not a regular file")
    if not 1 <= metadata.st_size <= PACKAGE_LIMIT:
        raise PackageInputError(
            f"Core package {package}: {metadata.st_size} bytes; expected 1..{PACKAGE_LIMIT} bytes"
        )


def stage_package(package, staged):
    label = f"--package {package}"
    try:
        shutil.copyfile(package, staged)
    except OSError as error:
        raise PackageInputError(f"{label}: cannot stage package: {error.strerror}") from error

    try:
        fields = subprocess.check_output(
            ["dpkg-deb", "-W", "--showformat", "${Package} ${Architecture} ${Version}", staged],
            stderr=subprocess.DEVNULL, encoding="utf-8",
        ).split()
    except OSError as error:
        raise PackageInputError(f"{label}: cannot run dpkg-deb: {error.strerror}") from error
    except subprocess.CalledProcessError as error:
        raise PackageInputError(
            f"{label}: dpkg-deb could not read Debian package metadata (exit {error.returncode})"
        ) from error
    except UnicodeDecodeError as error:
        raise PackageInputError(f"{label}: Debian package metadata is not valid UTF-8") from error
    if len(fields) != 3:
        raise PackageInputError(f"{label}: expected a package name, architecture and version")
    name, architecture, version = fields
    if (name, architecture) != ("psios-core", "amd64"):
        raise PackageInputError(f"{label}: expected psios-core/amd64, got {name!r}/{architecture!r}")
    return version


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def read_authorized_key(path):
    label = f"--authorized-key {str(path)!r}"
    try:
        metadata = path.stat()
        if not stat.S_ISREG(metadata.st_mode):
            raise AuthorizedKeyError(f"{label}: expected a regular public key file")
        if metadata.st_size > MAX_AUTHORIZED_KEY_BYTES:
            raise AuthorizedKeyError(
                f"{label}: public key is {metadata.st_size} bytes, limit is {MAX_AUTHORIZED_KEY_BYTES} bytes (16 KiB)"
            )
        pubkey = path.read_text(encoding="utf-8").strip()
    except OSError as error:
        raise AuthorizedKeyError(f"{label}: {error.strerror}") from None
    except UnicodeDecodeError:
        raise AuthorizedKeyError(f"{label}: public key file is not valid UTF-8") from None
    if "\n" in pubkey or not pubkey.startswith(("ssh-ed25519 ", "ssh-rsa ", "ecdsa-sha2-")):
        raise AuthorizedKeyError(f"{label}: expected one OpenSSH public key")
    try:
        subprocess.run(["ssh-keygen", "-lf", path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
    except OSError as error:
        raise AuthorizedKeyError(f"{label}: cannot run ssh-keygen: {error.strerror}") from None
    except subprocess.CalledProcessError as error:
        raise AuthorizedKeyError(f"{label}: ssh-keygen rejected the public key (exit {error.returncode})") from None
    return pubkey


def create(base_path, package, key_path, output, firmware, ovmf_dir):
    base = json.loads((HERE / "base.json").read_text())
    if not base_path.is_file() or base_path.stat().st_size != base["size_bytes"]:
        raise ValueError("unexpected base image size")
    check_package(package)
    pubkey = read_authorized_key(key_path)
    if genisoimage := shutil.which("genisoimage"):
        seed_builder = [genisoimage]
    elif xorriso := shutil.which("xorriso"):
        seed_builder = [xorriso, "-as", "mkisofs"]
    else:
        raise HostToolError("NoCloud seed assembly requires genisoimage or xorriso")
    if os.path.lexists(output):
        raise OutputInputError(f"output path {output} already exists")
    try:
        stage_dir = tempfile.TemporaryDirectory(dir=output.parent, prefix=".psios-qemu-")
    except OSError as error:
        raise OutputInputError(f"cannot create output path {output}: {error.strerror}") from error
    with stage_dir as stage:
        instance = Path(stage) / "instance"
        instance.mkdir(mode=0o700)
        deb = instance / "psios-core.deb"
        version = stage_package(package, deb)
        checksum = digest(deb)
        disk = instance / "system.qcow2"
        shutil.copyfile(base_path, disk)
        if digest(disk) != base["sha256"]:
            raise ValueError("base image differs from the pinned release")
        info = json.loads(subprocess.check_output(["qemu-img", "info", "-f", "qcow2", "--output=json", disk]))
        if info.get("backing-filename"):
            raise ValueError("base image must be standalone")
        subprocess.run(["qemu-img", "resize", "-f", "qcow2", disk, "8G"], check=True)
        with tempfile.TemporaryDirectory(dir=instance) as seed_dir:
            seed = Path(seed_dir)
            shutil.copyfile(deb, seed / "psios-core.deb")
            instance_id = "psios-" + str(uuid.uuid4())
            # JSON is valid YAML. Key comments are data and never reach a shell command.
            config = {
                "users": [{"name": "psios-admin", "shell": "/bin/bash", "lock_passwd": True,
                           "sudo": ["ALL=(ALL) NOPASSWD:ALL"], "ssh_authorized_keys": [pubkey]}],
                "ssh_pwauth": False, "disable_root": True, "package_update": False, "package_upgrade": False,
                "write_files": [
                    {"path": "/usr/local/libexec/psios-provision", "permissions": "0700",
                     "content": (HERE / "provision").read_text()},
                    {"path": "/etc/systemd/system/psios-provision.service", "permissions": "0644",
                     "content": (HERE / "psios-provision.service").read_text()},
                    {"path": "/etc/psios-provision.sha256", "permissions": "0600",
                     "content": checksum + "  psios-core.deb\n"},
                ],
                "runcmd": [["systemctl", "daemon-reload"], ["systemctl", "enable", "--now", "psios-provision.service"]],
            }
            (seed / "user-data").write_text("#cloud-config\n" + json.dumps(config) + "\n")
            (seed / "meta-data").write_text(json.dumps({"instance-id": instance_id, "local-hostname": "psios"}) + "\n")
            subprocess.run([*seed_builder, "-quiet", "-volid", "cidata", "-joliet", "-rock",
                            "-output", (instance / "seed.iso").absolute(), "."], cwd=seed, check=True)
        deb.unlink()
        firmware_inputs = {}
        if firmware == "uefi":
            code = instance / "uefi-code.fd"
            variables = instance / "uefi-vars.fd"
            shutil.copyfile(ovmf_dir / "OVMF_CODE_4M.fd", code)
            shutil.copyfile(ovmf_dir / "OVMF_VARS_4M.fd", variables)
            if code.stat().st_size + variables.stat().st_size != 4 * 1024 * 1024:
                raise ValueError("expected a matching 4 MiB OVMF code and variable-store pair")
            code.chmod(0o400)
            variables.chmod(0o600)
            firmware_inputs = {"code_sha256": digest(code), "initial_vars_sha256": digest(variables)}
        # This manifest marks a fully prepared, unbooted instance. Disk contents
        # and its digest naturally change after the operator starts the guest.
        manifest = {"architecture": "amd64", "firmware": "OVMF" if firmware == "uefi" else "SeaBIOS", "base": base,
                    "instance_id": instance_id, "package_version": version, "package_sha256": checksum,
                    "disk_sha256": digest(disk), "seed_sha256": digest(instance / "seed.iso")}
        if firmware_inputs:
            manifest["ovmf"] = firmware_inputs
        (instance / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
        # Publish the complete directory on the same filesystem without replacing another instance.
        published = subprocess.run(["mv", "--no-clobber", "--no-target-directory", "--", instance, output],
                                   stderr=subprocess.PIPE, text=True)
        # Versions of mv differ in the exit status for an occupied destination.
        if instance.exists() and (published.returncode == 0 or os.path.lexists(output)):
            raise FileExistsError(f"output already exists: {output}")
        if published.returncode:
            raise OSError(f"cannot publish {output}: {published.stderr.strip()}")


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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", type=Path, required=True)
    parser.add_argument("--package", type=Path, required=True)
    parser.add_argument("--authorized-key", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True, help="new directory")
    parser.add_argument("--firmware", choices=["bios", "uefi"], default="bios")
    parser.add_argument("--ovmf-dir", type=Path, default=Path("/usr/share/OVMF"),
                        help="trusted distribution directory containing the standard 4 MiB OVMF pair")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        create(args.base, args.package, args.authorized_key, args.output, args.firmware, args.ovmf_dir)
    except (PackageInputError, AuthorizedKeyError, HostToolError, OutputInputError) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        flush_stdout()
        raise
    flush_stdout()
