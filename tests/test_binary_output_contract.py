"""Binary stdout results share the one-line-error/exit-1 write contract."""
import json
import os
import subprocess
import unittest

from support import Node

FORBIDDEN = ("panicked", "rustc", "RUST_BACKTRACE", "BrokenPipe", "StorageFull")
SINKS = ("/dev/full", "closed-pipe")


class BinaryOutputContract(unittest.TestCase):
    def setUp(self):
        self.node = Node()
        self.addCleanup(self.node.close)
        self.volume = self.node.perform("volume.create", {"name": "binary-output-contract"})
        self.data = self.node.state / "volumes" / self.volume["resource_id"] / "data"
        self.grant = self.node.call("Grant.Issue", {
            "principal_id": "local-owner",
            "actions": ["task.submit", "task.read", "volume.read_chunk"],
            "tool_targets": [self.volume["resource_id"]], "units": 16, "ttl_seconds": 120,
        })
        self.large = bytes(range(256)) * 512
        (self.data / "small").write_bytes(b"hello")
        (self.data / "large").write_bytes(self.large)

    def volume_read(self, path, limit=384 * 1024):
        return [
            self.node.binaries / "psiosctl", "--socket", self.node.socket,
            "--token-file", self.node.witness / "owner.token", "volume-read",
            "--volume", self.volume["resource_id"], "--revision", self.volume["version"],
            "--delegation", self.grant["delegation_ref"]["resource_id"],
            "--max-bytes", str(limit), path,
        ]

    def run_with_sink(self, args, sink):
        if sink == "closed-pipe":
            read_end, write_end = os.pipe()
            os.close(read_end)
            try:
                return subprocess.run(args, stdout=write_end, stderr=subprocess.PIPE, timeout=60)
            finally:
                os.close(write_end)
        with open(sink, "wb") as out:
            return subprocess.run(args, stdout=out, stderr=subprocess.PIPE, timeout=60)

    def assert_contract_failure(self, result):
        self.assertEqual(result.returncode, 1, result)
        stderr = result.stderr.decode()
        self.assertEqual(len(stderr.strip().splitlines()), 1, stderr)
        self.assertTrue(stderr.startswith("cannot write result to stdout: "), stderr)
        for marker in FORBIDDEN:
            self.assertNotIn(marker, stderr)

    def test_small_result_fails_loudly_instead_of_being_dropped(self):
        for sink in SINKS:
            with self.subTest(sink=sink):
                self.assert_contract_failure(
                    self.run_with_sink(self.volume_read("small"), sink))

    def test_large_result_names_stdout_instead_of_a_bare_os_error(self):
        for sink in SINKS:
            with self.subTest(sink=sink):
                self.assert_contract_failure(
                    self.run_with_sink(self.volume_read("large"), sink))

    def test_writable_sink_preserves_bytes_exactly(self):
        result = subprocess.run(self.volume_read("large"), capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, self.large)
        self.assertEqual(result.stderr, b"")


if __name__ == "__main__":
    unittest.main()
