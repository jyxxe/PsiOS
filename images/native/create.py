#!/usr/bin/env python3
"""Build a new PsiOS UEFI disk or prepare an offline upgrade of a stopped node."""
import argparse
import base64
import binascii
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
import fcntl
from functools import partial
import gzip
import hashlib
import io
import ipaddress
import json
import os
from pathlib import Path
import re
import resource
import shutil
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import uuid

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "rescue"))
import boot_media

MIB = 1024 * 1024
SECTOR_BYTES = 512
MAX_RAW_BYTES = (1 << 32) * SECTOR_BYTES
GPT_HEADER = struct.Struct("<8sIIIIQQQQ16sQIII")
CMDLINE = "console=ttyS0,115200 quiet panic=1 rdinit=/psios-init"
ESP = (1, 64, "C12A7328-F81F-11D2-BA4B-00A0C93EC93B")
LINUX_PARTITION = "0FC63DAF-8483-4772-8E79-3D69D8477DE4"
MIN_STATE_MIB = 192
MIN_HOME_MIB = 64
MAX_IMAGE_MIB = 8192
EFI_PATH = "::/EFI/BOOT/BOOTX64.EFI"
STATIC_IPV4 = "virtio-static-ipv4"
STATIC_IPV6 = "virtio-static-ipv6"
STATIC_DUAL = "virtio-static-dual-stack"
VIRTIO_STATIC_MODES = {STATIC_IPV4: "static", STATIC_IPV6: "static6", STATIC_DUAL: "dual"}
E1000E_STATIC_MODES = {profile.replace("virtio-", "e1000e-", 1): mode for profile, mode in VIRTIO_STATIC_MODES.items()}
STATIC_MODES = VIRTIO_STATIC_MODES | E1000E_STATIC_MODES
LIMITED_SERVICE = "::respawn:/bin/sh /psios-core-cgroup serve"
TRIAL_BOOT_MODE = "IsolatedTrial"
TRIAL_RECEIPT_FORMAT = 7
E1000E_RECEIPT_FORMAT = 8
E1000E_MODULE = "psios-e1000e.ko"
EFIVARFS_MODULE = "psios-efivarfs.ko"
LOCAL_VT_MODULES = ("psios-drm-sysfb-helper.ko", "psios-simpledrm.ko")
LOCAL_VT_RECEIPT_FORMAT = 14
LOCAL_VT_SERVICE = "tty1::respawn:/sbin/getty 38400 tty1 linux"
DHCP_SERVICE = "::respawn:/bin/sh /psios-dhcp"
DHCP_SLAAC = "dhcp-slaac"
DHCP_SLAAC_SERVICE = DHCP_SERVICE + " " + DHCP_SLAAC
DHCP_SLAAC_RECEIPT_FORMAT = 13
STATIC_SERVICE = "::once:/bin/sh /psios-dhcp "
SLAAC_RECEIPT_FORMAT = 10
SLAAC = "slaac"
SLAAC_SERVICE = STATIC_SERVICE + SLAAC
RDNSS = "slaac-rdnss"
RDNSS_RECEIPT_FORMAT = 11
USB_RECEIPT_FORMAT = 12
USB_INVENTORY = "XhciInventory"
RDNSS_PROGRAM = "sbin/dhcpcd"
RDNSS_PACKAGES = {"dhcpcd-10.5.2-r1": (RDNSS_PROGRAM,)}
RDNSS_ACCOUNT = {
    "passwd": ("0644", b"dhcpcd:x:76:76:IPv6 router discovery:/var/lib/dhcpcd:/bin/false"),
    "group": ("0644", b"dhcpcd:x:76:"),
    "shadow": ("0600", b"dhcpcd:!:0:0:99999:7:::"),
}
RA_SERVICES = {SLAAC: SLAAC_SERVICE, RDNSS: "::respawn:/bin/sh /psios-dhcp " + RDNSS}
SSH_RECEIPT_FORMAT = 9
SSH_PROFILE = "Ed25519Operator"
SSH_SERVICE = "::respawn:/bin/sh /psios-ssh"
SSH_PACKAGES = {
    "openssh-server-10.2_p1-r1": ("usr/sbin/sshd", "usr/lib/ssh/sshd-auth", "usr/lib/ssh/sshd-session"),
    "openssh-keygen-10.2_p1-r1": ("usr/bin/ssh-keygen",),
}
SSH_PROGRAMS = tuple(file for files in SSH_PACKAGES.values() for file in files)
SEPARATE_CORE_IDENTITY = "SeparateOwnerV1"
SEPARATE_CORE_UID = 1001
SEPARATE_CORE_ACCOUNT = {
    "passwd": ("0644", f"psios-core:x:{SEPARATE_CORE_UID}:{SEPARATE_CORE_UID}:PsiOS Core:/:/bin/false"),
    "group": ("0644", f"psios-core:x:{SEPARATE_CORE_UID}:"),
    "shadow": ("0600", "psios-core:!:0:0:99999:7:::"),
}
SEPARATE_OWNER_CONFIG = {
    "owner_peer_uid": 1000,
    "owner_client": {"service_uid": SEPARATE_CORE_UID, "credential_file": "/run/psios-owner/token"},
}
SEPARATE_CORE_SERVICE = "::respawn:/bin/su -s /bin/sh psios-core -c 'exec /bin/psiosd serve'"
CA_PACKAGE = "ca-certificates-bundle-20261020-r0"
CA_PACKAGE_SHA256 = "a4c5de1bf37652cd98cbe71aec209512ae0508a964961957a6c9650f795e46c4"
CA_PEM_SHA256 = "5961c0a3c65459931c023e0075c09733f09aea4ca439cb85bc4a08bb4f3f568b"
CA_PEM = "psios-ca-certificates.crt"
CA_LICENSE = "psios-ca-certificates.LICENSE"
TZDATA = "tzdata-2026f-r0"
ZONEINFO = "usr/share/zoneinfo"
ZONE_ARCHIVE = "psios-zoneinfo.tar"
TIMEZONE_COMMAND = "usr/bin/psios-timezone"
HOSTNAME_COMMAND = "usr/bin/psios-hostname"
CONSOLE_PASSWORD_COMMAND = "usr/bin/psios-console-password"
OS_RELEASE = "usr/lib/os-release"


@dataclass(frozen=True)
class Layout:
    state_mib: int = MIN_STATE_MIB
    home_mib: int = MIN_HOME_MIB
    raw_disk_bytes: int | None = None

    def __post_init__(self):
        if (type(self.state_mib) is not int or type(self.home_mib) is not int
                or self.state_mib < MIN_STATE_MIB or self.home_mib < MIN_HOME_MIB
                or self.image_mib > MAX_IMAGE_MIB):
            raise ValueError(f"expected at least {MIN_STATE_MIB} MiB of state and {MIN_HOME_MIB} MiB of home "
                             f"within a {MAX_IMAGE_MIB} MiB raw image")
        size = self.raw_disk_bytes
        if size is not None and (type(size) is not int or not self.image_mib * MIB < size <= MAX_RAW_BYTES
                                 or size % SECTOR_BYTES):
            raise ValueError("larger raw capacity must use whole 512-byte sectors and be at most 2 TiB")

    @property
    def image_mib(self):
        return ESP[0] + ESP[1] + self.state_mib + self.home_mib + 2

    @property
    def disk_bytes(self):
        return self.raw_disk_bytes or self.image_mib * MIB

    def for_source(self, size):
        if size is None or size == self.disk_bytes:
            return self
        if self.raw_disk_bytes is not None:
            raise ValueError("source capacity does not match the previously recorded raw disk size")
        return replace(self, raw_disk_bytes=size)

    def with_expanded_home(self, home_mib):
        if home_mib <= self.home_mib:
            raise ValueError("expanded home capacity must exceed the previous home size")
        layout = Layout(self.state_mib, home_mib)
        return layout.for_source(max(layout.disk_bytes, self.disk_bytes))

    @property
    def partitions(self):
        state_start = ESP[0] + ESP[1]
        return (ESP, (state_start, self.state_mib, LINUX_PARTITION),
                (state_start + self.state_mib, self.home_mib, LINUX_PARTITION))

    def receipt(self):
        return {"state_mib": self.state_mib, "home_mib": self.home_mib, "image_mib": self.image_mib}

    @classmethod
    def from_receipt(cls, receipt):
        geometry = receipt.get("geometry_mib")
        if not isinstance(geometry, dict) or set(geometry) != {"state_mib", "home_mib", "image_mib"}:
            raise ValueError("invalid build receipt geometry")
        size = receipt.get("raw_disk_bytes")
        if "raw_disk_bytes" in receipt and type(size) is not int:
            raise ValueError("invalid build receipt raw capacity")
        layout = cls(geometry["state_mib"], geometry["home_mib"], size)
        if type(geometry["image_mib"]) is not int or geometry != layout.receipt():
            raise ValueError("invalid build receipt image size")
        return layout


@dataclass(frozen=True)
class CoreLimits:
    cpu_millicores: int
    memory_mib: int
    pids_max: int

    def __post_init__(self):
        # The 100 ms CFS period requires a quota of at least 1 ms.
        if type(self.cpu_millicores) is not int or not 10 <= self.cpu_millicores < (1 << 31):
            raise ValueError("Core CPU quota must be at least 10 millicores and fit in a signed 32-bit integer")
        if type(self.memory_mib) is not int or not 1 <= self.memory_mib < (1 << 31):
            raise ValueError("Core memory limit must be a positive signed 32-bit integer in MiB")
        if type(self.pids_max) is not int or not 1 <= self.pids_max < (1 << 31):
            raise ValueError("Core PID limit must be a positive signed 32-bit integer")

    @classmethod
    def from_receipt(cls, limits):
        if not isinstance(limits, dict) or set(limits) != {"cpu_millicores", "memory_mib", "pids_max"}:
            raise ValueError("previous build receipt must contain all Core resource limits")
        return cls(**limits)

    def kernel_values(self):
        return f"{self.cpu_millicores * 100} {self.memory_mib * MIB} {self.pids_max}\n"


@dataclass(frozen=True)
class TrialInput:
    disk_uuid: uuid.UUID
    configuration_sha256: str


@dataclass(frozen=True)
class PreparedUpdate:
    candidate_disk: Path
    trial_disk: Path
    candidate_receipt: dict
    trial_receipt: dict
    core: Path
    configuration: bytes
    normalized_source_sha256: str
    kernel_iso: Path
    max_copy_mib: int
    boot_tools: boot_media.BootTools


def sha256(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def install_core(work, archive, digest):
    package = work / "core.tar.gz"
    boot_media.pinned_copy(archive, package, digest, 64 * MIB)
    members = {"psiosd": "bin/psiosd", "psiosctl": "bin/psiosctl", "source-commit": "psios-source"}
    required = set(members)
    members["psios-mcp"] = "bin/psios-mcp"
    found = set()
    total = 0
    with tarfile.open(package, "r|gz") as bundle:
        for index, entry in enumerate(bundle):
            total += entry.size
            if index >= 128 or total > 128 * MIB or entry.name in found:
                raise ValueError("invalid Core archive layout")
            if entry.name not in members:
                continue
            if not entry.isfile() or not 0 < entry.size <= 64 * MIB:
                raise ValueError("invalid Core archive member")
            found.add(entry.name)
            path = work / members[entry.name]
            with path.open("xb") as dst:
                shutil.copyfileobj(bundle.extractfile(entry), dst)
            path.chmod(0o755 if entry.name != "source-commit" else 0o644)
    if not required.issubset(found) or not re.fullmatch(r"[0-9a-f]{40}\n", (work / "psios-source").read_text()):
        raise ValueError("incomplete Core archive")


def password_hash(path):
    with boot_media.regular_file(path) as f:
        if os.fstat(f.fileno()).st_mode & 0o077:
            raise ValueError("console hash file must be private")
        password = f.read(257)
    if not re.fullmatch(rb"\$6\$[./A-Za-z0-9]{1,16}\$[./A-Za-z0-9]{86}\n?", password):
        raise ValueError("expected one SHA-512 crypt password hash")
    return password.strip()


def ssh_public_key(raw):
    line = raw.removesuffix(b"\n")
    words = line.split(None, 2)
    if (len(raw) > 512 or any(byte != 9 and not 32 <= byte <= 126 for byte in line)
            or len(words) < 2 or words[0] != b"ssh-ed25519"):
        raise ValueError("expected one OpenSSH Ed25519 public key")
    try:
        value = base64.b64decode(words[1], validate=True)
    except binascii.Error as error:
        raise ValueError("invalid OpenSSH Ed25519 public key encoding") from error
    header = struct.pack(">I", len(words[0])) + words[0] + struct.pack(">I", 32)
    if len(value) != len(header) + 32 or not value.startswith(header) or base64.b64encode(value) != words[1]:
        raise ValueError("invalid OpenSSH Ed25519 public key data")
    return b"ssh-ed25519 " + words[1] + b"\n"


def unicast_mac(value):
    value = value.lower()
    if not re.fullmatch(r"[0-9a-f][02468ace](?::[0-9a-f]{2}){5}", value) or value == "00:00:00:00:00:00":
        raise argparse.ArgumentTypeError("expected a nonzero unicast MAC address")
    return value


def static_profile(mac, address, gateway, dns):
    subnet = address.network

    def host(ip):
        return (not (ip.is_multicast or ip.is_unspecified or ip.is_loopback or int(ip) == 0xffffffff)
                and (subnet.prefixlen >= 31 or ip not in (subnet.network_address, subnet.broadcast_address)))

    if not host(address.ip):
        raise ValueError("static address must identify an IPv4 host on the selected subnet")
    if gateway is not None and (gateway not in subnet or gateway == address.ip or not host(gateway)):
        raise ValueError("static gateway must be a different host on the selected subnet")
    if len(dns) > 3 or any(ip.is_multicast or ip.is_unspecified or int(ip) == 0xffffffff for ip in dns):
        raise ValueError("static DNS accepts at most three unicast IPv4 addresses")
    return "\n".join([mac, str(address), str(gateway) if gateway else "-", *map(str, dns)]) + "\n"


def ipv6_unicast(ip):
    return ip.scope_id is None and ip.ipv4_mapped is None and not (ip.is_unspecified or ip.is_multicast)


def ipv6_nameservers(dns):
    return len(dns) <= 3 and all(ipv6_unicast(ip) and not ip.is_link_local for ip in dns)


def static_ipv6_profile(mac, address, gateway, dns):
    subnet = address.network

    def on_link_host(ip):
        return (ip in subnet and not (ip.is_loopback or ip.is_link_local)
                and (subnet.prefixlen >= 127 or ip != subnet.network_address))

    if not (address.scope_id is None and subnet.prefixlen > 0 and ipv6_unicast(address.ip) and on_link_host(address.ip)):
        raise ValueError("static IPv6 address must be an unscoped host address with a nonzero prefix")
    if gateway is not None and (not ipv6_unicast(gateway) or gateway == address.ip
                                or not (gateway.is_link_local or on_link_host(gateway))):
        raise ValueError("static IPv6 gateway must be a different on-link or link-local address")
    if not ipv6_nameservers(dns):
        raise ValueError("static DNS accepts at most three unicast IPv6 addresses without a zone")
    host = f"{address.ip.exploded}/{subnet.prefixlen}"
    return "\n".join([mac, host, gateway.exploded if gateway else "-", *(ip.exploded for ip in dns)]) + "\n"


def slaac_profile(mac, dns):
    if not ipv6_nameservers(dns):
        raise ValueError("SLAAC DNS accepts at most three unicast IPv6 addresses without a zone")
    return "\n".join([mac, *(ip.exploded for ip in dns)]) + "\n"


def static_config(args, parser):
    options4 = args.static_address is not None or args.static_gateway is not None or args.static_dns
    options6 = args.static_ipv6_address is not None or args.static_ipv6_gateway is not None or args.static_ipv6_dns
    if args.static_mac is None:
        if options4 or options6:
            parser.error("static network options require --static-mac")
        return None, None
    if not (options4 or options6):
        parser.error("--static-mac requires a static address")
    if options4 and args.static_address is None:
        parser.error("IPv4 gateway or DNS requires --static-address")
    if options6 and args.static_ipv6_address is None:
        parser.error("IPv6 gateway or DNS requires --static-ipv6-address")
    if len(args.static_dns) + len(args.static_ipv6_dns) > 3:
        parser.error("static networking accepts at most three DNS servers in total")
    try:
        v4 = (static_profile(args.static_mac, args.static_address, args.static_gateway, args.static_dns)
              if options4 else None)
        v6 = (static_ipv6_profile(args.static_mac, args.static_ipv6_address, args.static_ipv6_gateway, args.static_ipv6_dns)
              if options6 else None)
        return v4, v6
    except ValueError as e:
        parser.error(str(e))


def validate_persisted_static(work, state, version):
    path = f"/etc/psios/static-ipv{version}"
    try:
        previous = read_root_file(work, state, path, 128 if version == 4 else 256, "0600").decode("ascii")
        mac, address, gateway, *dns = previous.splitlines()
        interface, ip, profile = ((ipaddress.IPv4Interface, ipaddress.IPv4Address, static_profile) if version == 4 else
                                  (ipaddress.IPv6Interface, ipaddress.IPv6Address, static_ipv6_profile))
        normalized = profile(unicast_mac(mac), interface(address), None if gateway == "-" else ip(gateway), list(map(ip, dns)))
        if previous != normalized:
            raise ValueError("expected canonical saved network settings")
        return mac, len(dns)
    except (OSError, ValueError, argparse.ArgumentTypeError, subprocess.SubprocessError) as e:
        raise ValueError(f"invalid persisted static IPv{version} profile") from e


def validate_persisted_dhcp(work, state, launcher):
    raw = read_root_file(work, state, "/etc/psios/dhcp-mac", 18, "0600")
    try:
        mac = unicast_mac(raw.decode("ascii").removesuffix("\n"))
    except (UnicodeError, argparse.ArgumentTypeError) as error:
        raise ValueError("invalid persisted DHCP MAC") from error
    inittab = read_root_file(work, state, "/etc/inittab", 16 * 1024, "0(?:600|644)")
    if raw != (mac + "\n").encode("ascii") or inittab.splitlines().count(launcher.encode()) != 1:
        raise ValueError("invalid persisted DHCP configuration or launcher")


def validate_persisted_slaac(work, state, mode):
    try:
        profile = read_root_file(work, state, "/etc/psios/slaac", 160, "0600").decode("ascii")
        mac, *dns = profile.splitlines()
        if ((mode == RDNSS and dns)
                or profile != slaac_profile(unicast_mac(mac), [ipaddress.IPv6Address(ip) for ip in dns])):
            raise ValueError("expected canonical saved IPv6 discovery settings")
    except (OSError, ValueError, argparse.ArgumentTypeError, subprocess.SubprocessError) as error:
        raise ValueError("invalid persisted SLAAC profile") from error
    inittab = read_root_file(work, state, "/etc/inittab", 16 * 1024, "0(?:600|644)")
    if inittab.splitlines().count(RA_SERVICES[mode].encode()) != 1:
        raise ValueError("invalid persisted SLAAC service launcher")
    if mode == RDNSS:
        for name, (permissions, expected) in RDNSS_ACCOUNT.items():
            accounts = read_root_file(work, state, "/etc/" + name, 64 * 1024, permissions)
            if [line for line in accounts.splitlines() if line.startswith(b"dhcpcd:")] != [expected]:
                raise ValueError("invalid persisted router discovery service account")


def validate_persisted_network(work, state, receipt):
    profile = receipt.get("network_profile")
    if profile == DHCP_SLAAC:
        validate_persisted_dhcp(work, state, DHCP_SLAAC_SERVICE)
        return
    if profile in RA_SERVICES:
        validate_persisted_slaac(work, state, profile)
        return
    mode = STATIC_MODES.get(profile)
    if mode in ("static", "dual"):
        mac4, dns4 = validate_persisted_static(work, state, 4)
    if mode in ("static6", "dual"):
        mac6, dns6 = validate_persisted_static(work, state, 6)
    if mode == "dual" and (mac4 != mac6 or dns4 + dns6 > 3):
        raise ValueError("inconsistent persisted dual-stack profile")
    if "wired_driver" not in receipt:
        return
    if mode is None:
        validate_persisted_dhcp(work, state, DHCP_SERVICE)
        return
    inittab = read_root_file(work, state, "/etc/inittab", 16 * 1024, "0(?:600|644)")
    if inittab.splitlines().count((STATIC_SERVICE + mode).encode()) != 1:
        raise ValueError("invalid persisted e1000e static launcher")


def validate_persisted_vt(work, state):
    inittab = read_root_file(work, state, "/etc/inittab", 16 * 1024, "0(?:600|644)")
    secure_ttys = read_root_file(work, state, "/etc/securetty", 1024, "0(?:600|644)")
    local_entries = [line for line in inittab.splitlines()
                     if line.lstrip().split(b":", 1)[0] in (b"tty1", b"/dev/tty1")]
    root_terminals = [line.split(b"#", 1)[0].strip() for line in secure_ttys.splitlines()]
    if local_entries != [LOCAL_VT_SERVICE.encode()] or {b"tty1", b"/dev/tty1"}.intersection(root_terminals):
        raise ValueError("invalid persisted local console configuration")


def validate_persisted_ssh(work, state):
    key = read_root_file(work, state, "/etc/psios/ssh-authorized-key", 512, "0644")
    inittab = read_root_file(work, state, "/etc/inittab", 16 * 1024, "0(?:600|644)")
    if ssh_public_key(key) != key or inittab.splitlines().count(SSH_SERVICE.encode()) != 1:
        raise ValueError("invalid persisted SSH console key or launcher")


def host_config(seed, args):
    (seed / "etc/psios").mkdir(parents=True)
    operator = password_hash(args.console_hash)
    root = password_hash(args.root_console_hash) if args.root_console_hash else b"!"
    (seed / "etc/passwd").write_text("root:x:0:0:root:/root:/bin/sh\npsios:x:1000:1000:PsiOS operator:/home/psios:/bin/sh\n")
    (seed / "etc/group").write_text("root:x:0:\npsios:x:1000:\n")
    (seed / "etc/shadow").write_bytes(b"root:" + root + b":0:0:99999:7:::\npsios:" + operator + b":0:0:99999:7:::\n")
    (seed / "etc/shadow").chmod(0o600)
    (seed / "etc/os-release").symlink_to("../" + OS_RELEASE)
    if args.hostname:
        (seed / "etc/hostname").write_text(args.hostname + "\n")
    if args.timezone:
        (seed / "etc/localtime").symlink_to("../" + ZONEINFO + "/" + args.timezone)
    (seed / "etc/securetty").write_text("ttyS0\n")
    (seed / "etc/issue").write_text("PsiOS amd64 development console\n")
    if args.maintenance_console:
        (seed / "etc/psios/maintenance-console").write_text("enabled\n")
    config = {"state_dir": "/var/lib/psios", "witness_dir": "/var/lib/psios.witness", "socket": "/run/psios/api.sock"}
    daemon = "::respawn:/bin/su -s /bin/sh psios -c 'exec /bin/psiosd serve'"
    if getattr(args, "separate_core_owner", False):
        config.update(SEPARATE_OWNER_CONFIG)
        daemon = SEPARATE_CORE_SERVICE
        for name, (_, entry) in SEPARATE_CORE_ACCOUNT.items():
            with (seed / "etc" / name).open("a") as accounts:
                accounts.write(entry + "\n")
    (seed / "etc/psios/core.json").write_text(json.dumps(config))
    if args.core_limits:
        daemon = LIMITED_SERVICE
    inittab = (f"{daemon}\nttyS0::respawn:/sbin/getty -L 115200 ttyS0 vt100\n"
               "::shutdown:/bin/sh /psios-shutdown\n")
    if args.dhcp_mac:
        (seed / "etc/psios/dhcp-mac").write_text(args.dhcp_mac + "\n")
        inittab += (DHCP_SLAAC_SERVICE if args.network_profile == DHCP_SLAAC else DHCP_SERVICE) + "\n"
    elif args.network_profile in RA_SERVICES:
        (seed / "etc/psios/slaac").write_text(args.slaac_network)
        inittab += RA_SERVICES[args.network_profile] + "\n"
    elif args.network_profile:
        for name, config in (("static-ipv4", args.static_network), ("static-ipv6", args.static_ipv6_network)):
            if config:
                (seed / "etc/psios" / name).write_text(config)
        inittab += STATIC_SERVICE + STATIC_MODES[args.network_profile] + "\n"
    if args.dhcp_mac or args.network_profile:
        (seed / "etc/resolv.conf").symlink_to("/run/psios-network/resolv.conf")
    if args.ssh_authorized_key:
        with (seed / "etc/passwd").open("a") as accounts:
            accounts.write("sshd:x:74:74:OpenSSH privilege separation:/var/empty:/bin/false\n")
        with (seed / "etc/group").open("a") as groups:
            groups.write("sshd:x:74:\n")
        with (seed / "etc/shadow").open("ab") as shadows:
            shadows.write(b"sshd:!:0:0:99999:7:::\n")
        (seed / "etc/psios/ssh-authorized-key").write_bytes(args.ssh_authorized_key)
        inittab += SSH_SERVICE + "\n"
    if args.network_profile == RDNSS:
        for name, (_, account) in RDNSS_ACCOUNT.items():
            with (seed / "etc" / name).open("ab") as accounts:
                accounts.write(account + b"\n")
    if args.local_vt:
        inittab += LOCAL_VT_SERVICE + "\n"
    (seed / "etc/inittab").write_text(inittab)
    # Target permissions are independent of the builder's umask.
    for path in (seed / "etc").rglob("*"):
        if not path.is_symlink():
            path.chmod(0o755 if path.is_dir() else (0o600 if path.name in
                       ("shadow", "dhcp-mac", "static-ipv4", "static-ipv6", "slaac") else 0o644))
    (seed / "etc").chmod(0o755)
    if args.maintenance_console:
        (seed / "etc/psios/maintenance-console").chmod(0o444)


def core_programs(work):
    programs = ["bin/psiosd", "bin/psiosctl"]
    if (work / "bin/psios-mcp").is_file():
        programs.append("bin/psios-mcp")
    return programs


def extract_pinned_apk(work, package, pins, limit, *, tools=None):
    archive = work / (package + ".apk")
    with archive.open("xb") as output:
        command = boot_media.tool_command(
            ["isoinfo", "-R", "-i", work / "base.iso", "-x", f"/apks/x86_64/{archive.name}"], tools)
        subprocess.run(command, stdout=output, check=True, timeout=30, preexec_fn=file_limit(limit))
    if sha256(archive) != pins[package]["sha256"]:
        raise ValueError(f"{package} package does not match the pinned Linux media")
    return archive


def prepare_programs(work, packages, pins, *, tools=None):
    for package, files in packages.items():
        archive = extract_pinned_apk(work, package, pins, 4 * MIB, tools=tools)
        remaining = set(files)
        with tarfile.open(archive, "r:gz", ignore_zeros=True) as bundle:
            for index, entry in enumerate(bundle):
                if index >= 128 or entry.size > 4 * MIB:
                    raise ValueError(f"{package} package member limit exceeded")
                if entry.name not in files:
                    continue
                if entry.name not in remaining or not entry.isfile() or not 0 < entry.size <= 2 * MIB:
                    raise ValueError(f"invalid native program member in {package}")
                path = work / entry.name
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("xb") as destination:
                    shutil.copyfileobj(bundle.extractfile(entry), destination)
                remaining.remove(entry.name)
        if remaining:
            raise ValueError(f"{package} package is missing required programs")
        archive.unlink()


def timezone_name(value):
    return len(value) <= 96 and re.fullmatch(r"[A-Za-z0-9_+-]+(?:/[A-Za-z0-9_+-]+)*", value)


def prepare_timezones(work, pins, *, tools=None):
    package = extract_pinned_apk(work, TZDATA, pins, MIB, tools=tools)
    prefix = ZONEINFO + "/"
    zones = set()
    with tarfile.open(package, "r:gz", ignore_zeros=True) as source, \
            tarfile.open(work / ZONE_ARCHIVE, "x", format=tarfile.USTAR_FORMAT) as archive:
        for member in sorted(source.getmembers(), key=lambda entry: entry.name):
            if member.isdir() or not member.name.startswith(prefix):
                continue
            if member.islnk() and not member.linkname.startswith(prefix):
                raise ValueError("invalid timezone package member link")
            if not (member.isfile() or member.islnk()):
                raise ValueError("unsupported timezone package member type")
            with source.extractfile(member) as zone:
                data = zone.read(16 * 1024 + 1)
            if not data.startswith(b"TZif"):
                continue  # Skip zone tables and other non-binary metadata.
            name = member.name.removeprefix(prefix)
            if not timezone_name(name) or name in zones or len(data) > 16 * 1024:
                raise ValueError("invalid timezone package member")
            info = tarfile.TarInfo(name)
            info.mode = 0o444
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
            zones.add(name)
    package.unlink()
    if "UTC" not in zones:
        raise ValueError("timezone package is missing UTC data")
    command = work / TIMEZONE_COMMAND
    command.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(HERE / "timezone", command)
    return zones


def prepare_kernel_modules(work, base, modules, *, tools):
    if not modules:
        return
    if shutil.which("unsquashfs") is None:
        names = ", ".join(modules)
        raise ValueError(f"building with {names} requires unsquashfs")
    modloop = work / "modloop"
    with modloop.open("xb") as out:
        command = boot_media.tool_command(["isoinfo", "-R", "-i", work / "base.iso", "-x", "/boot/modloop-virt"], tools)
        subprocess.run(command,
                       stdout=out, check=True, timeout=30, preexec_fn=file_limit(base["size_bytes"]))
    for filename, expected in modules.items():
        module = work / filename
        with module.open("xb") as out:
            command = boot_media.tool_command(["unsquashfs", "-cat", modloop, expected["member"]], tools)
            subprocess.run(command, stdout=out,
                           check=True, timeout=30, preexec_fn=file_limit(MIB))
        if sha256(module) != expected["sha256"]:
            raise ValueError(f"{filename} module does not match the pinned Linux media")
    modloop.unlink()


def prepare_boot_inputs(work, args, *, wired_driver=None, ssh_enabled=False, network_profile=None,
                        uefi_boot_entries=False, local_vt=False, tools=None):
    base = boot_media.prepare_kernel(work, args.kernel_iso, tools=tools)
    modules = {}
    if wired_driver == "e1000e":
        modules[E1000E_MODULE] = base["e1000e_module"]
    if uefi_boot_entries:
        modules[EFIVARFS_MODULE] = base["efivarfs_module"]
    if local_vt:
        modules.update((name, base["local_vt_modules"][name]) for name in LOCAL_VT_MODULES)
    prepare_kernel_modules(work, base, modules, tools=tools)
    (work / "bin").mkdir()
    install_core(work, args.core_archive, args.core_sha256)
    pins = base["embedded_apks"]
    bundle = "etc/ssl/certs/ca-certificates.crt"
    prepare_programs(work, {CA_PACKAGE: (bundle,)}, {CA_PACKAGE: {"sha256": CA_PACKAGE_SHA256}}, tools=tools)
    if sha256(work / bundle) != CA_PEM_SHA256:
        raise ValueError("certificate trust bundle differs from the pinned PEM input")
    (work / bundle).rename(work / CA_PEM)
    shutil.copyfile(HERE / "ca-certificates.LICENSE", work / CA_LICENSE)
    zones = prepare_timezones(work, pins, tools=tools)
    shutil.copyfile(HERE / "hostname", work / HOSTNAME_COMMAND)
    shutil.copyfile(HERE / "console-password", work / CONSOLE_PASSWORD_COMMAND)
    if getattr(args, "timezone", None) and args.timezone not in zones:
        raise ValueError("unknown time zone in the pinned IANA data")
    if ssh_enabled:
        prepare_programs(work, SSH_PACKAGES, pins, tools=tools)
    if network_profile == RDNSS:
        prepare_programs(work, RDNSS_PACKAGES, pins, tools=tools)
    return base


def deployment_identity(inputs):
    build_id = hashlib.sha256(json.dumps(inputs, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    release = ('NAME=PsiOS\nID=psios\nPRETTY_NAME="PsiOS amd64 development image"\n'
               f'IMAGE_ID=psios-native\nBUILD_ID={build_id}\n').encode("ascii")
    return build_id, release


def verified_deployment_inputs(work):
    inputs = json.loads((work / "psios-deployment.json").read_bytes())
    expected_build_id = inputs.pop("build_id", None)
    expected_release_digest = inputs["payload_sha256"].pop("/" + OS_RELEASE, None)
    build_id, release = deployment_identity(inputs)
    if (build_id != expected_build_id or hashlib.sha256(release).hexdigest() != expected_release_digest
            or (work / OS_RELEASE).read_bytes() != release):
        raise ValueError("assembled deployment identity does not match its boot inputs")
    return inputs


def assemble_ramfs(work, args, base, instance, home_id, layout, signing, network_profile, *, core_limits, trial,
                   wired_driver=None, ssh_enabled=False, separate_core_owner=False, uefi_boot_entries=False, usb_profile=None, local_vt=False,
                   tools=None, boot_gpt=None):
    (work / "psios-disk-uuid").write_text(str(instance) + "\n")
    (work / "psios-home-uuid").write_text(str(home_id) + "\n")
    sectors = [str(mib * 2048) for start, size, _ in layout.partitions[1:] for mib in (start, size)]
    (work / "psios-storage-layout").write_text(" ".join(sectors) + "\n")
    boot_scripts = ["init", "shutdown", "dhcp", "dhcp-event", "ipv4", "ipv6", "static", "storage", "enroll",
                    "maintenance"]
    files = [*core_programs(work), "psios-source", "psios-disk-uuid", "psios-home-uuid", "psios-storage-layout",
             CA_PEM, CA_LICENSE, ZONE_ARCHIVE, TIMEZONE_COMMAND, HOSTNAME_COMMAND, CONSOLE_PASSWORD_COMMAND]
    if boot_gpt is not None:
        disk_id = uuid.UUID(boot_gpt["disk_uuid"]).bytes_le.hex()
        (work / "psios-boot-gpt").write_text(f'{disk_id} {boot_gpt["partition_table_sha256"]}\n')
        files.append("psios-boot-gpt")
    if network_profile == RDNSS:
        boot_scripts.extend(("rdnss-hook", "rdnss.conf", "dhcpcd.LICENSE"))
        files.append(RDNSS_PROGRAM)
    if wired_driver:
        files.append(E1000E_MODULE)
    if uefi_boot_entries:
        files.append(EFIVARFS_MODULE)
    if usb_profile:
        (work / "psios-usb-profile").write_text(usb_profile + "\n")
        files.append("psios-usb-profile")
    if local_vt:
        files.extend(LOCAL_VT_MODULES)
    if ssh_enabled:
        boot_scripts.append("ssh")
        files.extend(SSH_PROGRAMS)
    if core_limits:
        boot_scripts.append("core-cgroup")
        (work / "psios-core-limits").write_text(core_limits.kernel_values())
        files.append("psios-core-limits")
    if separate_core_owner:
        (work / "psios-core-service-identity").write_text(SEPARATE_CORE_IDENTITY + "\n")
        files.append("psios-core-service-identity")
    if trial:
        (work / "psios-trial-config.sha256").write_text(f"{trial.configuration_sha256}  /psios-trial-core.json\n")
        (work / "psios-trial-disk-id").write_text(trial.disk_uuid.bytes_le.hex() + "\n")
        files.extend(["psios-trial-config.sha256", "psios-trial-disk-id"])
    if signing:
        marker = "psios-trial-secure-boot-required" if trial else "psios-secure-boot-required"
        (work / marker).write_text("required\n")
        files.append(marker)
    for script in boot_scripts:
        shutil.copyfile(HERE / script, work / f"psios-{script}")
    files.extend(f"psios-{script}" for script in boot_scripts)
    payload = {"/" + name: sha256(work / name) for name in files}
    pins = base["embedded_apks"]
    packages = [TZDATA]
    if ssh_enabled:
        packages.extend(SSH_PACKAGES)
    if network_profile == RDNSS:
        packages.extend(RDNSS_PACKAGES)
    inputs = {
        "format": 1, "architecture": "x86_64", "firmware": "UEFI",
        "core_source_commit": (work / "psios-source").read_text().strip(), "core_archive_sha256": args.core_sha256,
        "kernel_input": {name: base[name] for name in ("release", "sha256", "kernel_sha256", "initramfs_sha256")},
        "geometry_mib": layout.receipt(),
        "required_filesystems": {"state": str(instance), "home": str(home_id)},
        "payload_sha256": payload,
        "tls_trust_bundle": {"package": CA_PACKAGE, "package_sha256": CA_PACKAGE_SHA256,
                             "pem_sha256": CA_PEM_SHA256},
        "timezone_data": {"package": TZDATA, "package_sha256": pins[TZDATA]["sha256"]},
        "embedded_apks": {package: pins[package] for package in packages},
    }
    if layout.raw_disk_bytes is not None:
        inputs["raw_disk_bytes"] = layout.raw_disk_bytes
    if boot_gpt is not None:
        inputs["boot_gpt"] = boot_gpt
    if signing:
        inputs["secure_boot"] = signing.receipt()
        inputs["secure_boot_enforcement_required"] = True
    if network_profile:
        inputs["network_profile"] = network_profile
    if wired_driver:
        inputs["wired_driver"] = wired_driver
    if uefi_boot_entries:
        inputs["uefi_boot_entries"] = True
    if usb_profile:
        inputs["usb_profile"] = usb_profile
    if ssh_enabled:
        inputs["ssh_console"] = SSH_PROFILE
    if local_vt:
        inputs["local_vt"] = True
    if core_limits:
        inputs["core_limits"] = asdict(core_limits)
    if separate_core_owner:
        inputs["core_service_identity"] = SEPARATE_CORE_IDENTITY
    if trial:
        inputs.update(boot_mode=TRIAL_BOOT_MODE, trial_disk_uuid=str(trial.disk_uuid))
    # The identity describes the assembled deployment including its boot profile
    # and inputs. Hash the manifest before adding the identity's own file hash.
    build_id, release_contents = deployment_identity(inputs)
    release = work / OS_RELEASE
    release.parent.mkdir(parents=True, exist_ok=True)
    release.parent.chmod(0o755)
    release.write_bytes(release_contents)
    inputs["build_id"] = build_id
    payload["/" + OS_RELEASE] = sha256(release)
    files.append(OS_RELEASE)
    manifest = work / "psios-deployment.json"
    manifest.write_text(json.dumps(inputs, sort_keys=True, separators=(",", ":")) + "\n")
    # BusyBox can verify the exact extracted bytes without a JSON interpreter.
    checks = {**payload, "/psios-deployment.json": sha256(manifest)}
    (work / "psios-payload.sha256").write_text("".join(f"{digest}  {name}\n" for name, digest in checks.items()))
    files.extend(["psios-deployment.json", "psios-payload.sha256"])
    for name in files:
        executable = name.startswith("bin/") or name in (
            "psios-init", "psios-dhcp-event", "psios-rdnss-hook", RDNSS_PROGRAM, TIMEZONE_COMMAND,
            HOSTNAME_COMMAND, CONSOLE_PASSWORD_COMMAND, *SSH_PROGRAMS)
        (work / name).chmod(0o755 if executable else 0o644)
    if ssh_enabled:
        ssh_directory = "usr/lib/ssh"
        (work / ssh_directory).chmod(0o755)
        files.insert(0, ssh_directory)
    files.insert(0, "usr/lib")
    # GNU cpio's reproducible mode still includes each member's modification time.
    for name in files:
        os.utime(work / name, (boot_media.EPOCH, boot_media.EPOCH))
    append_deployment_payload(work, files, tools=tools)


def append_deployment_payload(work, files, *, tools=None):
    command = boot_media.tool_command(["cpio", "--quiet", "-o", "-H", "newc", "--reproducible", "--owner=0:0"],
                                      tools, work)
    # Supply the small name list separately so cpio's potentially large output is streamed.
    with tempfile.TemporaryFile(dir=work) as names, (work / "initrd").open("ab") as out:
        names.write(("\n".join(files) + "\n").encode())
        names.seek(0)
        out.write(b"\0" * (-out.tell() % 4))
        with subprocess.Popen(command, cwd=work, stdin=names, stdout=subprocess.PIPE) as archive:
            with gzip.GzipFile(filename="", mode="wb", fileobj=out, mtime=0, compresslevel=6) as member:
                shutil.copyfileobj(archive.stdout, member, length=MIB)
            if status := archive.wait():
                raise subprocess.CalledProcessError(status, command)


def ramfs(work, args, instance, home_id, layout=Layout(), signing=None, network_profile=None, *, core_limits=None,
          trial=None, wired_driver=None, ssh_enabled=False, separate_core_owner=False, uefi_boot_entries=False, usb_profile=None, local_vt=False, tools=None):
    base = prepare_boot_inputs(work, args, wired_driver=wired_driver, ssh_enabled=ssh_enabled,
                               network_profile=network_profile, uefi_boot_entries=uefi_boot_entries, local_vt=local_vt, tools=tools)
    assemble_ramfs(work, args, base, instance, home_id, layout, signing, network_profile,
                   core_limits=core_limits, trial=trial, wired_driver=wired_driver, ssh_enabled=ssh_enabled,
                   separate_core_owner=separate_core_owner, uefi_boot_entries=uefi_boot_entries, usb_profile=usb_profile, local_vt=local_vt, tools=tools)


def seeded_ext4(work, name, label, identity, size_mib, seed, owners):
    image = work / name
    with image.open("xb") as f:
        f.truncate(size_mib * MIB)
    boot_media.run(work, ["mkfs.ext4", "-q", "-F", "-U", str(identity), "-L", label,
                         "-E", "root_owner=0:0", "-d", seed, image])
    # mke2fs -d preserves builder credentials. Set target UID/GID explicitly.
    fields = []
    for path in sorted(seed.rglob("*")):
        relative = path.relative_to(seed).as_posix()
        uid = owners.get(relative, 0)
        fields.extend(f"set_inode_field /{relative} {field} {uid}\n" for field in ("uid", "gid"))
    subprocess.run(["debugfs", "-w", "-f", "-", image], input="".join(fields), text=True,
                   stdout=subprocess.DEVNULL, check=True, timeout=20)
    boot_media.run(work, ["e2fsck", "-f", "-n", image])
    return image


def new_disk(work, disk, args, instance, home_id, layout):
    seed = work / "seed"
    seed.mkdir()
    seed.chmod(0o755)
    (seed / "initialize-once").touch()
    (seed / "deployment-uuid").write_text(str(instance) + "\n")
    for name in ("initialize-once", "deployment-uuid"):
        (seed / name).chmod(0o444)
    host_config(seed, args)
    state = seeded_ext4(work, "state.ext4", "PSIOSSTATE", instance, layout.state_mib, seed, {})
    homes = work / "home-seed"
    homes.mkdir()
    homes.chmod(0o755)
    for name in ("root", "psios"):
        (homes / name).mkdir()
        (homes / name).chmod(0o700)
    home = seeded_ext4(work, "home.ext4", "PSIOSHOME", home_id, layout.home_mib, homes, {"psios": 1000})
    with disk.open("xb") as f:
        f.truncate(layout.disk_bytes)
    gpt = "label: gpt\nunit: sectors\n" + "".join(
        f"start={start * 2048},size={size * 2048},type={kind}\n" for start, size, kind in layout.partitions)
    subprocess.run(["sfdisk", "--quiet", disk], input=gpt, text=True, check=True, timeout=30)
    table = validate_layout(work, disk, layout)
    for index, partition in ((1, state), (2, home)):
        write_partition(disk, layout.partitions[index], partition, replace=False)
    return boot_gpt_evidence(disk, layout, table)


def copy_mib(src, dst, count, *, replace):
    copy_sparse(src, dst, count * MIB, replace=replace)


def copy_sparse(src, dst, size, *, replace):
    # New regions are already zero. During journal replay and EFI replacement,
    # omit a zero block only if the destination still contains those same bytes.
    zero = bytes(MIB)
    for offset in range(0, size, MIB):
        length = min(MIB, size - offset)
        chunk = src.read(length)
        if len(chunk) != length:
            raise ValueError("incomplete partition data")
        if chunk == zero[:length]:
            if not replace:
                dst.seek(length, os.SEEK_CUR)
                continue
            previous = dst.read(length)
            if len(previous) != length:
                raise ValueError("incomplete destination partition data")
            if previous == chunk:
                continue
            dst.seek(-length, os.SEEK_CUR)
        dst.write(chunk)


def write_partition(disk, partition, source, *, replace):
    start, size, _ = partition
    if source.stat().st_size != size * MIB:
        raise ValueError("partition image has unexpected size")
    with disk.open("r+b") as dst, source.open("rb") as src:
        dst.seek(start * MIB)
        copy_mib(src, dst, size, replace=replace)


def read_receipt(path):
    with boot_media.regular_file(path) as receipt:
        raw = receipt.read(16 * 1024 + 1)
    return parse_receipt(raw)


def parse_receipt(raw):
    if len(raw) > 16 * 1024:
        raise ValueError("previous build receipt exceeds size limit")
    prior = json.loads(raw)
    router_formats = (SLAAC_RECEIPT_FORMAT, RDNSS_RECEIPT_FORMAT, DHCP_SLAAC_RECEIPT_FORMAT)
    extended_formats = (E1000E_RECEIPT_FORMAT, SSH_RECEIPT_FORMAT, *router_formats)
    if isinstance(prior, dict) and (prior.get("format") == TRIAL_RECEIPT_FORMAT or "boot_mode" in prior):
        raise ValueError("isolated trial disks cannot be upgrade sources; use the original stopped deployment")
    if (not isinstance(prior, dict) or type(prior.get("format")) is not int
            or prior["format"] not in (*range(1, 7), *extended_formats, USB_RECEIPT_FORMAT, LOCAL_VT_RECEIPT_FORMAT)):
        raise ValueError("unsupported previous build receipt format")
    receipt_version = prior["format"]
    if receipt_version == LOCAL_VT_RECEIPT_FORMAT:
        if prior.get("local_vt") is not True:
            raise ValueError("invalid local console in previous build receipt")
    elif "local_vt" in prior:
        raise ValueError("local console evidence requires build receipt format 14")
    if receipt_version == USB_RECEIPT_FORMAT:
        if prior.get("usb_profile") != USB_INVENTORY or prior.get("network_profile") == DHCP_SLAAC:
            raise ValueError("invalid USB profile in previous build receipt")
    elif "usb_profile" in prior:
        if receipt_version not in (DHCP_SLAAC_RECEIPT_FORMAT, LOCAL_VT_RECEIPT_FORMAT):
            raise ValueError("USB profile requires build receipt format 12, 13 or 14")
        if prior["usb_profile"] != USB_INVENTORY:
            raise ValueError("invalid USB profile in previous build receipt")
    previous_format = (base_receipt_format(prior) if receipt_version in (USB_RECEIPT_FORMAT, LOCAL_VT_RECEIPT_FORMAT)
                       else receipt_version)
    for name, pattern in (("source_commit", r"[0-9a-f]{40}"), ("efi_application_sha256", r"[0-9a-f]{64}")):
        if not isinstance(prior.get(name), str) or not re.fullmatch(pattern, prior[name]):
            raise ValueError(f"invalid previous build receipt field {name}")
    for name in ("state_uuid", "home_uuid"):
        value = prior.get(name)
        if not isinstance(value, str) or str(uuid.UUID(value)) != value:
            raise ValueError(f"invalid previous build receipt field {name}")
    if prior["state_uuid"] == prior["home_uuid"]:
        raise ValueError("previous deployment filesystems have identical UUIDs")
    if "core_service_identity" in prior and prior["core_service_identity"] != SEPARATE_CORE_IDENTITY:
        raise ValueError("invalid Core service identity in previous build receipt")
    if "uefi_boot_entries" in prior and prior["uefi_boot_entries"] is not True:
        raise ValueError("invalid UEFI boot entry profile in previous build receipt")
    if "boot_gpt" in prior:
        gpt = prior["boot_gpt"]
        if (not isinstance(gpt, dict) or set(gpt) != {"disk_uuid", "partition_table_sha256"}
                or not isinstance(gpt["disk_uuid"], str) or str(uuid.UUID(gpt["disk_uuid"])) != gpt["disk_uuid"]
                or uuid.UUID(gpt["disk_uuid"]).int == 0
                or not isinstance(gpt["partition_table_sha256"], str)
                or not re.fullmatch(r"[0-9a-f]{64}", gpt["partition_table_sha256"])):
            raise ValueError("invalid boot GPT evidence in previous build receipt")
    if previous_format == 1 and "raw_disk_bytes" in prior:
        raise ValueError("larger raw capacity requires a geometry-bearing build receipt")
    layout = Layout.from_receipt(prior) if previous_format >= 2 else Layout()
    profiles = {4: (STATIC_IPV4,), 5: (STATIC_IPV6, STATIC_DUAL), SLAAC_RECEIPT_FORMAT: (SLAAC,),
                RDNSS_RECEIPT_FORMAT: (RDNSS,), DHCP_SLAAC_RECEIPT_FORMAT: (DHCP_SLAAC,)}
    if previous_format in profiles:
        if prior.get("network_profile") not in profiles[previous_format]:
            raise ValueError("invalid network profile in previous build receipt")
    elif "network_profile" in prior:
        ssh_profiles = E1000E_STATIC_MODES if "wired_driver" in prior else VIRTIO_STATIC_MODES
        supported = {6: VIRTIO_STATIC_MODES, E1000E_RECEIPT_FORMAT: E1000E_STATIC_MODES,
                     SSH_RECEIPT_FORMAT: ssh_profiles}
        profile = prior["network_profile"]
        if not isinstance(profile, str) or profile not in supported.get(previous_format, {}):
            raise ValueError("invalid network profile in previous build receipt")
    if previous_format == E1000E_RECEIPT_FORMAT or (
            previous_format in (SSH_RECEIPT_FORMAT, DHCP_SLAAC_RECEIPT_FORMAT) and "wired_driver" in prior):
        if prior.get("wired_driver") != "e1000e":
            raise ValueError("invalid wired driver in previous native build receipt")
    elif "wired_driver" in prior:
        raise ValueError("wired driver evidence requires build receipt format 8, 9 or 13")
    if previous_format == SSH_RECEIPT_FORMAT or (
            previous_format in router_formats and "ssh_console" in prior):
        if prior.get("ssh_console") != SSH_PROFILE:
            raise ValueError("invalid SSH console in previous build receipt")
    elif "ssh_console" in prior:
        raise ValueError("SSH console evidence requires build receipt format 9, 10, 11 or 13")
    limits = None
    if previous_format == 6 or (previous_format in extended_formats and "core_limits" in prior):
        limits = CoreLimits.from_receipt(prior.get("core_limits"))
    elif "core_limits" in prior:
        raise ValueError("Core resource limits require build receipt format 6, 8, 9, 10, 11 or 13")
    if previous_format == 3 or (previous_format >= 4 and "secure_boot" in prior):
        trust = prior.get("secure_boot")
        if (not isinstance(trust, dict) or set(trust) != {"scheme", "certificate_sha256", "efi_stub_sha256"}
                or trust["scheme"] != boot_media.SECURE_BOOT_SCHEME or any(
                    not isinstance(trust[key], str) or not re.fullmatch(r"[0-9a-f]{64}", trust[key])
                    for key in ("certificate_sha256", "efi_stub_sha256"))):
            raise ValueError("invalid Secure Boot evidence in previous build receipt")
    elif "secure_boot" in prior:
        raise ValueError("Secure Boot evidence requires build receipt format 3 or later")
    if "secure_boot_enforcement_required" in prior and (
            prior["secure_boot_enforcement_required"] is not True or "secure_boot" not in prior):
        raise ValueError("invalid Secure Boot enforcement in previous build receipt")
    return prior, layout, limits


def read_gpt_copy(disk, header_lba, alternate_lba, entries_lba, usable, *, first_buffer_lba=0):
    disk.seek((header_lba - first_buffer_lba) * SECTOR_BYTES)
    sector = disk.read(SECTOR_BYTES)
    if len(sector) != SECTOR_BYTES:
        raise ValueError("incomplete GPT header")
    (signature, revision, size, checksum, reserved, current, alternate, first, last, disk_id,
     entries, count, entry_size, entries_checksum) = GPT_HEADER.unpack_from(sector)
    if (signature != b"EFI PART" or revision != 0x10000 or not GPT_HEADER.size <= size <= SECTOR_BYTES
            or reserved != 0 or (current, alternate, entries) != (header_lba, alternate_lba, entries_lba)
            or (first, last) != usable or not 0 < count * entry_size <= MIB):
        raise ValueError("missing or inconsistent GPT header")
    if binascii.crc32(sector[:16] + bytes(4) + sector[20:size]) != checksum:
        raise ValueError("invalid GPT header checksum")
    table_bytes = count * entry_size
    offset = entries_lba * SECTOR_BYTES
    boundary = (first if header_lba == 1 else header_lba) * SECTOR_BYTES
    if entry_size < 128 or offset + table_bytes > boundary:
        raise ValueError("relocated GPT table exceeds its reserved area")
    disk.seek(offset - first_buffer_lba * SECTOR_BYTES)
    partitions = disk.read(table_bytes)
    if len(partitions) != table_bytes or binascii.crc32(partitions) != entries_checksum:
        raise ValueError("invalid GPT table checksum")
    return disk_id, count, entry_size, partitions


def valid_protective_mbr(sector, final_lba):
    return (len(sector) == SECTOR_BYTES and sector[510:] == b"\x55\xaa" and sector[450] == 0xEE
            and struct.unpack_from("<II", sector, 454) == (1, final_lba))


def verify_relocated_gpt(image, target_size, table):
    """Require two complete GPT copies with matching identities and partition tables."""
    last_sector = target_size // SECTOR_BYTES - 1
    usable = table["firstlba"], table["lastlba"]
    with open(image, "rb") as disk:
        if not valid_protective_mbr(disk.read(SECTOR_BYTES), last_sector):
            raise ValueError("relocated image has an invalid protective MBR")
        primary = read_gpt_copy(disk, 1, last_sector, 2, usable)
        backup = read_gpt_copy(disk, last_sector, 1, usable[1] + 1, usable)
    if primary != backup or uuid.UUID(bytes_le=primary[0]) != uuid.UUID(table["id"]):
        raise ValueError("relocated image GPT copies do not agree")
    return primary


def boot_gpt_evidence(disk, layout, table):
    """Read the disk GUID and the two identical, standard GPT entry arrays."""
    identity, count, entry_size, entries = verify_relocated_gpt(disk, layout.disk_bytes, table)
    disk_id = uuid.UUID(bytes_le=identity)
    if disk_id.int == 0 or (count, entry_size) != (128, 128) or table["lastlba"] != layout.disk_bytes // SECTOR_BYTES - 34:
        raise ValueError("unsupported GPT envelope for native boot")
    return {"disk_uuid": str(disk_id), "partition_table_sha256": hashlib.sha256(entries).hexdigest()}


def validate_layout(work, disk, layout, *, pass_fds=()):
    boot_media.run(work, ["sfdisk", "--verify", disk], pass_fds=pass_fds)
    limit = 16 * 1024
    with tempfile.TemporaryFile(dir=work) as listing:
        subprocess.run(["sfdisk", "--json", disk], stdin=subprocess.DEVNULL, stdout=listing,
                       check=True, timeout=30, pass_fds=pass_fds, preexec_fn=file_limit(limit))
        listing.seek(0)
        gpt = json.loads(listing.read(limit + 1))["partitiontable"]
    expected = [(start * 2048, size * 2048, kind) for start, size, kind in layout.partitions]
    if (gpt["label"], gpt["unit"], gpt["sectorsize"]) != ("gpt", "sectors", 512) or [
            (p["start"], p["size"], p["type"]) for p in gpt["partitions"]] != expected:
        raise ValueError("unsupported previous PsiOS GPT layout")
    if layout.raw_disk_bytes is not None:
        verify_relocated_gpt(disk, layout.disk_bytes, gpt)
    return gpt


def relocate_backup_gpt(work, disk, previous, source_bytes, target_bytes):
    previous_backup = (previous["lastlba"] + 1) * SECTOR_BYTES
    tail_bytes = source_bytes - previous_backup
    if not 2 * SECTOR_BYTES <= tail_bytes <= MIB:
        raise ValueError("unsupported GPT backup area on the source image")
    with disk.open("r+b") as out:
        out.truncate(target_bytes)
    command = ["sfdisk", "--quiet", "--no-reread", "--no-tell-kernel", "--relocate", "gpt-bak-std", disk]
    try:
        boot_media.run(work, command)
    except subprocess.SubprocessError as error:
        raise ValueError("sfdisk could not relocate the verified GPT to the target capacity") from error
    target_backup = target_bytes - tail_bytes
    # libfdisk leaves the prior backup bytes on the disk.
    with disk.open("r+b") as out:
        out.seek(previous_backup)
        out.write(bytes(min(source_bytes, target_backup) - previous_backup))
    return target_backup


def file_limit(max_bytes):
    soft, _ = resource.getrlimit(resource.RLIMIT_FSIZE)
    limit = max_bytes if soft == resource.RLIM_INFINITY else min(max_bytes, soft)
    return partial(resource.setrlimit, resource.RLIMIT_FSIZE, (limit, limit))


def filesystem_state(path, expected_uuid):
    with path.open("rb") as fs:
        fs.seek(1024)
        return filesystem_superblock(fs.read(1024), expected_uuid)


def filesystem_superblock(superblock, expected_uuid):
    if len(superblock) != 1024:
        raise ValueError("incomplete ext4 superblock")
    magic, state = struct.unpack_from("<HH", superblock, 56)
    if magic != 0xEF53 or str(uuid.UUID(bytes=superblock[104:120])) != expected_uuid:
        raise ValueError("ext4 partition does not match the previous deployment UUID")
    compat, incompat, ro_compat = struct.unpack_from("<III", superblock, 92)
    journal_inode, journal_device = struct.unpack_from("<II", superblock, 224)
    if (compat & 4) == 0 or journal_inode == 0 or journal_device != 0 or any(superblock[208:224]):
        raise ValueError("expected an ext4 filesystem with an internal journal")
    # These are EXT4_VALID_FS, HAS_JOURNAL, RECOVER and ORPHAN_PRESENT.
    return state, bool(incompat & 4 or ro_compat & 0x10000)


def check_filesystem(work, disk, index, expected_uuid, layout, *, allow_replay=True, tools=None):
    partition = layout.partitions[index]
    start, size, _ = partition
    fs = work / f"previous-partition-{index + 1}.ext4"
    with disk.open("rb") as source, fs.open("xb") as out:
        source.seek(start * MIB)
        copy_mib(source, out, size, replace=False)
        out.truncate(size * MIB)
    state, pending = filesystem_state(fs, expected_uuid)
    if not allow_replay and (state, pending) != (1, False):
        raise ValueError(f"partition {index + 1} filesystem must be clean")
    if pending and (state & ~1) == 0:
        command = boot_media.tool_command(["e2fsck", "-p", "-E", "journal_only", fs], tools)
        replay = subprocess.run(command, stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, timeout=90, preexec_fn=file_limit(size * MIB))
        if replay.returncode not in (0, 1):
            raise ValueError(f"could not replay partition {index + 1} ext4 journal")
        state, still_pending = filesystem_state(fs, expected_uuid)
    else:
        still_pending = pending
    if state != 1 or still_pending:
        raise ValueError(f"partition {index + 1} requires filesystem repair before upgrade")
    boot_media.run(work, ["e2fsck", "-f", "-n", fs], tools=tools)
    if pending:
        write_partition(disk, partition, fs, replace=True)
    return fs, pending


def expand_home(work, disk, homes, previous_gpt, previous_layout, layout, home_uuid, *, tools):
    target_bytes = layout.home_mib * MIB
    previous_backup = (previous_gpt["lastlba"] + 1) * SECTOR_BYTES
    verify_relocated_gpt(disk, previous_layout.disk_bytes, previous_gpt)
    home_start = layout.partitions[2][0] * MIB
    unused_start = home_start + previous_layout.home_mib * MIB
    unused_end = min(home_start + target_bytes, previous_backup)
    zero = bytes(MIB)
    with disk.open("rb") as source:
        source.seek(unused_start)
        for offset in range(unused_start, unused_end, MIB):
            length = min(MIB, unused_end - offset)
            if source.read(length) != zero[:length]:
                raise ValueError("requested home expansion contains data outside its original partition")

    # resize2fs requires an actual check after journal replay. The earlier
    # read-only check rejects a source that needs filesystem repair.
    checked = subprocess.run(["e2fsck", "-f", "-p", homes], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, timeout=90, preexec_fn=file_limit(previous_layout.home_mib * MIB))
    if checked.returncode not in (0, 1):
        raise ValueError("could not prepare the verified home filesystem for resizing")
    with homes.open("r+b") as image:
        image.truncate(target_bytes)
    subprocess.run(tools.command(["resize2fs", homes], None), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                   check=True, timeout=120, preexec_fn=file_limit(target_bytes))
    with homes.open("rb") as image:
        image.seek(1024)
        superblock = image.read(1024)
    state, pending = filesystem_superblock(superblock, home_uuid)
    blocks = struct.unpack_from("<I", superblock, 4)[0]
    if superblock[96] & 0x80:
        blocks |= struct.unpack_from("<I", superblock, 336)[0] << 32
    log_block_size = struct.unpack_from("<I", superblock, 24)[0]
    if state != 1 or pending or log_block_size > 6 or blocks * (1024 << log_block_size) != target_bytes:
        raise ValueError("expanded home filesystem does not match its verified UUID and capacity")
    boot_media.run(work, ["e2fsck", "-f", "-n", homes])

    backup = previous_backup
    if layout.disk_bytes > previous_layout.disk_bytes:
        backup = relocate_backup_gpt(work, disk, previous_gpt, previous_layout.disk_bytes, layout.disk_bytes)
    command = ["sfdisk", "--quiet", "--no-reread", "--no-tell-kernel", "-N", "3", disk]
    subprocess.run(command, input=f"size={target_bytes // SECTOR_BYTES}\n", text=True, check=True, timeout=30)
    gpt = validate_layout(work, disk, layout)
    partitions = previous_gpt["partitions"]
    expected = [*partitions[:2], dict(partitions[2], size=target_bytes // SECTOR_BYTES)]
    if (gpt["id"] != previous_gpt["id"] or gpt["partitions"] != expected
            or gpt["firstlba"] != previous_gpt["firstlba"] or (gpt["lastlba"] + 1) * SECTOR_BYTES != backup):
        raise ValueError("home expansion changed the verified disk or partition identities")
    verify_relocated_gpt(disk, layout.disk_bytes, gpt)
    write_partition(disk, layout.partitions[2], homes, replace=True)


def read_partition_file(work, fs, member, limit):
    name = Path(member).name
    subprocess.run(["debugfs", "-R", f"dump {member} {name}", fs], cwd=work,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True,
                   timeout=20, preexec_fn=file_limit(limit + 1))
    with boot_media.regular_file(work / name) as f:
        data = f.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"previous disk file exceeds size limit: {member}")
    return data


def read_root_file(work, fs, member, limit, modes):
    inode = subprocess.check_output(["debugfs", "-R", f"stat {member}", fs], cwd=work,
                                    stderr=subprocess.DEVNULL, text=True, timeout=20)
    if (not re.search(rf"\bType:\s+regular\s+Mode:\s+{modes}\b", inode)
            or not re.search(r"\bUser:\s+0\s+Group:\s+0\b", inode)
            or not re.search(r"^Links:\s+1\b", inode, re.MULTILINE)):
        raise ValueError(f"unsafe ownership, permissions or link count for {member}")
    return read_partition_file(work, fs, member, limit)


def validate_core_service(work, state, receipt, config):
    separate_core = "core_service_identity" in receipt
    if not separate_core and config.get("owner_client") == SEPARATE_OWNER_CONFIG["owner_client"]:
        raise ValueError("separate native Core service is missing from the build receipt")
    if "core_limits" in receipt or separate_core:
        inittab = read_root_file(work, state, "/etc/inittab", 16 * 1024, "0(?:600|644)")
        daemon = LIMITED_SERVICE if "core_limits" in receipt else SEPARATE_CORE_SERVICE
        if inittab.splitlines().count(daemon.encode()) != 1:
            raise ValueError("invalid persisted Core service launcher")
    if separate_core:
        if (config.get("socket") != "/run/psios/api.sock"
                or any(config.get(name) != value for name, value in SEPARATE_OWNER_CONFIG.items())):
            raise ValueError("invalid persisted Core and owner identity configuration")
        for name, (mode, entry) in SEPARATE_CORE_ACCOUNT.items():
            records = read_root_file(work, state, "/etc/" + name, 64 * 1024, mode)
            if records.splitlines().count(entry.encode()) != 1:
                raise ValueError("invalid persisted Core service account")


def copy_stopped_disk(disk, source_fd, disk_size):
    before = os.fstat(source_fd)
    flags = fcntl.fcntl(source_fd, fcntl.F_GETFL)
    if not stat.S_ISREG(before.st_mode) or flags & os.O_PATH or flags & os.O_ACCMODE != os.O_RDONLY:
        raise ValueError("previous PsiOS disk requires a regular read-only descriptor")
    if before.st_size != disk_size:
        raise ValueError("unsupported previous PsiOS disk size")
    options = f"driver=raw,file.driver=file,file.filename=/proc/self/fd/{source_fd},file.locking=on"
    subprocess.run(["qemu-img", "convert", "--image-opts", "-m", "1", "-O", "raw", options, disk],
                   pass_fds=(source_fd,), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, check=True,
                   timeout=90, preexec_fn=file_limit(disk_size))
    after = os.fstat(source_fd)
    if (after.st_size, after.st_mtime_ns, after.st_ctime_ns) != (before.st_size, before.st_mtime_ns, before.st_ctime_ns):
        raise ValueError("previous disk changed during capture")
    if disk.stat().st_size != disk_size:
        raise ValueError("incomplete previous disk capture")
    return sha256(disk)


def source_snapshot(work, disk, source_fd, prior, layout, signing, *, tools, expanded_layout=None):
    if expanded_layout is not None:
        tools.command(["resize2fs"], None)
    digest = copy_stopped_disk(disk, source_fd, layout.disk_bytes)
    gpt = validate_layout(work, disk, layout)
    if "boot_gpt" in prior and boot_gpt_evidence(disk, layout, gpt) != prior["boot_gpt"]:
        raise ValueError("previous disk GPT identity does not match the trusted build receipt")
    old_efi = work / "previous.efi"
    boot_media.run(work, ["mcopy", "-i", f"{disk.name}@@{ESP[0] * MIB}", EFI_PATH, old_efi])
    if sha256(old_efi) != prior["efi_application_sha256"]:
        raise ValueError("previous EFI application does not match the trusted build receipt")
    if prior.get("secure_boot"):
        signing.verify(work, old_efi)
    state, replayed_state = check_filesystem(work, disk, 1, prior["state_uuid"], layout)
    homes, replayed_home = check_filesystem(work, disk, 2, prior["home_uuid"], layout)
    marker = read_partition_file(work, state, "/deployment-uuid", 64)
    if marker != (prior["state_uuid"] + "\n").encode():
        raise ValueError("state partition deployment marker does not match the prior receipt")
    core_config = read_root_file(work, state, "/etc/psios/core.json", 64 * 1024, "0(?:444|644)")
    cfg = json.loads(core_config)
    if not isinstance(cfg, dict) or (cfg.get("state_dir"), cfg.get("witness_dir")) != ("/var/lib/psios", "/var/lib/psios.witness"):
        raise ValueError("offline upgrade requires the native state and witness locations")
    validate_persisted_network(work, state, prior)
    if "ssh_console" in prior:
        validate_persisted_ssh(work, state)
    validate_core_service(work, state, prior, cfg)
    if prior.get("local_vt"):
        validate_persisted_vt(work, state)
    state.unlink()
    if expanded_layout is not None:
        expand_home(work, disk, homes, gpt, layout, expanded_layout, prior["home_uuid"], tools=tools)
    homes.unlink()
    replayed = [part for part, replay in ((2, replayed_state), (3, replayed_home)) if replay]
    return digest, replayed, core_config


def copy_budget_mib(value):
    try:
        mib = int(value)
    except ValueError:
        mib = 0
    if not 1 <= mib <= 256:
        raise argparse.ArgumentTypeError("authority copy limit must be 1–256 MiB")
    return mib


def core_service_uid(receipt):
    return SEPARATE_CORE_UID if receipt.get("core_service_identity") == SEPARATE_CORE_IDENTITY else 1000


def verify_authority(work, disk, core_config, max_copy_mib, *, service_uid=1000):
    core = work / "bin" / "psiosd"
    config = work / "persisted-core.json"
    with config.open("xb") as file:
        config.chmod(0o600)
        file.write(core_config)
    report = json.loads(subprocess.check_output([
        sys.executable, HERE.parent / "rescue" / "inspect.py", disk,
        "--iso", work / "base.iso", "--core", core, "--core-sha256", sha256(core),
        "--partition", "2", "--state", "/psios", "--uid", str(service_uid),
        "--migration-config", config, "--max-copy-mib", str(max_copy_mib),
    ], timeout=210))
    copied = report["copied_bytes"]
    if type(copied) is not int or not 0 < copied <= max_copy_mib * MIB:
        raise ValueError("source authority report exceeds its verified copy budget")
    report["max_copy_mib"] = max_copy_mib
    report["migration_rehearsal"]["configuration_sha256"] = hashlib.sha256(core_config).hexdigest()
    return report


def prepare_trial_disk(work, disk, layout, configuration, boot_gpt):
    trial = TrialInput(uuid.uuid4(), hashlib.sha256(configuration).hexdigest())
    # A trial EFI payload can only open its own copied authority writable.
    boot_media.run(work, ["sfdisk", "--disk-id", disk, str(trial.disk_uuid)])
    table = validate_layout(work, disk, layout)
    if boot_gpt_evidence(disk, layout, table) != {**boot_gpt, "disk_uuid": str(trial.disk_uuid)}:
        raise ValueError("trial disk GPT identity does not match the candidate partition table")
    return trial


def production_receipt_format(properties):
    if properties.get("local_vt") is True:
        return LOCAL_VT_RECEIPT_FORMAT
    if properties.get("network_profile") == DHCP_SLAAC:
        return DHCP_SLAAC_RECEIPT_FORMAT
    return USB_RECEIPT_FORMAT if "usb_profile" in properties else base_receipt_format(properties)


def base_receipt_format(properties):
    if properties.get("network_profile") == DHCP_SLAAC:
        return DHCP_SLAAC_RECEIPT_FORMAT
    if properties.get("network_profile") == RDNSS:
        return RDNSS_RECEIPT_FORMAT
    if properties.get("network_profile") == SLAAC:
        return SLAAC_RECEIPT_FORMAT
    if "ssh_console" in properties:
        return SSH_RECEIPT_FORMAT
    if "wired_driver" in properties:
        return E1000E_RECEIPT_FORMAT
    if "core_limits" in properties:
        return 6
    static_formats = {STATIC_IPV4: 4, STATIC_IPV6: 5, STATIC_DUAL: 5}
    profile = properties.get("network_profile")
    if isinstance(profile, str) and profile in static_formats:
        return static_formats[profile]
    return 3 if "secure_boot" in properties else 2


def verified_home_expansion_target(upgrade, layout):
    if "home_expansion" not in upgrade:
        return None
    change = upgrade["home_expansion"]
    if (not isinstance(change, dict) or set(change) != {"previous_mib", "target_mib"}
            or type(change["previous_mib"]) is not int or type(change["target_mib"]) is not int
            or not MIN_HOME_MIB <= change["previous_mib"] < change["target_mib"] == layout.home_mib):
        raise ValueError("invalid home expansion in the verified update receipt")
    return change["target_mib"]


def finish_disk(work, disk, output, *, signing, upgrade, tools):
    manifest_path = work / "psios-deployment.json"
    manifest = json.loads(manifest_path.read_bytes())
    if signing:
        efi = boot_media.secure_efi_application(work, CMDLINE, signing, tools=tools)
    else:
        efi = boot_media.efi_application(work, CMDLINE, tools=tools)
    esp = work / "esp.fat"
    with esp.open("xb") as f:
        f.truncate(ESP[1] * MIB)
    boot_media.run(work, ["mkfs.fat", "-F", "32", "--invariant", "-n", "PSIOSBOOT", esp], tools=tools)
    boot_media.run(work, ["mmd", "-i", esp, "::/EFI", "::/EFI/BOOT"], tools=tools)
    boot_media.run(work, ["mcopy", "-i", esp, efi, EFI_PATH], tools=tools)
    write_partition(disk, ESP, esp, replace=upgrade is not None)
    with disk.open("rb") as completed:
        os.fsync(completed.fileno())
    receipt = {
        "format": production_receipt_format(manifest),
        "image": str(output), "source_commit": manifest["core_source_commit"],
        "geometry_mib": manifest["geometry_mib"], "state_uuid": manifest["required_filesystems"]["state"],
        "home_uuid": manifest["required_filesystems"]["home"],
        "deployment_manifest_sha256": sha256(manifest_path),
        "efi_application_sha256": sha256(efi), "installed_initramfs_sha256": sha256(work / "initrd"),
        "initial_image_sha256": sha256(disk),
    }
    for name in ("secure_boot", "network_profile", "wired_driver", "core_limits", "ssh_console", "raw_disk_bytes",
                 "core_service_identity", "uefi_boot_entries", "usb_profile", "local_vt", "boot_gpt"):
        if name in manifest:
            receipt[name] = manifest[name]
    if "boot_mode" in manifest:
        receipt.update(format=TRIAL_RECEIPT_FORMAT, boot_mode=manifest["boot_mode"],
                       trial_disk_uuid=manifest["trial_disk_uuid"])
    if "secure_boot_enforcement_required" in manifest:
        receipt["secure_boot_enforcement_required"] = True
    if upgrade is not None:
        receipt["upgrade"] = deepcopy(upgrade)
    return receipt


def build_update_pair(work: Path, args, source_fd: int) -> PreparedUpdate:
    """Prepare two private EFI variants of one stopped source; publish neither."""
    prior, layout, core_limits = read_receipt(args.previous_receipt)
    layout = layout.for_source(getattr(args, "source_size_bytes", None))
    previous_layout = layout
    requested_home = getattr(args, "expand_home_mib", None)
    expanded_layout = None if requested_home is None else layout.with_expanded_home(requested_home)
    work = work.absolute()
    requested = tuple(getattr(args, name, None) for name in (
        "secure_boot_key", "secure_boot_cert", "efi_stub", "efi_stub_sha256"))
    existing = prior.get("secure_boot")
    if not existing and any(value is not None for value in requested):
        raise ValueError("a signed staged update requires a signed original deployment")
    signing = None
    tools = boot_media.BootTools()
    if existing:
        if not all(requested):
            raise ValueError("a signed original deployment requires the Secure Boot signing inputs")
        signing = boot_media.prepare_secure_boot(work, *requested, tools=tools)
        if signing.certificate_sha256 != existing["certificate_sha256"]:
            raise ValueError("a signed staged update requires the original enrolled certificate")
    candidate_work, trial_work = work / "candidate", work / "trial"
    for directory in (candidate_work, trial_work):
        directory.mkdir(mode=0o700)
    candidate_disk, trial_disk = candidate_work / "installed.raw", trial_work / "installed.raw"
    source_digest, replayed, configuration = source_snapshot(
        candidate_work, candidate_disk, source_fd, prior, layout, signing, tools=tools, expanded_layout=expanded_layout)
    if expanded_layout is not None:
        layout = expanded_layout
    boot_gpt = boot_gpt_evidence(candidate_disk, layout, validate_layout(candidate_work, candidate_disk, layout))
    normalized = sha256(candidate_disk)
    with candidate_disk.open("rb") as frozen, trial_disk.open("xb") as clone:
        copy_sparse(frozen, clone, layout.disk_bytes, replace=False)
        clone.truncate(layout.disk_bytes)
    if sha256(trial_disk) != normalized:
        raise ValueError("trial disk clone does not match the normalized source")
    for disk in (candidate_disk, trial_disk):
        disk.chmod(0o600)
    trial = prepare_trial_disk(trial_work, trial_disk, layout, configuration, boot_gpt)

    wired_driver = prior.get("wired_driver")
    ssh_enabled = "ssh_console" in prior
    local_vt = prior.get("local_vt", False)
    uefi_boot_entries = prior.get("uefi_boot_entries", False)
    network_profile = prior.get("network_profile")
    usb_profile = prior.get("usb_profile")
    base = prepare_boot_inputs(candidate_work, args, wired_driver=wired_driver, ssh_enabled=ssh_enabled,
                               network_profile=network_profile, uefi_boot_entries=uefi_boot_entries, local_vt=local_vt, tools=tools)
    (trial_work / "bin").mkdir()
    # Share the pinned input kernel and binaries, but each initrd is extended independently.
    boot_inputs = ("kernel", "initrd", *core_programs(candidate_work), "psios-source", CA_PEM, CA_LICENSE, ZONE_ARCHIVE,
                   TIMEZONE_COMMAND, HOSTNAME_COMMAND, CONSOLE_PASSWORD_COMMAND)
    if wired_driver:
        boot_inputs += (E1000E_MODULE,)
    if uefi_boot_entries:
        boot_inputs += (EFIVARFS_MODULE,)
    if local_vt:
        boot_inputs += LOCAL_VT_MODULES
    if ssh_enabled:
        boot_inputs += SSH_PROGRAMS
    if network_profile == RDNSS:
        boot_inputs += (RDNSS_PROGRAM,)
    for name in boot_inputs:
        (trial_work / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(candidate_work / name, trial_work / name)
    instance, home_id = prior["state_uuid"], prior["home_uuid"]
    separate_core_owner = "core_service_identity" in prior
    for directory, mode in ((candidate_work, None), (trial_work, trial)):
        assemble_ramfs(directory, args, base, instance, home_id, layout, signing, network_profile,
                       core_limits=core_limits, trial=mode, wired_driver=wired_driver, ssh_enabled=ssh_enabled,
                       separate_core_owner=separate_core_owner, uefi_boot_entries=uefi_boot_entries, usb_profile=usb_profile, local_vt=local_vt, tools=tools, boot_gpt=boot_gpt)
    candidate_manifest = verified_deployment_inputs(candidate_work)
    trial_manifest = verified_deployment_inputs(trial_work)
    del trial_manifest["boot_mode"], trial_manifest["trial_disk_uuid"]
    del trial_manifest["payload_sha256"]["/psios-trial-config.sha256"]
    del trial_manifest["payload_sha256"]["/psios-trial-disk-id"]
    if signing:
        del trial_manifest["secure_boot_enforcement_required"]
        del trial_manifest["payload_sha256"]["/psios-trial-secure-boot-required"]
        del candidate_manifest["secure_boot_enforcement_required"]
        del candidate_manifest["payload_sha256"]["/psios-secure-boot-required"]
    if trial_manifest != candidate_manifest:
        raise ValueError("trial and candidate boot inputs disagree")

    authority = verify_authority(candidate_work, candidate_disk, configuration, args.max_copy_mib,
                                 service_uid=core_service_uid(prior))
    upgrade = {"previous_image_sha256": source_digest, "previous_source_commit": prior["source_commit"],
               "normalized_source_sha256": normalized, "verified_authority": authority,
               "replayed_ext4_partitions": replayed}
    if expanded_layout is not None:
        upgrade["home_expansion"] = {"previous_mib": previous_layout.home_mib, "target_mib": layout.home_mib}
    candidate_receipt = finish_disk(candidate_work, candidate_disk, candidate_disk,
                                    signing=signing, upgrade=upgrade, tools=tools)
    trial_receipt = finish_disk(trial_work, trial_disk, trial_disk, signing=signing, upgrade=upgrade, tools=tools)
    candidate_receipt["boot_assembly_tools"] = trial_receipt["boot_assembly_tools"] = tools.receipt()
    return PreparedUpdate(candidate_disk, trial_disk, candidate_receipt, trial_receipt,
                          candidate_work / "bin/psiosd", configuration, normalized,
                          candidate_work / "base.iso", args.max_copy_mib, tools)


def build(args):
    output = args.output.absolute()
    if os.path.lexists(output):
        raise ValueError(f"output already exists: {output}")
    with tempfile.TemporaryDirectory(dir=output.parent, prefix=".psios-disk-") as tmp:
        work = Path(tmp)
        disk = work / "installed.raw"
        prior = None
        trial = None
        expanded_layout = None
        network_profile = args.network_profile
        wired_driver = args.wired_driver
        ssh_enabled = args.ssh_authorized_key is not None
        uefi_boot_entries = getattr(args, "uefi_boot_entries", False)
        local_vt = args.local_vt
        usb_profile = USB_INVENTORY if args.usb_inventory else None
        core_limits = args.core_limits
        separate_core_owner = getattr(args, "separate_core_owner", False)
        signing = None
        tools = boot_media.BootTools()
        if args.secure_boot_key:
            signing = boot_media.prepare_secure_boot(work, args.secure_boot_key, args.secure_boot_cert,
                                                    args.efi_stub, args.efi_stub_sha256, tools=tools)
        if args.upgrade_from:
            prior, layout, core_limits = read_receipt(args.previous_receipt)
            layout = layout.for_source(args.source_size_bytes)
            previous_layout = layout
            if args.expand_home_mib is not None:
                expanded_layout = layout.with_expanded_home(args.expand_home_mib)
            network_profile = prior.get("network_profile")
            wired_driver = prior.get("wired_driver")
            ssh_enabled = "ssh_console" in prior
            separate_core_owner = "core_service_identity" in prior
            uefi_boot_entries = prior.get("uefi_boot_entries", False)
            local_vt = prior.get("local_vt", False)
            usb_profile = prior.get("usb_profile")
            if prior.get("secure_boot") and (signing is None or
                    signing.certificate_sha256 != prior["secure_boot"]["certificate_sha256"]):
                raise ValueError("a Secure Boot upgrade requires the existing signing certificate")
            instance, home_id = prior["state_uuid"], prior["home_uuid"]
            with boot_media.regular_file(args.upgrade_from) as source:
                source_digest, replayed, core_config = source_snapshot(
                    work, disk, source.fileno(), prior, layout, signing, tools=tools, expanded_layout=expanded_layout)
            if expanded_layout is not None:
                layout = expanded_layout
            boot_gpt = boot_gpt_evidence(disk, layout, validate_layout(work, disk, layout))
            if args.trial_boot:
                trial = prepare_trial_disk(work, disk, layout, core_config, boot_gpt)
        else:
            layout = requested_layout(args)
            instance, home_id = str(uuid.uuid4()), str(uuid.uuid4())
        base = prepare_boot_inputs(work, args, wired_driver=wired_driver, ssh_enabled=ssh_enabled,
                                   network_profile=network_profile, uefi_boot_entries=uefi_boot_entries, local_vt=local_vt, tools=tools)
        if not prior:
            boot_gpt = new_disk(work, disk, args, instance, home_id, layout)
        assemble_ramfs(work, args, base, instance, home_id, layout, signing, network_profile, core_limits=core_limits,
                       trial=trial, wired_driver=wired_driver, ssh_enabled=ssh_enabled,
                       separate_core_owner=separate_core_owner, uefi_boot_entries=uefi_boot_entries, usb_profile=usb_profile, local_vt=local_vt, tools=tools, boot_gpt=boot_gpt)
        disk.chmod(0o600)
        upgrade = None
        if prior:
            upgrade = {
                "previous_image_sha256": source_digest,
                "previous_source_commit": prior["source_commit"],
                "verified_authority": verify_authority(work, disk, core_config, args.max_copy_mib,
                                                       service_uid=core_service_uid(prior)),
                "replayed_ext4_partitions": replayed,
            }
            if expanded_layout is not None:
                upgrade["home_expansion"] = {"previous_mib": previous_layout.home_mib, "target_mib": layout.home_mib}
        receipt = finish_disk(work, disk, output, signing=signing, upgrade=upgrade, tools=tools)
        receipt["boot_assembly_tools"] = tools.receipt()
        # No existing image or block device is ever an install target.
        os.link(disk, output)
        fd = os.open(output.parent, os.O_DIRECTORY | os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    print(json.dumps(receipt))


def requested_layout(args):
    return Layout(MIN_STATE_MIB if args.state_mib is None else args.state_mib,
                  MIN_HOME_MIB if args.home_mib is None else args.home_mib)


def layout_preview(state_mib=MIN_STATE_MIB, home_mib=MIN_HOME_MIB):
    layout = Layout(state_mib, home_mib)
    partitions = layout.partitions
    names = ("efi", "state", "home")
    return {
        "total_mib": layout.image_mib,
        "total_bytes": layout.disk_bytes,
        "partitions": {
            name: {"start_mib": start, "start_bytes": start * MIB,
                   "size_mib": size, "size_bytes": size * MIB, "type": kind}
            for name, (start, size, kind) in zip(names, partitions)
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", nargs="?", type=Path)
    parser.add_argument("--preview-layout", action="store_true",
                        help="print the new disk layout and exit without building anything")
    parser.add_argument("--kernel-iso", type=Path)
    parser.add_argument("--core-archive", type=Path)
    parser.add_argument("--core-sha256", help="complete archive digest obtained after provenance verification")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--console-hash", type=Path, help="private file containing an operator SHA-512 crypt hash")
    mode.add_argument("--upgrade-from", type=Path, help="stopped native development disk to copy without changes")
    parser.add_argument("--previous-receipt", type=Path, help="trusted build receipt for the stopped disk")
    parser.add_argument("--source-size-bytes", type=int, help="installed raw capacity from an approved larger-target plan")
    parser.add_argument("--hostname", help="single DNS-label hostname for a new disk")
    parser.add_argument("--timezone", help="IANA time zone for a new disk (default UTC)")
    parser.add_argument("--uefi-boot-entries", action="store_true", help="read firmware boot entry numbers on a new disk")
    parser.add_argument("--trial-boot", action="store_true", help="create an isolated non-activating EFI upgrade candidate")
    parser.add_argument("--separate-core-owner", action="store_true", help="give Core a separate Linux service UID on a new disk")
    parser.add_argument("--max-copy-mib", type=copy_budget_mib,
                        help="authority database and journals to copy during upgrade (default 64 MiB)")
    parser.add_argument("--local-vt", action="store_true", help="enable the psios text login on the EFI framebuffer")
    parser.add_argument("--root-console-hash", type=Path, help="optional private hash for local system administration; default locks root")
    parser.add_argument("--maintenance-console", action="store_true",
                        help="allow the local root console to diagnose a failed Core authority on a new disk")
    parser.add_argument("--ssh-authorized-key", type=Path, help="authorize an Ed25519 public key for the psios SSH console")
    parser.add_argument("--usb-inventory", action="store_true",
                        help="enumerate PCI xHCI USB devices on a new disk with device authorization disabled")
    boot_media.add_signing_arguments(parser)
    network = parser.add_mutually_exclusive_group()
    network.add_argument("--dhcp-mac", type=unicast_mac, help="enable IPv4 DHCP on the matching NIC of a new disk")
    network.add_argument("--static-mac", type=unicast_mac, help="enable static networking on the matching NIC of a new disk")
    network.add_argument("--slaac-mac", type=unicast_mac, help="enable IPv6 router discovery on the matching virtio NIC of a new disk")
    parser.add_argument("--dhcp-slaac", action="store_true",
                        help="enable kernel IPv6 router discovery with the selected IPv4 DHCP interface")
    parser.add_argument("--dhcp-driver", choices=("virtio", "e1000e"),
                        help="kernel driver for the DHCP NIC (default virtio)")
    parser.add_argument("--static-driver", choices=("virtio", "e1000e"),
                        help="kernel driver for the static NIC (default virtio)")
    parser.add_argument("--static-address", type=ipaddress.IPv4Interface, help="static IPv4 address and prefix")
    parser.add_argument("--static-gateway", type=ipaddress.IPv4Address, help="optional IPv4 gateway on the static subnet")
    parser.add_argument("--static-dns", type=ipaddress.IPv4Address, action="append", default=[], help="optional IPv4 DNS server, repeat up to three times")
    parser.add_argument("--static-ipv6-address", type=ipaddress.IPv6Interface, help="static IPv6 address and prefix")
    parser.add_argument("--static-ipv6-gateway", type=ipaddress.IPv6Address, help="optional IPv6 on-link or link-local gateway")
    parser.add_argument("--static-ipv6-dns", type=ipaddress.IPv6Address, action="append", default=[], help="optional unscoped IPv6 DNS server")
    parser.add_argument("--slaac-dns", type=ipaddress.IPv6Address, action="append", default=[], help="explicit IPv6 DNS server for SLAAC")
    parser.add_argument("--slaac-rdnss", action="store_true", help="accept DNS servers advertised by the IPv6 router")
    parser.add_argument("--state-mib", type=int, help=f"state partition size of a new disk (default {MIN_STATE_MIB} MiB)")
    parser.add_argument("--home-mib", type=int, help=f"home partition size of a new disk (default {MIN_HOME_MIB} MiB)")
    parser.add_argument("--expand-home-mib", type=int, help="grow the home partition to this size in a stopped upgrade copy")
    core_options = parser.add_argument_group("new disk Core cgroup limits (provide all three to enable)")
    core_options.add_argument("--core-cpu-millicores", type=int, help="CPU quota of the Core daemon in millicores")
    core_options.add_argument("--core-memory-mib", type=int, help="hard memory limit in MiB with swap disabled for Core")
    core_options.add_argument("--core-pids-max", type=int, help="hard task count limit for Core and its descendants")
    args = parser.parse_args()
    if args.preview_layout:
        if (args.upgrade_from or args.previous_receipt or args.source_size_bytes is not None
                or args.expand_home_mib is not None or args.trial_boot
                or args.max_copy_mib is not None):
            parser.error("--preview-layout describes a new disk and cannot be combined with upgrade options")
        layout = requested_layout(args)
        print(json.dumps(layout_preview(layout.state_mib, layout.home_mib), indent=2))
        return
    if args.output is None:
        parser.error("output is required unless --preview-layout is given")
    if args.kernel_iso is None:
        parser.error("--kernel-iso is required unless --preview-layout is given")
    if args.core_archive is None:
        parser.error("--core-archive is required unless --preview-layout is given")
    if args.core_sha256 is None:
        parser.error("--core-sha256 is required unless --preview-layout is given")
    if args.console_hash is None and args.upgrade_from is None:
        parser.error("one of --console-hash or --upgrade-from is required unless --preview-layout is given")
    if not re.fullmatch(r"[0-9a-f]{64}", args.core_sha256):
        parser.error("invalid Core archive SHA-256")
    if args.source_size_bytes is not None and not args.upgrade_from:
        parser.error("--source-size-bytes requires --upgrade-from")
    if args.upgrade_from and args.uefi_boot_entries:
        parser.error("upgrade preserves the source disk's UEFI boot entry profile")
    if args.expand_home_mib is not None and not args.upgrade_from:
        parser.error("--expand-home-mib requires --upgrade-from")
    if args.hostname is not None:
        if args.upgrade_from:
            parser.error("upgrade preserves /etc/hostname from the source")
        if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", args.hostname):
            parser.error("hostname must be a single DNS label of 1 to 63 ASCII letters, digits or hyphens")
    if args.timezone is not None:
        if args.upgrade_from:
            parser.error("upgrade preserves /etc/localtime from the source")
        if not timezone_name(args.timezone):
            parser.error("invalid time zone name")
    if args.dhcp_slaac and not args.dhcp_mac:
        parser.error("--dhcp-slaac requires --dhcp-mac on a new disk")
    if args.local_vt and args.upgrade_from:
        parser.error("upgrade preserves the local console profile from the source")
    if args.dhcp_driver and not args.dhcp_mac:
        parser.error("--dhcp-driver requires --dhcp-mac on a new disk")
    if args.static_driver and not args.static_mac:
        parser.error("--static-driver requires --static-mac on a new disk")
    args.wired_driver = "e1000e" if "e1000e" in (args.dhcp_driver, args.static_driver) else None
    boot_media.signing_requested(args, parser)
    args.static_network, args.static_ipv6_network = static_config(args, parser)
    args.network_profile = None
    if args.static_network:
        args.network_profile = STATIC_DUAL if args.static_ipv6_network else STATIC_IPV4
    elif args.static_ipv6_network:
        args.network_profile = STATIC_IPV6
    elif args.dhcp_slaac:
        args.network_profile = DHCP_SLAAC
    if args.network_profile and args.wired_driver:
        args.network_profile = args.network_profile.replace("virtio-", "e1000e-", 1)
    if args.slaac_dns and args.slaac_mac is None:
        parser.error("--slaac-dns requires --slaac-mac on a new disk")
    if args.slaac_rdnss and (args.slaac_mac is None or args.slaac_dns):
        parser.error("--slaac-rdnss requires --slaac-mac and excludes --slaac-dns")
    if args.slaac_mac is not None:
        args.network_profile = RDNSS if args.slaac_rdnss else SLAAC
        try:
            args.slaac_network = slaac_profile(args.slaac_mac, args.slaac_dns)
        except ValueError as error:
            parser.error(str(error))
    if args.ssh_authorized_key:
        if args.upgrade_from or not (args.dhcp_mac or args.network_profile):
            parser.error("--ssh-authorized-key requires an explicit network profile on a new disk")
        with boot_media.regular_file(args.ssh_authorized_key) as key:
            args.ssh_authorized_key = ssh_public_key(key.read(513))
    if args.upgrade_from and (not args.previous_receipt or args.root_console_hash or args.dhcp_mac or args.network_profile):
        parser.error("upgrade requires --previous-receipt and preserves console credentials and network configuration")
    if args.maintenance_console and (args.upgrade_from or not args.root_console_hash):
        parser.error("--maintenance-console requires --root-console-hash on a new disk")
    if args.upgrade_from and (args.state_mib is not None or args.home_mib is not None):
        parser.error("upgrade preserves the partition sizes from its previous build receipt")
    if args.upgrade_from and args.separate_core_owner:
        parser.error("upgrade preserves the Core service identity from its previous build receipt")
    if args.upgrade_from and args.usb_inventory:
        parser.error("upgrade preserves the USB profile from its previous build receipt")
    if args.console_hash and args.previous_receipt:
        parser.error("--previous-receipt requires --upgrade-from")
    if args.trial_boot and not args.upgrade_from:
        parser.error("--trial-boot requires --upgrade-from")
    if args.max_copy_mib is not None and not args.upgrade_from:
        parser.error("--max-copy-mib requires --upgrade-from")
    if args.max_copy_mib is None:
        args.max_copy_mib = 64
    limits = (args.core_cpu_millicores, args.core_memory_mib, args.core_pids_max)
    args.core_limits = None
    if any(value is not None for value in limits):
        if args.upgrade_from:
            parser.error("upgrade preserves Core resource limits from its previous build receipt")
        if any(value is None for value in limits):
            parser.error("provide all three Core resource limits together")
        args.core_limits = CoreLimits(*limits)
    build(args)


def discard_stdout():
    """Point stdout at /dev/null so a failed buffer cannot re-raise while exiting."""
    try:
        null = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(null, sys.stdout.fileno())
        finally:
            os.close(null)
    except (OSError, ValueError):
        pass


def stdout_error(error):
    reason = error.strerror or str(error)
    return f"cannot write result to stdout: {reason} (os error {error.errno})"


def flush_stdout():
    try:
        sys.stdout.flush()
    except OSError as error:
        discard_stdout()
        sys.exit(stdout_error(error))


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        flush_stdout()
        raise
    except (OSError, ValueError, KeyError, subprocess.SubprocessError, tarfile.TarError) as error:
        sys.exit(str(error))
    flush_stdout()
