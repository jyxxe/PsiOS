"""Compare paginated Task evidence with a real native Linux module table."""
import argparse
import json
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import time

from native_disk import REPO, boot, call, check_clean_shutdown, password, sha, stage_guest_token
from native_upgrade import shutdown
from test_mcp_tasks import LEGACY, PROFILE, task_params


TOOL = "node.kernel_modules"


def observe(console, key, delegation, parameters, *, error=None):
    payload = shlex.quote(json.dumps(parameters, separators=(",", ":")))
    enrolled = shlex.quote(delegation)
    accepted = json.loads(console.run(f"printf '%s' {payload} | psiosctl submit {TOOL} --key {key} --delegation {enrolled}"))
    outcome = call(console, "Task.Wait", {"id": accepted["task_id"], "timeout_ms": 5000})
    if error:
        assert outcome["lifecycle"] == "Failed" and outcome["conditions"][0]["type"] == error, outcome
        return None
    assert outcome["lifecycle"] == "Succeeded", outcome
    reference, = outcome["result"]["artifact_refs"]
    return reference, call(console, "Artifact.Read", {"reference": reference})


def kernel_table(console):
    table = console.run("awk '{ print $1, $2, $3, $4, $5 }' /proc/modules")
    rows = []
    for line in table.splitlines():
        name, size, count, users, state = line.split()
        related = users.rstrip(",").split(",") if users != "-" else []
        rows.append(dict(name=name, size_bytes=int(size), state=state,
                         reference_count=None if count == "-" else int(count),
                         permanent=None if count == "-" else "[permanent]" in related,
                         used_by=None if count == "-" else sorted(set(related) - {"[permanent]"})))
    return sorted(rows, key=lambda row: row["name"])



def check_mcp(console, node, expected):
    agent = call(console, "Agent.Register", {"name": "native-kernel-modules-stdio", "peer_uid": 1000})
    grant_params = {"principal_id": agent["principal_id"], "actions": [TOOL, "task.submit", "task.read"],
                    "units": 10, "ttl_seconds": 300}
    scoped = call(console, "Grant.Issue", dict(grant_params, tool_targets=[node]))["delegation_ref"]["resource_id"]
    unrestricted = call(console, "Grant.Issue", grant_params)["delegation_ref"]["resource_id"]
    token = stage_guest_token(console, agent["token"])

    def exchange(method, parameters, protocol, flags="", delegation=scoped):
        frames = []
        if protocol == LEGACY:
            frames.extend([
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": LEGACY,
                    "capabilities": {}, "clientInfo": {"name": "native-modules-test", "version": "1"}}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
            ])
        frames.append({"jsonrpc": "2.0", "id": 2, "method": method, "params": parameters})
        payload = " ".join(shlex.quote(json.dumps(frame, separators=(",", ":"))) for frame in frames)
        count = 2 if protocol == LEGACY else 1
        command = (
            'work=$(mktemp -d /tmp/psios-modules-mcp.XXXXXX) && '
            'trap \'rm -rf -- "$work"\' EXIT && mkfifo "$work/in" "$work/out" || exit 1; '
            f'/bin/psios-mcp --socket /run/psios/api.sock --service-uid 1000 --token-file {shlex.quote(token)} '
            f'--delegation {shlex.quote(delegation)} --protocol {protocol} {flags} < "$work/in" > "$work/out" & worker=$!; '
            f'exec 3>"$work/in" 4<"$work/out"; printf \'%s\\n\' {payload} >&3; '
            f'for i in $(seq 1 {count}); do IFS= read -r -t 15 reply <&4 || exit 1; '
            'printf \'%s\\n\' "$reply"; done; exec 3>&- 4<&-; wait "$worker"'
        )
        replies = [json.loads(line) for line in console.run(command).splitlines()]
        if protocol == LEGACY:
            assert replies[0]["id"] == 1 and replies[0]["result"]["protocolVersion"] == LEGACY, replies
        reply = replies[-1]
        assert reply["id"] == 2 and "result" in reply, reply
        return reply["result"]

    enabled = "--tool " + TOOL
    assert exchange("tools/list", {}, LEGACY)["tools"] == []
    assert exchange("tools/list", {}, LEGACY, enabled, unrestricted)["tools"] == []
    descriptor, = exchange("tools/list", {}, LEGACY, enabled)["tools"]
    assert descriptor["name"] == TOOL and descriptor["annotations"]["readOnlyHint"] is True
    assert descriptor["inputSchema"]["properties"]["cursor"]["properties"]["offset"]["maximum"] == 511
    request = {"name": TOOL, "arguments": {"limit": 1}}
    first = exchange("tools/call", request, LEGACY, enabled)["structuredContent"]["result"]
    assert first["modules"] == expected[:1] and first["next_cursor"], first
    continuation = dict(request, arguments={"limit": 1, "cursor": first["next_cursor"]})
    second = exchange("tools/call", continuation, LEGACY, enabled)["structuredContent"]["result"]
    assert second["modules"] == expected[1:2] and second["snapshot_digest"] == first["snapshot_digest"]

    modern = f"{enabled} --tasks-endpoint native-kernel-modules --tasks-ttl-seconds 300"
    pending = exchange("tools/call", task_params(request, invocation="native-kernel-module-inventory"), PROFILE, modern)
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        view = exchange("tasks/get", task_params({"taskId": pending["taskId"]}), PROFILE, modern)
        if view["status"] == "completed":
            actual = view["result"]["structuredContent"]["result"]
            assert actual["modules"] == expected[:1] and actual["snapshot_digest"] == first["snapshot_digest"]
            break
        assert view["status"] == "working", view
    else:
        raise AssertionError("MCP module observation did not complete")
    console.run("rm -- " + shlex.quote(token))


def exercise(args, work):
    operator, operator_hash = password(work, "operator.hash")
    admin, admin_hash = password(work, "root.hash")
    for source, target in (("OVMF_CODE_4M.fd", "code.fd"), ("OVMF_VARS_4M.fd", "vars.fd")):
        shutil.copyfile(args.ovmf_dir / source, work / target)
    disk = work / "native.raw"
    subprocess.run([sys.executable, "-B", args.installer, disk, "--kernel-iso", args.kernel_iso,
                    "--core-archive", args.archive, "--core-sha256", sha(args.archive),
                    "--console-hash", operator_hash, "--root-console-hash", admin_hash],
                   check=True, stdout=subprocess.DEVNULL, timeout=180)

    with boot(work, disk, disk_bus="nvme", pace_commands=True) as console:
        console.login("psios", operator)
        missing = console.run(f"printf '{{}}' | psiosctl submit {TOOL} --key no-module-grant 2>&1; test $? -ne 0")
        assert "PermissionDenied" in missing, missing
        node = call(console, "Node.Get", {})["reference"]["resource_id"]

        def grant(units):
            issued = call(console, "Grant.Issue", {"principal_id": "local-owner", "tool_targets": [node],
                          "units": units, "ttl_seconds": 600, "actions": [TOOL, "task.submit", "task.read"]})
            return issued["delegation_ref"]["resource_id"]

        expected = kernel_table(console)
        assert {"ext4", "nvme"} <= {row["name"] for row in expected}, expected
        before_boot = console.run("cat /proc/sys/kernel/random/boot_id")
        delegation = grant(40)
        reference, first = observe(console, "modules-first", delegation, {"limit": 1})
        assert first["boot_id"] == before_boot and first["kernel_release"] == console.run("uname -r"), first
        assert first["modules"] == expected[:1] and first["next_cursor"], first
        saved_cursor = first["next_cursor"]
        observe(console, "modules-other-grant", grant(2), {"cursor": saved_cursor}, error="ResyncRequired")
        modules, cursor = first["modules"].copy(), saved_cursor
        for page in range(32):
            _, entry = observe(console, f"modules-page-{page}", delegation, {"cursor": cursor, "limit": 16})
            assert entry["snapshot_digest"] == first["snapshot_digest"], entry
            modules.extend(entry["modules"])
            cursor = entry["next_cursor"]
            if cursor is None:
                break
        assert cursor is None and modules == expected, (modules, expected)
        check_mcp(console, node, expected)
        shutdown(console, admin)
    check_clean_shutdown(disk)

    with boot(work, disk, disk_bus="nvme", pace_commands=True) as console:
        console.login("psios", operator)
        assert console.run("cat /proc/sys/kernel/random/boot_id") != before_boot
        observe(console, "modules-old-boot", delegation, {"cursor": saved_cursor}, error="ResyncRequired")
        assert call(console, "Artifact.Read", {"reference": reference}) == first
        shutdown(console, admin)
    check_clean_shutdown(disk)
    print("PASS verified native NVMe module records, scoped pagination and durable artifacts across reboot")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--installer", type=Path, default=REPO / "images/native/create.py")
    parser.add_argument("--ovmf-dir", type=Path, default=Path("/usr/share/OVMF"))
    for flag in ("--kernel-iso", "--archive"):
        parser.add_argument(flag, type=Path, required=True)
    with tempfile.TemporaryDirectory(prefix="psios-native-modules-") as directory:
        exercise(parser.parse_args(), Path(directory).resolve())
