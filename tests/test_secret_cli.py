"""Exercise Secret lifecycle commands through a real local authority."""
import base64
from contextlib import closing
import hashlib
import hmac
import json
import os
import sqlite3
import subprocess
import unittest

from support import Failure, Node


class SecretCliTests(unittest.TestCase):
    def setUp(self):
        self.node = Node()
        self.addCleanup(self.node.close)
        self.token = self.node.witness / "owner.token"

    def command(self, *args, token=None):
        return [self.node.binaries / "psiosctl", "--socket", self.node.socket,
                "--token-file", token or self.token, "secret", *args]

    def run_cli(self, *args, data=b"", token=None):
        return subprocess.run(self.command(*args, token=token), input=data,
                              capture_output=True, timeout=10)

    def verify_mac(self, reference, secret):
        message = "verify synthetic fixture"
        result = self.node.perform("secret.mac", {"secret_id": reference["resource_id"], "message": message})
        expected = hmac.new(secret, message.encode(), hashlib.sha256).digest()
        self.assertEqual(base64.b64decode(result["tag"], validate=True), expected)

    def test_cli_preserves_exact_input_and_guards_rotation_and_revocation(self):
        first = "  synthetic UTF-8 键\n\0".encode()
        args = ("put", "cli-vault-entry", "--idempotency-key", "synthetic CLI request")
        imported = self.run_cli(*args, data=first)
        self.assertEqual(imported.returncode, 0, imported.stderr)
        self.assertNotIn(first, imported.stdout + imported.stderr)
        reference = json.loads(imported.stdout)
        self.assertEqual(set(reference), {"resource_id", "version", "digest"})
        replay = self.run_cli(*args, data=first)
        self.assertEqual(replay.returncode, 0, replay.stderr)
        self.assertEqual(json.loads(replay.stdout), reference)
        changed = self.run_cli(*args, data=b"other synthetic bytes")
        self.assertNotEqual(changed.returncode, 0)
        self.assertIn(b"IdempotencyConflict", changed.stderr)
        self.verify_mac(reference, first)

        second = b"synthetic next value\n"
        file = self.node.base / "private-value"
        file.touch(mode=0o600)
        file.write_bytes(second)
        rotated = self.run_cli("rotate", reference["resource_id"], "--revision",
                               reference["version"], "--value-file", file)
        self.assertEqual(rotated.returncode, 0, rotated.stderr)
        self.assertNotIn(second, rotated.stdout + rotated.stderr)
        current = json.loads(rotated.stdout)
        self.assertEqual(current["resource_id"], reference["resource_id"])
        self.assertNotEqual(current["version"], reference["version"])
        self.verify_mac(current, second)
        stale = self.run_cli("rotate", reference["resource_id"], "--revision",
                             reference["version"], data=b"stale retry")
        self.assertNotEqual(stale.returncode, 0)
        self.assertIn(b"Conflict", stale.stderr)
        self.verify_mac(current, second)

        revoked = self.run_cli("revoke", current["resource_id"], "--revision", current["version"])
        self.assertEqual(revoked.returncode, 0, revoked.stderr)
        self.assertEqual(self.node.get(current["resource_id"])["value"]["lifecycle"], "Revoked")
        task = self.node.wait(self.node.submit("secret.mac", {
            "secret_id": current["resource_id"], "message": "after revoke"}))
        self.assertEqual((task["lifecycle"], task["conditions"][0]["type"]),
                         ("Failed", "PermissionDenied"))

    def test_cli_refuses_invalid_and_unapproved_input_before_creating_a_secret(self):
        source = self.node.base / "public-value"
        source.write_bytes(b"synthetic rejected input")
        source.chmod(0o644)
        refused = self.run_cli("put", "public-input", "--value-file", source)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn(b"private regular secret value file", refused.stderr)
        source.chmod(0o600)
        link = self.node.base / "secret-link"
        link.symlink_to(source)
        pipe = self.node.base / "named-pipe"
        os.mkfifo(pipe, mode=0o600)
        for file in (link, pipe):
            self.assertNotEqual(self.run_cli("put", "nonregular-input", "--value-file", file).returncode, 0)
        for data in (b"\xff",):
            self.assertNotEqual(self.run_cli("put", "invalid-input", data=data).returncode, 0)

        master, slave = os.openpty()
        try:
            terminal = subprocess.run(self.command("put", "terminal-input"), stdin=slave,
                                      capture_output=True, timeout=10)
        finally:
            os.close(slave)
            os.close(master)
        self.assertNotEqual(terminal.returncode, 0)
        self.assertIn(b"requires a pipe or a private value file", terminal.stderr)

        agent = self.node.call("Agent.Register", {"name": "without-secret-management"})
        token = self.node.base / "agent.token"
        token.touch(mode=0o600)
        token.write_text(agent["token"])
        denied = self.run_cli("put", "unapproved-input", data=b"synthetic bytes", token=token)
        self.assertNotEqual(denied.returncode, 0)
        self.assertIn(b"PermissionDenied", denied.stderr)
        with closing(sqlite3.connect(self.node.state / "state.db")) as database:
            self.assertEqual(database.execute("SELECT count(*) FROM current WHERE kind='Secret'").fetchone(), (0,))

    def test_cli_size_limits_name_the_actual_bytes_and_accepted_range(self):
        empty = self.run_cli("put", "empty-input", data=b"")
        self.assertEqual(empty.returncode, 1, empty)
        self.assertEqual(empty.stdout, b"")
        self.assertEqual(empty.stderr, b"secret input is 0 bytes, outside the 1..=8192-byte limit\n")

        oversized = self.run_cli("put", "oversized-input", data=b"a" * 8193)
        self.assertEqual(oversized.returncode, 1, oversized)
        self.assertEqual(oversized.stdout, b"")
        self.assertEqual(oversized.stderr,
                         b"secret input is at least 8193 bytes, outside the 1..=8192-byte limit\n")

        big = self.node.base / "oversized-value"
        big.write_bytes(b"a" * 10000)
        big.chmod(0o600)
        from_file = self.run_cli("put", "oversized-file", "--value-file", big)
        self.assertEqual(from_file.returncode, 1, from_file)
        self.assertEqual(from_file.stdout, b"")
        self.assertEqual(
            from_file.stderr,
            f'secret value file "{big}" is 10000 bytes, outside the 1..=8192-byte limit\n'.encode())

        zero = self.node.base / "empty-value"
        zero.touch(mode=0o600)
        empty_file = self.run_cli("put", "empty-file", "--value-file", zero)
        self.assertEqual(empty_file.returncode, 1, empty_file)
        self.assertEqual(
            empty_file.stderr,
            f'secret value file "{zero}" is 0 bytes, outside the 1..=8192-byte limit\n'.encode())

    def test_server_put_and_rotate_size_limits_name_the_actual_bytes_and_range(self):
        with self.assertRaises(Failure) as rejected:
            self.node.call("Secret.Put", {"name": "oversized", "value": "a" * 8193})
        self.assertEqual(rejected.exception.code, "InvalidArgument")
        self.assertEqual(rejected.exception.args[0]["message"],
                         "secret is 8193 bytes, outside the 1..=8192-byte limit")

        boundary = self.run_cli("put", "rotate-boundary", data=b"a" * 8192)
        self.assertEqual(boundary.returncode, 0, boundary.stderr)
        reference = json.loads(boundary.stdout)
        with self.assertRaises(Failure) as rejected_rotation:
            self.node.call("Secret.Rotate", {
                "id": reference["resource_id"],
                "expected_resource_version": reference["version"],
                "value": "a" * 8193,
            })
        self.assertEqual(rejected_rotation.exception.code, "InvalidArgument")
        self.assertEqual(rejected_rotation.exception.args[0]["message"],
                         "secret is 8193 bytes, outside the 1..=8192-byte limit")
