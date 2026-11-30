"""Backup byte-limit refusals name the offending file or backup, its size, and the limit."""
import json
import os
import subprocess
import unittest

from support import Node, target


class BackupByteLimitDiagnostics(unittest.TestCase):
    def setUp(self):
        self.node = Node(os.getenv("PSIOS_TEST_BIN_DIR", "target/debug"))
        self.addCleanup(self.node.close)
        self.volume = self.node.perform("volume.create", {"name": "limit-diagnostics"})
        self.tree = self.node.state / "volumes" / self.volume["resource_id"] / "data"

    def configure(self, limit):
        node = self.node
        node.stop()
        config = json.loads(node.config.read_text())
        config["backup_max_bytes"] = limit
        node.config.write_text(json.dumps(config))
        node.start()

    def test_capture_refusal_names_file_size_and_remaining_limit(self):
        (self.tree / "oversized.bin").write_bytes(b"x" * 96)
        self.configure(64)
        failed = self.node.wait(self.node.submit("backup.create", target(self.volume)))
        self.assertEqual((failed["lifecycle"], failed["conditions"][0]["type"]),
                         ("Failed", "QuotaExceeded"), failed)
        message = failed["conditions"][0]["message"]
        self.assertIn("oversized.bin", message)
        self.assertIn("96 bytes", message)
        self.assertIn("64 bytes remaining", message)
        self.assertIn("64-byte backup limit", message)

    def test_export_refusal_names_backup_actual_size_and_limit(self):
        (self.tree / "payload.bin").write_bytes(b"y" * 128)
        backup = self.node.perform("backup.create", target(self.volume))
        manifest = json.loads(
            (self.node.state / "backups" / backup["resource_id"] / "manifest.json").read_text())
        total = int(manifest["total_bytes"])
        self.assertGreater(total, 64)
        agent = self.node.call("Agent.Register", {"name": "limit-export"})
        self.node.call("Grant.Issue", {"principal_id": agent["principal_id"], "units": 1,
                                       "ttl_seconds": 300, "actions": ["backup.export"],
                                       "tool_targets": [backup["resource_id"]]})
        token = self.node.base / "export.token"
        token.touch(mode=0o600)
        token.write_text(agent["token"])
        reference = self.node.base / "reference.json"
        reference.write_text(json.dumps(backup))
        output = self.node.base / "limited-export"
        result = subprocess.run(
            [self.node.binaries / "psiosctl", "--socket", self.node.socket,
             "--token-file", token, "backup-export", "--output", output,
             "--max-bytes", "64", reference],
            capture_output=True, text=True, timeout=45)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertEqual(result.stdout, "")
        self.assertIn(backup["resource_id"], result.stderr)
        self.assertIn(f"{total} bytes", result.stderr)
        self.assertIn("64-byte limit", result.stderr)
        self.assertFalse(output.exists())


if __name__ == "__main__":
    unittest.main()
