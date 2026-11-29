"""Run an offline Flatpak app in a privately mounted runtime on native PsiOS."""
import argparse
import json
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile

from native_disk import boot, check_clean_shutdown, password, sha


def exercise(args, work):
    for source, target in (("OVMF_CODE_4M.fd", "code.fd"), ("OVMF_VARS_4M.fd", "vars.fd")):
        shutil.copyfile(Path("/usr/share/OVMF") / source, work / target)
    operator, operator_hash = password(work, "operator.hash")
    admin, admin_hash = password(work, "root.hash")
    system = work / "native.raw"
    runtime = work / "flatpak.raw"
    subprocess.run(["cp", "--sparse=always", "--", args.runtime_disk, runtime], check=True, timeout=30)
    assert sha(runtime) == args.runtime_sha256, "the runtime fixture digest changed while copying"
    subprocess.run([sys.executable, "-B", args.installer, system, "--kernel-iso", args.kernel_iso,
                    "--core-archive", args.archive, "--core-sha256", sha(args.archive),
                    "--console-hash", operator_hash, "--root-console-hash", admin_hash],
                   check=True, stdout=subprocess.DEVNULL, timeout=180)

    with boot(work, system, extra_disk=runtime, pace_commands=True) as guest:
        guest.login("psios", operator)
        assert guest.run("id -u") == "1000"
        identity = json.loads(guest.run("psiosctl whoami"))
        assert identity["principal_id"] == "local-owner"
        guest.send("exit")
        guest.login("root", admin)
        guest.run('awk \'$5 == "/" && / - tmpfs psios-system / {ok=1} END {exit !ok}\' /proc/self/mountinfo')
        guest.run('for net in /sys/class/net/*; do test ! -e "$net/device" || exit 1; done')

        device = guest.run("blkid | awk '/LABEL=\"PSIOS_FLAT_QA\"/ {sub(/:$/, \"\", $1); print $1}'")
        assert device in ("/dev/vda", "/dev/vdb"), device
        root = "/mnt/flatpak-qa"
        guest.run(f"mkdir {root} && mount -t ext4 -o ro,noload,nodev,nosuid {device} {root}")
        for name in ("dev", "proc", "sys"):
            guest.run(f"mount -o bind /{name} {root}/{name}")
        for name, mode in (("run", "0755"), ("tmp", "1777"), ("home", "0755")):
            guest.run(f"mount -t tmpfs -o mode={mode} tmpfs {root}/{name}")
        guest.run(f"chroot {root} /bin/busybox install -d -m 0700 -o 1000 -g 1000 /home/psios /run/user/1000")

        launch = ('test "$(id -u)" = 1000; '
                  'export HOME=/home/psios XDG_RUNTIME_DIR=/run/user/1000 GIO_USE_VFS=local; '
                  'export XDG_DATA_DIRS=/usr/share:/var/lib/flatpak/exports/share; '
                  'exec dbus-run-session -- flatpak run --system org.psios.Diagnostics')
        pivot = (f"mount --make-rprivate /; cd {root}; pivot_root . .previous; cd /; "
                 'umount -l /.previous; '
                 f"exec /bin/busybox su -s /bin/sh -c {shlex.quote(launch)} psios")
        command = f"unshare -m /bin/sh -ec {shlex.quote(pivot)}"
        result = guest.run(command + ' 2>&1; echo "flatpak-status=$?"').splitlines()
        assert result.count("PsiOS diagnostic fixture") == 1 and result[-1] == "flatpak-status=0", result

        for name in ("home", "tmp", "run", "sys", "proc", "dev"):
            guest.run(f"umount {root}/{name}")
        guest.run(f"umount {root}")
        guest.send("exit")
        guest.login("psios", operator)
        assert json.loads(guest.run("psiosctl whoami")) == identity
        guest.send("exit")
        guest.login("root", admin)
        guest.send("poweroff")
        assert guest.vm.wait(35) == 0

    check_clean_shutdown(system)
    assert sha(runtime) == args.runtime_sha256, "the read-only Flatpak fixture changed during the run"
    print("Native PsiOS retained its authenticated Core while UID 1000 ran the offline Flatpak app.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("--installer", "--archive", "--kernel-iso"):
        parser.add_argument(flag, type=Path, required=True)
    parser.add_argument("--runtime-disk", type=Path, required=True,
                        help="ext4 image labeled PSIOS_FLAT_QA with the provisioned Flatpak test app")
    parser.add_argument("--runtime-sha256", required=True)
    args = parser.parse_args()
    if not re.fullmatch(r"[0-9a-f]{64}", args.runtime_sha256):
        parser.error("--runtime-sha256 requires a lowercase SHA-256 digest")
    if sha(args.runtime_disk) != args.runtime_sha256:
        parser.error("runtime fixture digest mismatch")
    with tempfile.TemporaryDirectory(prefix="psios-native-flatpak-") as directory:
        exercise(args, Path(directory))


if __name__ == "__main__":
    main()
