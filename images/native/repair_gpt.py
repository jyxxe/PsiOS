#!/usr/bin/env python3
"""Reconstruct one damaged GPT copy in a stopped native PsiOS raw clone."""
import argparse
import binascii
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

import create
from backup import sync_image
from inspect_gpt import inspect_gpt, pinned_gpt_receipt, read_gpt_regions
from install_source import check_efi
from stage_update import identity, open_cold_raw, publication_parent, require, require_unchanged


def verify_volume_headers(disk, layout, build):
    """Confirm filesystem identity without replaying or changing its journal."""
    with disk.open("rb") as source:
        for name, partition in zip(("state", "home"), layout.partitions[1:], strict=True):
            start, _, _ = partition
            source.seek(start * create.MIB + 1024)
            create.filesystem_superblock(source.read(1024), build[f"{name}_uuid"])


def reconstruct(disk, layout, good):
    sector = create.SECTOR_BYTES
    final_lba = layout.disk_bytes // sector - 1
    primary, backup = (1, 2), (final_lba, final_lba - 32)
    (valid_header, valid_entries), (new_header, new_entries) = (
        (primary, backup) if good == "primary" else (backup, primary))
    header_format = create.GPT_HEADER
    with disk.open("r+b") as raw:
        raw.seek(valid_header * sector)
        header = raw.read(sector)
        require(len(header) == sector, "incomplete authoritative GPT header")
        fields = list(header_format.unpack_from(header))
        header_bytes, first, last = fields[2], fields[7], fields[8]
        require(header_bytes == header_format.size, "repair requires a standard GPT header")
        _, count, entry_size, entries = create.read_gpt_copy(
            raw, valid_header, new_header, valid_entries, (first, last))
        require((count, entry_size) == (128, 128), "repair requires a standard GPT entry array")
        # Address and checksum fields differ between the primary and backup.
        fields[3], fields[5], fields[6], fields[10] = 0, new_header, valid_header, new_entries
        updated = bytearray(sector)
        header_format.pack_into(updated, 0, *fields)
        fields[3] = binascii.crc32(updated[:header_bytes])
        header_format.pack_into(updated, 0, *fields)
        raw.seek(new_entries * sector)
        require(raw.write(entries) == len(entries), "incomplete repaired GPT entry write")
        raw.seek(new_header * sector)
        require(raw.write(updated) == sector, "incomplete repaired GPT header write")


def repair(args):
    build, layout = pinned_gpt_receipt(args.receipt, args.receipt_sha256)
    expected = build["boot_gpt"]
    output = args.output.absolute()
    with publication_parent(output.parent) as parent_fd:
        parent = Path(f"/proc/{os.getpid()}/fd/{parent_fd}")
        require(not os.path.lexists(parent / output.name), f"GPT repair output already exists: {output}")
        with TemporaryDirectory(dir=parent, prefix=".psios-gpt-repair-") as directory:
            work = Path(directory)
            candidate = work / "repaired.raw"
            with create.boot_media.regular_file(args.image) as source:
                initial = os.fstat(source.fileno())
                layout = layout.for_source(initial.st_size)
                original_sha256 = create.copy_stopped_disk(candidate, source.fileno(), layout.disk_bytes)
                with candidate.open("rb") as probe:
                    observed = inspect_gpt(read_gpt_regions(probe.fileno(), layout.disk_bytes), layout, expected)
                require(observed["protective_mbr"] == "Valid", "GPT repair requires a valid protective MBR")
                matches = [name for name in ("primary", "backup") if observed[name]["status"] == "Matched"]
                require(len(matches) == 1, "GPT repair requires exactly one copy matching the trusted receipt")
                check_efi(work, candidate, build["efi_application_sha256"])
                verify_volume_headers(candidate, layout, build)
                reconstruct(candidate, layout, matches[0])
                table = create.validate_layout(work, candidate, layout)
                require(create.boot_gpt_evidence(candidate, layout, table) == expected,
                        "repaired GPT does not match the trusted build receipt")
                sync_image(candidate)
                repaired_sha256 = create.sha256(candidate)
                require(repaired_sha256 != original_sha256, "GPT repair did not produce a changed raw image")
                open_cold_raw(source)
                require_unchanged(args.image, source, identity(initial), original_sha256, "GPT repair source disk")
                os.link(candidate, output.name, dst_dir_fd=parent_fd)
                try:
                    os.fsync(parent_fd)
                except OSError as error:
                    raise ValueError(f"complete repaired image is visible but its publication sync is unconfirmed: "
                                     f"{output.name}") from error
    return {"format": 1, "status": "Repaired", "authoritative_copy": matches[0],
            "source_sha256": original_sha256, "image_sha256": repaired_sha256, "boot_gpt": expected}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image", type=Path, help="stopped raw image")
    parser.add_argument("output", type=Path, help="new raw image path")
    parser.add_argument("--receipt", type=Path, required=True)
    parser.add_argument("--receipt-sha256", required=True)
    args = parser.parse_args()
    try:
        print(json.dumps(repair(args)))
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        parser.exit(1, f"native GPT repair refused: {error}\n")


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
