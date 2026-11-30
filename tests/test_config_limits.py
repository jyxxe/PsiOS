import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

BINARIES = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).absolute()
OLD_SCHEDULER = "invalid scheduler limits"
OLD_UPLOAD = "invalid artifact upload history limits"


class ConfigLimitMessages(unittest.TestCase):
    """Every rejected limit names the field, its accepted range and the configured value."""

    def init(self, patch):
        with tempfile.TemporaryDirectory() as tmp:
            config = {
                "state_dir": f"{tmp}/state",
                "witness_dir": f"{tmp}/witness",
                "socket": f"{tmp}/api.sock",
            }
            config.update(patch)
            path = Path(tmp) / "config.json"
            path.write_text(json.dumps(config))
            return subprocess.run(
                [str(BINARIES / "psiosd"), "--config", str(path), "init"],
                capture_output=True,
                text=True,
            )

    def assert_rejected(self, patch, expected):
        result = self.init(patch)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertTrue(result.stderr.startswith("InvalidArgument: "), result.stderr)
        message = result.stderr.strip()
        self.assertIn(expected, message)
        self.assertNotIn(OLD_SCHEDULER, message)
        self.assertNotIn(OLD_UPLOAD, message)

    def test_scheduler_limits_name_the_field_its_range_and_the_configured_value(self):
        cases = [
            ({"workers": 0}, "workers must be between 1 and 16 (got 0)"),
            ({"workers": 17}, "workers must be between 1 and 16 (got 17)"),
            ({"queue_limit": 0}, "queue limit must be between 1 and 4096 (got 0)"),
            ({"queue_limit": 4097}, "queue limit must be between 1 and 4096 (got 4097)"),
            (
                {"queue_limit": 8, "principal_queue_limit": 9},
                "principal queue limit must be between 1 and the queue limit 8 (got 9)",
            ),
            (
                {"queue_limit": 8, "principal_queue_limit": 0},
                "principal queue limit must be between 1 and the queue limit 8 (got 0)",
            ),
            (
                {"recovery_queue_limit": 17},
                "recovery queue limit must be at most 16 (got 17)",
            ),
            (
                {"tick_ms": 4},
                "scheduler tick must be between 5 and 5000 milliseconds (got 4)",
            ),
            (
                {"tick_ms": 5001},
                "scheduler tick must be between 5 and 5000 milliseconds (got 5001)",
            ),
        ]
        for patch, expected in cases:
            with self.subTest(patch=patch):
                self.assert_rejected(patch, expected)

    def test_upload_history_limits_name_the_field_its_range_and_the_configured_value(self):
        cases = [
            (
                {"artifact_upload_history": {"per_principal": 0, "node": 0}},
                "artifact upload history per-principal limit must be between 1 and 4096 (got 0)",
            ),
            (
                {"artifact_upload_history": {"per_principal": 4096, "node": 8}},
                "artifact upload history node limit must be between the per-principal limit 4096 and 65536 (got 8)",
            ),
            (
                {"artifact_upload_history": {"per_principal": 8, "node": 65537}},
                "artifact upload history node limit must be between the per-principal limit 8 and 65536 (got 65537)",
            ),
        ]
        for patch, expected in cases:
            with self.subTest(patch=patch):
                self.assert_rejected(patch, expected)

    def test_boundary_and_default_values_are_still_accepted(self):
        cases = [
            {},
            {"workers": 1},
            {"workers": 16},
            {"queue_limit": 1},
            {"queue_limit": 4096},
            {"queue_limit": 8, "principal_queue_limit": 1},
            {"queue_limit": 8, "principal_queue_limit": 8},
            {"recovery_queue_limit": 16},
            {"tick_ms": 5},
            {"tick_ms": 5000},
            {"artifact_upload_history": {"per_principal": 1, "node": 1}},
            {"artifact_upload_history": {"per_principal": 4096, "node": 65536}},
        ]
        for patch in cases:
            with self.subTest(patch=patch):
                result = self.init(patch)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stderr, "")
                self.assertIn("Initialized", result.stdout)
