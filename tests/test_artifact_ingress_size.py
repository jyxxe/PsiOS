"""Artifact ingress size refusals name the actual byte count and the allowed range."""
import os
import subprocess
import unittest

from support import Failure, Node


MAX = 8 * 1024 * 1024
MEDIA = "application/octet-stream"


class ArtifactIngressSize(unittest.TestCase):
    def setUp(self):
        self.n = Node(os.getenv("PSIOS_TEST_BIN_DIR", "target/debug"))
        self.addCleanup(self.n.close)
        node = self.n.call("Node.Get", {})["reference"]["resource_id"]
        self.n.call("Grant.Issue", {"principal_id": "local-owner", "actions": ["artifact.upload"],
                                    "units": 10, "ttl_seconds": 600, "tool_targets": [node]})

    def request(self, key, size):
        return {"key": key, "declared_media_type": MEDIA, "digest": "sha256:" + "0" * 64,
                "size_bytes": size, "ttl_seconds": 600}

    def test_stage_rejection_names_size_and_profile_range(self):
        with self.assertRaises(Failure) as oversized:
            self.n.call("Artifact.Stage", self.request("oversized-stage", MAX + 1))
        self.assertEqual(oversized.exception.code, "QuotaExceeded")
        message = oversized.exception.args[0]["message"]
        self.assertIn(f"{MAX + 1} bytes", message)
        self.assertIn(f"1..={MAX}", message)

        with self.assertRaises(Failure) as empty:
            self.n.call("Artifact.Stage", self.request("empty-stage", 0))
        self.assertEqual(empty.exception.code, "QuotaExceeded")
        message = empty.exception.args[0]["message"]
        self.assertIn("0 bytes", message)
        self.assertIn(f"1..={MAX}", message)

        accepted = self.n.call("Artifact.Stage", self.request("boundary-stage", MAX))
        self.assertIsNone(accepted["artifact_ref"])

    def test_cli_upload_rejection_names_source_size_and_profile_range(self):
        source = self.n.base / "oversized.bin"
        with source.open("wb") as sink:
            sink.truncate(MAX + 1)
        result = subprocess.run(
            [self.n.binaries / "psiosctl", "--socket", self.n.socket,
             "--token-file", self.n.witness / "owner.token",
             "artifact-upload", source, "--key", "oversized-cli"],
            capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertIn("QuotaExceeded", result.stderr)
        self.assertIn(f"{MAX + 1} bytes", result.stderr)
        self.assertIn(f"1..={MAX}", result.stderr)


if __name__ == "__main__":
    unittest.main()
