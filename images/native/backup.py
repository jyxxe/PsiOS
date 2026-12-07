#!/usr/bin/env python3
"""Capture, verify and restore a private cold copy of a native PsiOS raw disk."""
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import uuid

import create
from install_source import RECEIPT_LIMIT, check_efi, digest_field
from stage_update import identity, open_cold_raw, publication_parent, publish_bundle, require, require_unchanged, write_receipt


IMAGE = "disk.raw"
RECEIPT = "build-receipt.json"
MANIFEST = "backup.json"
KIND = "NativeColdDisk"


def sync_image(disk):
    disk.chmod(0o600)
    with create.boot_media.regular_file(disk) as file:
        os.fsync(file.fileno())


def verify_disk(work, disk, build, layout, *, replay_journals=False, tools=None):
    table = create.validate_layout(work, disk, layout)
    observed = create.boot_gpt_evidence(disk, layout, table)
    require(build.get("boot_gpt", observed) == observed, "backup GPT identity differs from the build record")
    check_efi(work, disk, build["efi_application_sha256"])
    recovered = []
    for index, name in ((1, "state"), (2, "home")):
        expected = build[f"{name}_uuid"]
        require(uuid.UUID(expected).int != 0, f"backup {name} UUID must be nonzero")
        partition, replayed = create.check_filesystem(work, disk, index, expected, layout,
                                                     allow_replay=replay_journals, tools=tools)
        try:
            if name == "state":
                marker = create.read_root_file(work, partition, "/deployment-uuid", 64, "0444")
                require(marker == (expected + "\n").encode("ascii"), "backup deployment marker does not match")
            if replayed:
                recovered.append(index + 1)
        finally:
            partition.unlink()
    return observed, recovered


def capture(args):
    receipt_hash = digest_field(args.receipt_sha256, "pinned build receipt")
    output = args.output.absolute()
    with publication_parent(output.parent) as parent_fd:
        parent = Path(f"/proc/{os.getpid()}/fd/{parent_fd}")
        require(not os.path.lexists(parent / output.name), f"backup output already exists: {output}")
        with TemporaryDirectory(dir=parent, prefix=".psios-backup-") as directory:
            work = Path(directory)
            bundle = work / "backup"
            bundle.mkdir(mode=0o700)
            receipt = bundle / RECEIPT
            create.boot_media.pinned_copy(args.receipt, receipt, receipt_hash, RECEIPT_LIMIT)
            receipt.chmod(0o600)
            build, layout, _ = create.read_receipt(receipt)
            tools = None
            if args.replay_journals:
                tools = create.boot_media.BootTools()
                tools.command(["e2fsck"], None)
            with create.boot_media.regular_file(args.image) as original:
                before = os.fstat(original.fileno())
                layout = layout.for_source(before.st_size)
                image = bundle / IMAGE
                original_digest = create.copy_stopped_disk(image, original.fileno(), layout.disk_bytes)
                boot_gpt, recovered = verify_disk(work, image, build, layout, replay_journals=args.replay_journals,
                                                 tools=tools)
                sync_image(image)
                with create.boot_media.regular_file(receipt) as meta:
                    os.fsync(meta.fileno())
                manifest = {
                    "format": 1, "kind": KIND, "image_bytes": layout.disk_bytes,
                    "image_sha256": original_digest, "build_receipt_sha256": receipt_hash, "boot_gpt": boot_gpt,
                }
                if recovered:
                    repaired_digest = create.sha256(image)
                    require(repaired_digest != original_digest, "journal recovery did not produce a new disk digest")
                    executable = tools.receipt()["executable_sha256"]["e2fsck"]
                    manifest.update(format=2, image_sha256=repaired_digest, journal_recovery={
                        "source_image_sha256": original_digest, "replayed_partitions": recovered,
                        "e2fsck_sha256": executable,
                    })
                manifest_sha = write_receipt(bundle, MANIFEST, manifest)
                require_unchanged(args.image, original, identity(before), original_digest, "backup source disk")
                open_cold_raw(original)
                if tools is not None:
                    tools.receipt()
                publish_bundle(bundle, parent_fd, output.name)
    return {"status": "Captured", "backup_sha256": manifest_sha, **manifest}


def backup_manifest(path, expected):
    expected = digest_field(expected, "pinned backup manifest")
    with create.boot_media.regular_file(path) as stream:
        raw = stream.read(RECEIPT_LIMIT + 1)
    require(len(raw) <= RECEIPT_LIMIT and hashlib.sha256(raw).hexdigest() == expected, "backup manifest SHA-256 mismatch")
    contents = json.loads(raw)
    fields = {
        "format", "kind", "image_bytes", "image_sha256", "build_receipt_sha256", "boot_gpt",
    }
    require(isinstance(contents, dict) and type(contents.get("format")) is int
            and contents["format"] in (1, 2), "unsupported native backup manifest")
    if contents["format"] == 2:
        fields.add("journal_recovery")
    require(set(contents) == fields and contents["kind"] == KIND
            and type(contents["image_bytes"]) is int, "invalid native backup manifest")
    digest_field(contents["image_sha256"], "backup image")
    digest_field(contents["build_receipt_sha256"], "backup build receipt")
    if contents["format"] == 2:
        recovery = contents["journal_recovery"]
        require(isinstance(recovery, dict) and set(recovery) == {
            "source_image_sha256", "replayed_partitions", "e2fsck_sha256",
        }
                and recovery["replayed_partitions"] in ([2], [3], [2, 3])
                and all(type(number) is int for number in recovery["replayed_partitions"]),
                "invalid native backup journal recovery evidence")
        original = digest_field(recovery["source_image_sha256"], "pre-recovery backup source")
        digest_field(recovery["e2fsck_sha256"], "journal recovery executable")
        require(original != contents["image_sha256"], "invalid identical source and recovered backup digests")
    return contents


@contextmanager
def pinned_bundle(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        yield Path(f"/proc/{os.getpid()}/fd/{fd}")
    finally:
        os.close(fd)


@contextmanager
def located_bundle(path):
    """Report pinned bundle files by the caller's path, not this process's fd."""
    with pinned_bundle(path) as bundle:
        try:
            yield bundle
        except (OSError, ValueError) as error:
            message = str(error)
            located = message.replace(str(bundle), str(path))
            if located == message:
                raise
            raise ValueError(located) from error


def verify_backup(args, work, restored=None):
    with located_bundle(args.backup) as bundle:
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
            boot_gpt, _ = verify_disk(work, disk, build, layout)
            require(boot_gpt == manifest["boot_gpt"], "backup GPT differs from the manifest")
            open_cold_raw(original)
            unchanged = identity(before)
            require(identity(os.fstat(original.fileno())) == unchanged
                    and identity((bundle / IMAGE).lstat()) == unchanged, "backup image changed during verification")
    return manifest


def restore(args):
    output = args.output.absolute()
    with publication_parent(output.parent) as parent_fd:
        parent = Path(f"/proc/{os.getpid()}/fd/{parent_fd}")
        require(not os.path.lexists(parent / output.name), f"restore output already exists: {output}")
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
    create_backup.add_argument("--replay-journals", action="store_true",
                               help="replay pending ext4 journals on the private backup copy")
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
