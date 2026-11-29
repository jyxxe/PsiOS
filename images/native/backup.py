#!/usr/bin/env python3
"""Capture, verify and restore a private cold copy of a native PsiOS raw disk."""
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

import create
from install_source import RECEIPT_LIMIT, check_efi, check_ext4, digest_field, partition_copy
from stage_update import identity, open_cold_raw, publication_parent, publish_bundle, require, require_unchanged, write_receipt


IMAGE = "disk.raw"
RECEIPT = "build-receipt.json"
MANIFEST = "backup.json"
KIND = "NativeColdDisk"


def sync_image(disk):
    disk.chmod(0o600)
    with create.boot_media.regular_file(disk) as file:
        os.fsync(file.fileno())


def verify_disk(work, disk, build, layout):
    table = create.validate_layout(work, disk, layout)
    observed = create.boot_gpt_evidence(disk, layout, table)
    require(build.get("boot_gpt", observed) == observed, "backup GPT identity differs from the build record")
    check_efi(work, disk, build["efi_application_sha256"])
    for index, name in ((1, "state"), (2, "home")):
        expected = build[f"{name}_uuid"]
        with partition_copy(work, disk, layout.partitions[index], f"{name}.ext4") as partition:
            check_ext4(work, partition, expected, name)
            if name == "state":
                marker = create.read_root_file(work, partition, "/deployment-uuid", 64, "0444")
                require(marker == (expected + "\n").encode("ascii"), "backup deployment marker does not match")
    return observed


def capture(args):
    receipt_hash = digest_field(args.receipt_sha256, "pinned build receipt")
    output = args.output.absolute()
    with publication_parent(output.parent) as parent_fd:
        parent = Path(f"/proc/{os.getpid()}/fd/{parent_fd}")
        require(not os.path.lexists(parent / output.name), "backup output already exists")
        with TemporaryDirectory(dir=parent, prefix=".psios-backup-") as directory:
            work = Path(directory)
            bundle = work / "backup"
            bundle.mkdir(mode=0o700)
            receipt = bundle / RECEIPT
            create.boot_media.pinned_copy(args.receipt, receipt, receipt_hash, RECEIPT_LIMIT)
            receipt.chmod(0o600)
            build, layout, _ = create.read_receipt(receipt)
            with create.boot_media.regular_file(args.image) as original:
                before = os.fstat(original.fileno())
                layout = layout.for_source(before.st_size)
                image = bundle / IMAGE
                digest = create.copy_stopped_disk(image, original.fileno(), layout.disk_bytes)
                boot_gpt = verify_disk(work, image, build, layout)
                sync_image(image)
                with create.boot_media.regular_file(receipt) as meta:
                    os.fsync(meta.fileno())
                manifest = {
                    "format": 1, "kind": KIND, "image_bytes": layout.disk_bytes,
                    "image_sha256": digest, "build_receipt_sha256": receipt_hash, "boot_gpt": boot_gpt,
                }
                manifest_sha = write_receipt(bundle, MANIFEST, manifest)
                require_unchanged(args.image, original, identity(before), digest, "backup source disk")
                open_cold_raw(original)
                publish_bundle(bundle, parent_fd, output.name)
    return {"status": "Captured", "backup_sha256": manifest_sha, **manifest}


def backup_manifest(path, expected):
    expected = digest_field(expected, "pinned backup manifest")
    with create.boot_media.regular_file(path) as stream:
        raw = stream.read(RECEIPT_LIMIT + 1)
    require(len(raw) <= RECEIPT_LIMIT and hashlib.sha256(raw).hexdigest() == expected, "backup manifest SHA-256 mismatch")
    contents = json.loads(raw)
    require(isinstance(contents, dict) and set(contents) == {
        "format", "kind", "image_bytes", "image_sha256", "build_receipt_sha256", "boot_gpt",
    } and type(contents["format"]) is int and contents["format"] == 1 and contents["kind"] == KIND
            and type(contents["image_bytes"]) is int, "invalid native backup manifest")
    digest_field(contents["image_sha256"], "backup image")
    digest_field(contents["build_receipt_sha256"], "backup build receipt")
    return contents


@contextmanager
def pinned_bundle(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        yield Path(f"/proc/{os.getpid()}/fd/{fd}")
    finally:
        os.close(fd)


def verify_backup(args, work, restored=None):
    with pinned_bundle(args.backup) as bundle:
        manifest = backup_manifest(bundle / MANIFEST, args.backup_sha256)
        receipt = work / RECEIPT
        create.boot_media.pinned_copy(bundle / RECEIPT, receipt, manifest["build_receipt_sha256"], RECEIPT_LIMIT)
        build, layout, _ = create.read_receipt(receipt)
        layout = layout.for_source(manifest["image_bytes"])
        with create.boot_media.regular_file(bundle / IMAGE) as original:
            before = os.fstat(original.fileno())
            require(before.st_size == layout.disk_bytes, "backup disk capacity differs from the manifest")
            if restored is None:
                open_cold_raw(original)
                disk = Path(f"/proc/{os.getpid()}/fd/{original.fileno()}")
                digest = hashlib.file_digest(original, "sha256").hexdigest()
            else:
                disk = restored
                digest = create.copy_stopped_disk(disk, original.fileno(), layout.disk_bytes)
            require(digest == manifest["image_sha256"], "backup image SHA-256 mismatch")
            require(verify_disk(work, disk, build, layout) == manifest["boot_gpt"], "backup GPT differs from the manifest")
            open_cold_raw(original)
            unchanged = identity(before)
            require(identity(os.fstat(original.fileno())) == unchanged
                    and identity((bundle / IMAGE).lstat()) == unchanged, "backup image changed during verification")
    return manifest


def restore(args):
    output = args.output.absolute()
    with publication_parent(output.parent) as parent_fd:
        parent = Path(f"/proc/{os.getpid()}/fd/{parent_fd}")
        require(not os.path.lexists(parent / output.name), "restore output already exists")
        with TemporaryDirectory(dir=parent, prefix=".psios-restore-") as directory:
            work = Path(directory)
            disk = work / IMAGE
            manifest = verify_backup(args, work, restored=disk)
            sync_image(disk)
            os.link(disk, output.name, dst_dir_fd=parent_fd)
            try:
                os.fsync(parent_fd)
            except OSError as error:
                raise ValueError(f"complete restored disk is visible but its publication sync is unconfirmed: "
                                 f"{output.name}") from error
    return {"status": "Restored", **manifest}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="command", required=True)
    create_backup = subcommands.add_parser("capture", help="capture a stopped and clean raw deployment")
    create_backup.add_argument("image", type=Path)
    create_backup.add_argument("output", type=Path, help="new private backup directory")
    create_backup.add_argument("--receipt", type=Path, required=True)
    create_backup.add_argument("--receipt-sha256", required=True)
    verify = subcommands.add_parser("verify", help="read and verify a backup without modifying it")
    recover = subcommands.add_parser("restore-copy", help="restore an independently verified new raw file")
    for command in (verify, recover):
        command.add_argument("backup", type=Path)
        command.add_argument("--backup-sha256", required=True)
    recover.add_argument("output", type=Path, help="new raw disk file")
    args = parser.parse_args()
    try:
        if args.command == "capture":
            result = capture(args)
        elif args.command == "restore-copy":
            result = restore(args)
        else:
            with TemporaryDirectory(prefix="psios-verify-backup-") as directory:
                result = {"status": "Verified", **verify_backup(args, Path(directory))}
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        parser.exit(1, f"native backup refused: {error}\n")
    print(json.dumps(result))


if __name__ == "__main__":
    main()
