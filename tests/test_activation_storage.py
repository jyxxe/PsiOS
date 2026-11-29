"""Check the cold-storage verification used before a managed native boot."""
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "images" / "native"))

import activation_storage  # noqa: E402  (the installer modules live in images/native)

MIB = 1024 * 1024
SUPERBLOCK_OFFSET = 1024
SUPERBLOCK_BYTES = 1024
RO_COMPAT_OFFSET = 0x64
METADATA_CSUM = 0x400
CHECKSUM_OFFSET = 0x3FC


def mkfs():
    return shutil.which("mke2fs") or shutil.which("mkfs.ext4")


class SuperblockChecksumTest(unittest.TestCase):
    def setUp(self):
        tool = mkfs()
        if tool is None:
            self.skipTest("mke2fs or mkfs.ext4 is required to build a real ext4 image")
        self.directory = tempfile.TemporaryDirectory(prefix="psios-activation-")
        self.addCleanup(self.directory.cleanup)
        image = Path(self.directory.name) / "disk.img"
        with image.open("wb") as handle:
            handle.truncate(16 * MIB)
        command = [tool, "-F", "-q"]
        if Path(tool).name == "mke2fs":
            command += ["-O", "metadata_csum", "-t", "ext4"]
        command.append(str(image))
        subprocess.run(command, check=True, capture_output=True, timeout=120)
        with image.open("rb") as handle:
            handle.seek(SUPERBLOCK_OFFSET)
            self.superblock = handle.read(SUPERBLOCK_BYTES)
        self.assertEqual(len(self.superblock), SUPERBLOCK_BYTES)

    def test_a_real_ext4_superblock_passes_the_hand_written_checksum(self):
        ro_compat = struct.unpack_from("<I", self.superblock, RO_COMPAT_OFFSET)[0]
        self.assertEqual(ro_compat & METADATA_CSUM, METADATA_CSUM,
                         "the fixture must enable metadata_csum so the checksum branch is reachable")
        self.assertEqual(self.superblock[0x175], 1, "the fixture must store a CRC32C superblock checksum")
        self.assertTrue(activation_storage.valid_checksum(self.superblock))
        self.assertNotEqual(struct.unpack_from("<I", self.superblock, CHECKSUM_OFFSET)[0], 0)

    def test_one_changed_superblock_byte_fails_the_checksum(self):
        damaged = bytearray(self.superblock)
        damaged[0x20] ^= 0x01
        self.assertFalse(activation_storage.valid_checksum(bytes(damaged)))

    def test_a_changed_stored_checksum_fails(self):
        damaged = bytearray(self.superblock)
        damaged[CHECKSUM_OFFSET] ^= 0x01
        self.assertFalse(activation_storage.valid_checksum(bytes(damaged)))


class ColdLockTest(unittest.TestCase):
    def test_the_lock_is_exclusive_until_the_first_descriptor_closes(self):
        with tempfile.TemporaryDirectory(prefix="psios-activation-lock-") as directory:
            path = Path(directory) / "disk.img"
            path.write_bytes(b"0" * 4096)
            first = os.open(path, os.O_RDWR)
            try:
                activation_storage.lock_cold(first)
                second = os.open(path, os.O_RDWR)
                try:
                    with self.assertRaises(ValueError):
                        activation_storage.lock_cold(second)
                finally:
                    os.close(second)
            finally:
                os.close(first)
            third = os.open(path, os.O_RDWR)
            try:
                activation_storage.lock_cold(third)
            finally:
                os.close(third)


if __name__ == "__main__":
    unittest.main()
