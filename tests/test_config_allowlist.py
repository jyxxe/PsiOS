import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

BINARIES = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).absolute()
OLD_MESSAGE = "invalid service allowlist or missing control definition digest"
DIGEST = "sha256:" + "ab" * 32


def service(unit, allow_control=False, digest=None):
    entry = {"unit": unit, "manager": "user", "allow_control": allow_control}
    if digest is not None:
        entry["definition_digest"] = digest
    return entry


class ServiceAllowlistMessages(unittest.TestCase):
    """Every rejected allowlist entry names the unit and the violated rule."""

    def init(self, services):
        with tempfile.TemporaryDirectory() as tmp:
            config = {
                "state_dir": f"{tmp}/state",
                "witness_dir": f"{tmp}/witness",
                "socket": f"{tmp}/api.sock",
                "services": services,
            }
            path = Path(tmp) / "config.json"
            path.write_text(json.dumps(config))
            return subprocess.run(
                [str(BINARIES / "psiosd"), "--config", str(path), "init"],
                capture_output=True,
                text=True,
            )

    def assert_rejected(self, services, expected):
        result = self.init(services)
        self.assertEqual(result.returncode, 1, result.stderr)
        message = result.stderr.strip()
        self.assertTrue(message.startswith("InvalidArgument: "), message)
        self.assertIn(expected, message)
        self.assertNotIn(OLD_MESSAGE, message)

    def test_entry_count_names_the_limit_and_actual(self):
        valid = [service(f"svc-{i}.service") for i in range(64)]
        self.assertEqual(self.init(valid).returncode, 0)
        self.assert_rejected(
            valid + [service("svc-64.service")],
            "at most 64 service allowlist entries are allowed (got 65)",
        )

    def test_unit_length_boundary_names_the_limit_and_actual(self):
        stem = "a" * 112  # 112 + len(".service") == 120 bytes
        self.assertEqual(self.init([service(stem + ".service")]).returncode, 0)
        long_unit = "a" * 113 + ".service"
        self.assert_rejected(
            [service(long_unit)],
            f'service unit "{long_unit}" must be at most 120 bytes (got 121)',
        )

    def test_unit_suffix_first_char_and_charset_name_the_unit(self):
        cases = [
            ("nginx", 'service unit "nginx" must end with ".service"'),
            (
                "-nginx.service",
                'service unit "-nginx.service" must start with an ASCII letter or digit',
            ),
            (
                "ngin x.service",
                'service unit "ngin x.service" must use only ASCII letters, digits, "_", ".", "@" and "-"',
            ),
        ]
        for unit, expected in cases:
            with self.subTest(unit=unit):
                self.assert_rejected([service(unit)], expected)

    def test_control_without_digest_names_the_unit(self):
        self.assert_rejected(
            [service("nginx.service", allow_control=True)],
            'service unit "nginx.service" allows control and requires definition_digest',
        )

    def test_digest_format_names_the_unit(self):
        for digest in ["sha256:xyz", "sha256:" + "AB" * 32, "md5:" + "ab" * 32]:
            with self.subTest(digest=digest):
                self.assert_rejected(
                    [service("nginx.service", allow_control=True, digest=digest)],
                    'service unit "nginx.service" definition_digest must be "sha256:" '
                    "followed by 64 lowercase hex characters",
                )

    def test_duplicate_unit_names_the_unit(self):
        self.assert_rejected(
            [service("nginx.service"), service("nginx.service")],
            'service unit "nginx.service" is duplicated in the allowlist',
        )

    def test_valid_allowlist_still_initializes(self):
        result = self.init(
            [
                service("nginx.service"),
                service("psios-api.service", allow_control=True, digest=DIGEST),
            ]
        )
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
