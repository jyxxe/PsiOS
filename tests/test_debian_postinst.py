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

# adduser --system exits 13 when the name belongs to an existing non-system
# account; the fixture reproduces that so ordering bugs cannot hide behind a
# permissive stub.
ADDUSER = """#!/bin/sh
set -eu
printf '%s\\n' "$*" >> "$PSIOS_TEST_ADDUSER_LOG"
if [ -e "$PSIOS_TEST_ACCOUNT" ]; then
    uid=$(cut -d: -f3 "$PSIOS_TEST_ACCOUNT")
    if [ "$uid" -ge 1000 ]; then
        printf 'adduser: The user psios already exists and is not a system account.\\n' >&2
        exit 13
    fi
    exit 0
fi
[ -z "${PSIOS_TEST_NOOP:-}" ] || exit 0
printf 'psios:x:%s:%s::/nonexistent:%s\\n' \\
    "$PSIOS_TEST_UID" "$PSIOS_TEST_GID" "$PSIOS_TEST_SHELL" > "$PSIOS_TEST_ACCOUNT"
"""

ID = """#!/bin/sh
set -eu
[ -e "$PSIOS_TEST_ACCOUNT" ] || exit 1
case "$1" in
  -u) cut -d: -f3 "$PSIOS_TEST_ACCOUNT" ;;
  -g) cut -d: -f4 "$PSIOS_TEST_ACCOUNT" ;;
  -gn) printf '%s\\n' "$PSIOS_TEST_GROUP" ;;
  *) exit 1 ;;
esac
"""

GETENT = """#!/bin/sh
set -eu
[ -e "$PSIOS_TEST_ACCOUNT" ] || exit 2
[ "${1:-}" = passwd ] || exit 1
cat "$PSIOS_TEST_ACCOUNT"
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
        self.account = self.work / "passwd"

    def configure(self, uid="999", gid="999", group="psios",
                  shell="/usr/sbin/nologin", existing=True, adduser_noop=False):
        if existing:
            self.account.write_text(f"psios:x:{uid}:{gid}::/nonexistent:{shell}\n")
        environment = dict(os.environ)
        environment.update({
            "PATH": f"{self.stubs}:{environment['PATH']}",
            "PSIOS_TEST_ACCOUNT": str(self.account),
            "PSIOS_TEST_ADDUSER_LOG": str(self.log),
            "PSIOS_TEST_UID": uid,
            "PSIOS_TEST_GID": gid,
            "PSIOS_TEST_GROUP": group,
            "PSIOS_TEST_SHELL": shell,
        })
        if adduser_noop:
            environment["PSIOS_TEST_NOOP"] = "1"
        return subprocess.run(["sh", str(POSTINST), "configure"],
                              capture_output=True, text=True, timeout=30,
                              env=environment)

    def adduser_calls(self):
        return self.log.read_text() if self.log.exists() else ""

    def test_creates_a_missing_system_account(self):
        result = self.configure(existing=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertIn("--system --group --no-create-home --home /nonexistent "
                      "--shell /usr/sbin/nologin psios", self.adduser_calls())

    def test_accepts_an_existing_system_account_without_rerunning_adduser(self):
        result = self.configure()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(self.adduser_calls(), "")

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
            "account lookup fails after adduser": {"existing": False, "adduser_noop": True},
        }
        for name, overrides in cases.items():
            with self.subTest(name):
                result = self.configure(**overrides)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(result.stderr.strip(), REFUSAL)
                self.assertNotIn("Traceback", result.stderr)

    def test_an_existing_human_account_is_refused_before_adduser_runs(self):
        result = self.configure(uid="1500", gid="1500")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stderr.strip(), REFUSAL)
        # adduser would abort with exit 13 here; the postinst must not invoke it.
        self.assertEqual(self.adduser_calls(), "")


if __name__ == "__main__":
    unittest.main()