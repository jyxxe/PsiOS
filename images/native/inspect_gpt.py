#!/usr/bin/env python3
"""Diagnose the two GPT copies of a stopped native PsiOS disk."""
import argparse
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import sys
import uuid

import create
from install_source import RECEIPT_LIMIT, digest_field
from install_target import open_target, read_target


def observe_copy(disk, header_lba, alternate_lba, entries_lba, final_lba, expected, *, first_buffer_lba=0):
    sector_bytes = create.SECTOR_BYTES
    disk.seek((header_lba - first_buffer_lba) * sector_bytes)
    header = disk.read(sector_bytes)
    if len(header) != sector_bytes:
        return {"status": "Invalid", "reason": "incomplete GPT header"}
    fields = create.GPT_HEADER.unpack_from(header)
    first = fields[7]
    if not 34 <= first <= create.ESP[0] * create.MIB // sector_bytes:
        return {"status": "Invalid", "reason": "first usable GPT sector is outside the native layout"}
    if fields[11:13] != (128, 128):
        return {"status": "Invalid", "reason": "unsupported native GPT entry size"}
    try:
        identity, _, _, entries = create.read_gpt_copy(
            disk, header_lba, alternate_lba, entries_lba, (first, final_lba - 33),
            first_buffer_lba=first_buffer_lba)
    except ValueError as error:
        return {"status": "Invalid", "reason": str(error)}
    disk_id = uuid.UUID(bytes_le=identity)
    if disk_id.int == 0:
        return {"status": "Invalid", "reason": "missing GPT disk GUID"}
    actual = {"disk_uuid": str(disk_id), "partition_table_sha256": hashlib.sha256(entries).hexdigest()}
    return {"status": "Matched" if actual == expected else "Mismatch",
            **actual, "first_usable_lba": first}


def revision(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def inspect_gpt(regions, layout, expected):
    final_lba = layout.disk_bytes // create.SECTOR_BYTES - 1
    primary_bytes, backup_bytes = regions
    valid_mbr = create.valid_protective_mbr(primary_bytes[:create.SECTOR_BYTES], final_lba)
    primary = observe_copy(BytesIO(primary_bytes), 1, final_lba, 2, final_lba, expected)
    backup = observe_copy(BytesIO(backup_bytes), final_lba, 1, final_lba - 32, final_lba, expected,
                          first_buffer_lba=final_lba - 32)
    matched = (valid_mbr and primary["status"] == backup["status"] == "Matched"
               and primary["first_usable_lba"] == backup["first_usable_lba"])
    return {
        "format": 1, "status": "Matched" if matched else "RecoveryRequired",
        "size_bytes": layout.disk_bytes, "expected": expected,
        "protective_mbr": "Valid" if valid_mbr else "Invalid",
        "primary": primary, "backup": backup,
    }


def read_gpt_regions(fd, size):
    sector = create.SECTOR_BYTES
    first, last = 34 * sector, 33 * sector
    regions = os.pread(fd, first, 0), os.pread(fd, last, size - last)
    if len(regions[0]) != first or len(regions[1]) != last:
        raise ValueError("incomplete native GPT read")
    return regions


def inspect(image, receipt_path, expected_receipt, *, block_device=False):
    build, layout = pinned_gpt_receipt(receipt_path, expected_receipt)
    expected = build["boot_gpt"]

    if block_device:
        with open_target(image, write=False) as fd:
            identity = read_target(fd, image, allow_loop=False, require_writable=False)
            layout = layout.for_source(identity["size_bytes"])
            before = read_gpt_regions(fd, layout.disk_bytes)
            report = inspect_gpt(before, layout, expected)
            if read_gpt_regions(fd, layout.disk_bytes) != before:
                raise ValueError("block device GPT bytes changed during native inspection")
            if read_target(fd, image, allow_loop=False, require_writable=False) != identity:
                raise ValueError("block device changed during native GPT inspection")
            return {**report, "target": identity}

    with create.boot_media.regular_file(image) as disk:
        opened = os.fstat(disk.fileno())
        layout = layout.for_source(opened.st_size)
        report = inspect_gpt(read_gpt_regions(disk.fileno(), layout.disk_bytes), layout, expected)
        if (revision(os.fstat(disk.fileno())) != revision(opened)
                or revision(image.lstat()) != revision(opened)):
            raise ValueError("raw image changed during native GPT inspection")
    return report


def pinned_gpt_receipt(receipt_path, expected_receipt):
    digest_field(expected_receipt, "pinned receipt")
    with create.boot_media.regular_file(receipt_path) as receipt:
        raw = receipt.read(RECEIPT_LIMIT + 1)
    if len(raw) > RECEIPT_LIMIT or hashlib.sha256(raw).hexdigest() != expected_receipt:
        raise ValueError("build receipt SHA-256 does not match")
    build, layout, _ = create.parse_receipt(raw)
    if "boot_gpt" not in build:
        raise ValueError("build receipt does not include native GPT evidence")
    return build, layout



def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image", type=Path, help="stopped raw image, cold copy or explicit whole-device path")
    parser.add_argument("--block-device", action="store_true", help="hold a supported whole disk exclusively and read-only")
    parser.add_argument("--receipt", type=Path, required=True, help="trusted deployment build receipt")
    parser.add_argument("--receipt-sha256", required=True, help="SHA-256 from the trusted receipt record")
    args = parser.parse_args()
    try:
        report = inspect(args.image, args.receipt, args.receipt_sha256, block_device=args.block_device)
    except (OSError, ValueError, KeyError) as error:
        parser.exit(1, f"native GPT inspection refused: {error}\n")
    print(json.dumps(report))
    return int(report["status"] != "Matched")


def cli():
    try:
        try:
            return main()
        finally:
            # argparse exits after printing help; flush before interpreter shutdown.
            sys.stdout.flush()
    except OSError as error:
        # Discard the failed buffer on shutdown without another write to the sink.
        with open(os.devnull, "wb") as null:
            os.dup2(null.fileno(), sys.stdout.fileno())
        raise SystemExit(f"cannot write result to stdout: {error.strerror or error}") from None


if __name__ == "__main__":
    raise SystemExit(cli())
