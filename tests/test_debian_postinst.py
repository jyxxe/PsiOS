"""The core postinst accepts only a dedicated system account for the authority."""
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest


POSTINST = Path(__file__).resolve().parents[1] / "debian" / "psios-core.postinst"
REFUSAL = ("psios requires a dedicated non-root system account with a private "
           "primary group and login disabled")

ADDUSER = """#!/bin/sh
set -eu
printf '%s\\n' "$*" >> "$PSIOS_TEST_ADDUSER_LOG"
"""

ID = """#!/bin/sh
set -eu
[ -z "${PSIOS_TEST_ACCOUNT_MISSING:-}" ] || exit 1
case "$1" in
  -u) printf '%s\\n' "$PSIOS_TEST_UID" ;;
  -g) printf '%s\\n' "$PSIOS_TEST_GID" ;;
  -gn) printf '%s\\n' "$PSIOS_TEST_GROUP" ;;
  *) exit 1 ;;
esac
"""

GETENT = """#!/bin/sh
set -eu
[ -z "${PSIOS_TEST_ACCOUNT_MISSING:-}" ] || exit 2
[ "${1:-}" = passwd ] || exit 1
printf 'psios:x:%s:%s::/nonexistent:%s\\n' "$PSIOS_TEST_UID" "$PSIOS_TEST_GID" "$PSIOS_TEST_SHELL"
"""


class PostinstAccountTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory(prefix="psios-postinst-")
        self.addCleanup(work.cleanup)
        self.work = Path(work.name)
        self.stubs = self.work / "stubs"
        self.stubs.mkdir()
        for name, script in (("adduser", ADDUSER), ("id", ID), ("getent", GETENT)):
            path = self.stubs / name
            path.write_text(script)
            path.chmod(path.stat().st_mode | stat.S_IXUSR)
        self.log = self.work / "adduser.log"

    def configure(self, uid="999", gid="999", group="psios",
                  shell="/usr/sbin/nologin", missing=False):
        environment = dict(os.environ)
        environment.update({
            "PATH": f"{self.stubs}:{environment['PATH']}",
            "PSIOS_TEST_ADDUSER_LOG": str(self.log),
            "PSIOS_TEST_UID": uid,
            "PSIOS_TEST_GID": gid,
            "PSIOS_TEST_GROUP": group,
            "PSIOS_TEST_SHELL": shell,
        })
        if missing:
            environment["PSIOS_TEST_ACCOUNT_MISSING"] = "1"
        return subprocess.run(["sh", str(POSTINST), "configure"],
                              capture_output=True, text=True, timeout=30,
                              env=environment)

    def test_accepts_the_system_account_adduser_creates(self):
        result = self.configure()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertIn("--system --group --no-create-home --home /nonexistent "
                      "--shell /usr/sbin/nologin psios", self.log.read_text())

    def test_accepts_a_disabled_login_shell(self):
        self.assertEqual(self.configure(uid="100", gid="100", shell="/bin/false").returncode, 0)

    def test_refuses_unsafe_or_undedicated_accounts(self):
        cases = {
            "root uid": {"uid": "0"},
            "root gid": {"gid": "0"},
            "shared primary group": {"group": "users"},
            "login shell": {"shell": "/bin/bash"},
            "human uid": {"uid": "1500", "gid": "1500"},
            "human uid at boundary": {"uid": "1000", "gid": "1000"},
            "missing account": {"missing": True},
        }
        for name, overrides in cases.items():
            with self.subTest(name):
                result = self.configure(**overrides)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(result.stderr.strip(), REFUSAL)
                self.assertNotIn("Traceback", result.stderr)


if __name__ == "__main__":
    unittest.main()