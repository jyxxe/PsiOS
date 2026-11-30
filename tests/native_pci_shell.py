"""Verify Shell projection of PCI module links on a native guest's loopback."""
import json
import shlex
from urllib.parse import urlsplit

from native_disk import call


def check_nvme_shell_pci(guest, node, expected):
    grant = call(guest, "Grant.Issue", {"principal_id": "local-owner", "tool_targets": [node],
                 "actions": ["node.pci", "task.submit", "task.read"], "units": 48, "ttl_seconds": 300})
    delegation = grant["delegation_ref"]["resource_id"]
    command = shlex.join(["psiosctl", "shell", "--pci-delegation", delegation])
    sandbox, address, pairing = guest.run(
        'work=$(mktemp -d /tmp/psios-pci-shell.XXXXXX) || exit 1; '
        f'{command} </dev/null > "$work/session" 2> "$work/error" & pid=$!; '
        'for i in $(seq 1 100); do if [ "$(wc -l < "$work/session")" -ge 2 ]; then '
        'printf "%s\\n" "$work"; head -n 2 "$work/session"; exit 0; fi; '
        'kill -0 "$pid" || exit 1; sleep 0.1; done; exit 1'
    ).splitlines()
    origin = urlsplit(address)
    assert origin.scheme == "http" and origin.hostname == "127.0.0.1" and origin.port
    assert pairing.startswith("Pairing code: ") and sandbox.startswith("/tmp/psios-pci-shell.")

    def request(path, body, token=None):
        data = json.dumps(body, separators=(",", ":"))
        headers = [f"POST {path} HTTP/1.1", f"Host: {origin.netloc}", f"Origin: {address}",
                   "Content-Type: application/json", f"Content-Length: {len(data)}", "Connection: close"]
        if token is not None:
            headers.append(f"Authorization: Bearer {token}")
        arguments = shlex.join([*headers, ""])
        fifo = shlex.quote(sandbox + "/request")
        response = guest.run(
            f"mkfifo {fifo} || exit 1; busybox nc -w 8 127.0.0.1 {origin.port} < {fifo} & network=$!; "
            f"exec 3>{fifo}; printf '%s\\r\\n' {arguments} >&3; printf '%s' {shlex.quote(data)} >&3; "
            f'wait "$network" || exit 1; exec 3>&-; rm {fifo}'
        )
        head, _, content = response.partition("\n\n")
        assert head.startswith("HTTP/1.1 ") and content, "guest Shell response was incomplete"
        return int(head.splitlines()[0].split()[1]), json.loads(content)

    status, paired = request("/api/session", {"code": pairing.removeprefix("Pairing code: ")})
    assert status == 200 and paired["observe_pci"] is True
    token = paired["token"]
    route = "/api/node-pci"
    status, plain = request(route, {}, token)
    assert status == 200 and all("driver_module" not in row for row in plain["devices"])
    if plain["next_cursor"] is not None:
        status, error = request(route, {"include_driver_module": True, "cursor": plain["next_cursor"]}, token)
        assert (status, error["error"]["code"]) == (409, "ResyncRequired")
    cursor = None
    observed = {}
    for _ in range(43):
        status, page = request(route, {"include_driver_module": True, "cursor": cursor}, token)
        assert status == 200 and len(page["devices"]) <= 6
        observed.update((row["address"], row["driver_module"]) for row in page["devices"]
                        if "driver_module" in row)
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert cursor is None and observed == expected, (observed, expected)
    ref = grant["grant_ref"]
    call(guest, "Grant.Revoke", {"id": ref["resource_id"], "expected_resource_version": ref["version"]})
    status, error = request(route, {"include_driver_module": True}, token)
    assert (status, error["error"]["code"]) == (403, "PermissionDenied")
    assert request("/api/node", {}, token)[0] == 200
    assert request("/api/logout", {}, token)[0] == 200
    guest.run(f"rm -r -- {shlex.quote(sandbox)}")
    print("Verified native Shell NVMe module attribution, scoped cursors and revocation.")
