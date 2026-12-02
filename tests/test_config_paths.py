import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

BINARIES = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).absolute()
OLD_PATH_MESSAGE = "use absolute normalized configuration paths"
OLD_NESTING_MESSAGE = "witness must be outside state directory"
FIELDS = ("state_dir", "witness_dir", "socket", "docker_socket")


class ConfigPathMessages(unittest.TestCase):
    """Every rejected configuration path names its field, its value and the violated rule."""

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
        message = result.stderr.strip()
        self.assertTrue(message.startswith("InvalidArgument: "), message)
        self.assertIn(expected, message)
        self.assertNotIn(OLD_PATH_MESSAGE, message)
        self.assertNotIn(OLD_NESTING_MESSAGE, message)

    def test_relative_paths_name_the_field_its_value_and_the_rule(self):
        for field in FIELDS:
            with self.subTest(field=field):
                value = f"relative-{field}"
                self.assert_rejected(
                    {field: value},
                    f'configuration {field} path "{value}" must be an absolute path',
                )

    def test_dotdot_paths_name_the_field_its_value_and_the_rule(self):
        for field in FIELDS:
            with self.subTest(field=field):
                value = f"/tmp/escape-{field}/../final"
                self.assert_rejected(
                    {field: value},
                    f'configuration {field} path "{value}" must not contain ".." components',
                )

    def test_root_paths_name_the_field_and_the_rule(self):
        for field in FIELDS:
            with self.subTest(field=field):
                self.assert_rejected(
                    {field: "/"},
                    f'configuration {field} path "/" must not be the filesystem root',
                )

    def test_witness_inside_state_names_both_directories(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assert_rejected(
                {"state_dir": f"{tmp}/state", "witness_dir": f"{tmp}/state/witness"},
                f'witness directory "{tmp}/state/witness" must not be inside '
                f'state directory "{tmp}/state"',
            )

    def test_state_inside_witness_names_both_directories(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assert_rejected(
                {"witness_dir": f"{tmp}/witness", "state_dir": f"{tmp}/witness/state"},
                f'state directory "{tmp}/witness/state" must not be inside '
                f'witness directory "{tmp}/witness"',
            )

    def test_valid_configuration_still_initializes(self):
        result = self.init({})
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
