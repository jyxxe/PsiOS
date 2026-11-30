#!/bin/sh
# Run against real system deployments inside the caller's disposable mount namespace.
set -eu

if ! awk '$5 == "/var/lib/flatpak" && / - tmpfs / { found=1 } END { exit !found }' /proc/self/mountinfo; then
    echo 'The Flatpak test requires a private tmpfs at /var/lib/flatpak.' >&2
    exit 1
fi
if [ -n "$(ls -A /var/lib/flatpak)" ]; then
    echo 'The Flatpak test requires an empty installation directory.' >&2
    exit 1
fi
test -x "$1/psiosd"
test -x "$1/psiosctl"
test -x /bin/busybox

workspace=$(mktemp -d /tmp/psios-flatpak.XXXXXXXX)
trap 'rm -rf -- "$workspace"' EXIT
export HOME="$workspace/home" XDG_RUNTIME_DIR="$workspace/run" LC_ALL=C GIO_USE_VFS=local
unset FLATPAK_SYSTEM_DIR
mkdir -m 0700 "$HOME" "$XDG_RUNTIME_DIR"

runtime=org.psios.DiagnosticsRuntime
arch=$(flatpak --default-arch)
mkdir -p "$workspace/runtime/files" "$workspace/runtime/usr/bin"
install -m 0755 /bin/busybox "$workspace/runtime/usr/bin/busybox"
ln -s busybox "$workspace/runtime/usr/bin/sh"
printf '[Runtime]\nname=%s\n' "$runtime" > "$workspace/runtime/metadata"
flatpak build-export --runtime "$workspace/repo" "$workspace/runtime" stable

for app in org.psios.Diagnostics org.psios.SystemGauge; do
    build="$workspace/$app"
    mkdir -p "$build/files/bin"
    printf '[Application]\nname=%s\nruntime=%s/%s/stable\nsdk=%s/%s/stable\ncommand=psi-diagnostics\n' \
        "$app" "$runtime" "$arch" "$runtime" "$arch" > "$build/metadata"
    printf '#!/usr/bin/sh\nprintf "PsiOS diagnostic fixture\\n"\n' > "$build/files/bin/psi-diagnostics"
    chmod 0755 "$build/files/bin/psi-diagnostics"
    flatpak build-finish --command=psi-diagnostics "$build"
    flatpak build-export "$workspace/repo" "$build" stable
done

# The remote contains only the real Flatpak refs just built in this namespace.
flatpak remote-add --system --no-gpg-verify isolated-fixture "file://$workspace/repo"
flatpak install --system --noninteractive --no-related isolated-fixture org.psios.Diagnostics org.psios.SystemGauge

export PSIOS_TEST_BIN_DIR="$1" PSIOS_TEST_FLATPAK=1
python3 -B -m unittest discover -s "$(dirname -- "$0")" -p test_flatpak_inventory.py -v
