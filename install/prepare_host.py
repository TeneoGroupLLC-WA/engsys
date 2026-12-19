#!/usr/bin/env python3
"""Prepare and boot one isolated Ubuntu pilot guest from an operator-mounted disk."""

from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import platform
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.sax.saxutils import escape

from . import firewall
from .install_common import (
    GUEST_NAME,
    InstallError,
    command,
    download,
    guard_operator,
    initialize_account,
    require_ubuntu,
    setting,
    settings,
)

PACKAGES = (
    "qemu-system-x86",
    "qemu-utils",
    "libvirt-daemon-system",
    "libvirt-daemon-driver-qemu",
    "libvirt-clients",
    "virtinst",
    "cloud-image-utils",
    "ubuntu-cloudimage-keyring",
    "iptables",
)
IMAGE_ROOT = "https://cloud-images.ubuntu.com/releases/noble/release/"
IMAGE_NAME = "ubuntu-24.04-server-cloudimg-amd64.img"
KVM_PROBE = (
    "import fcntl,os; fd=os.open('/dev/kvm',os.O_RDWR); "
    "assert fcntl.ioctl(fd,0xae00)==12; os.close(fcntl.ioctl(fd,0xae01,0)); os.close(fd)"
)
PRIVATE_DESTINATIONS = (
    "0.0.0.0/8",
    "10.0.0.0/8",
    "100.64.0.0/10",
    "127.0.0.0/8",
    "169.254.0.0/16",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "198.18.0.0/15",
    "224.0.0.0/4",
    "240.0.0.0/4",
)


@dataclass(frozen=True)
class Pilot:
    mount: Path
    name: str
    service_user: str
    service_group: str
    admin: str
    subnet: ipaddress.IPv4Network
    disk_gib: int
    memory_mib: int
    vcpus: int

    @property
    def bridge(self) -> str:
        return "br-" + self.name

    @property
    def address(self) -> str:
        return str(self.subnet[10])

    @property
    def directory(self) -> Path:
        return self.mount / self.name


def load(path: Path) -> Pilot:
    values = settings(path)
    account = r"[a-z_][a-z0-9_-]{0,30}"
    mount = Path(setting(values, "ENGSYS_DATA_MOUNT", r"/srv/[a-zA-Z0-9_/-]+"))
    if not mount.is_relative_to(Path("/srv")) or mount != mount.resolve():
        raise InstallError("The storage mount must be a canonical directory under /srv.")
    subnet = ipaddress.IPv4Network(setting(values, "ENGSYS_GUEST_SUBNET", r"[0-9.]+/24"))
    lan_ranges = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
    if not any(subnet.subnet_of(ipaddress.IPv4Network(net)) for net in lan_ranges):
        raise InstallError("Choose a private /24 for the isolated guest network.")
    config = Pilot(
        mount,
        setting(values, "ENGSYS_GUEST_NAME", GUEST_NAME),
        setting(values, "ENGSYS_RUNNER_USER", account),
        setting(values, "ENGSYS_RUNNER_GROUP", account),
        setting(values, "ENGSYS_GUEST_ADMIN", account),
        subnet,
        int(setting(values, "ENGSYS_GUEST_DISK_GIB", r"[1-9][0-9]{1,2}")),
        int(setting(values, "ENGSYS_GUEST_MEMORY_MIB", r"[1-9][0-9]{3,4}")),
        int(setting(values, "ENGSYS_GUEST_VCPUS", r"[1-9][0-9]?")),
    )
    if (
        config.admin in {"root", config.service_user}
        or config.service_user == "root"
        or config.service_group == "root"
    ):
        raise InstallError("Use distinct non-root operator and runner identities.")
    return config


def require_storage(config: Pilot, expected_uuid: str | None = None) -> str:
    try:
        info = json.loads(
            command(
                "findmnt",
                "--json",
                "--mountpoint",
                str(config.mount),
                "--output",
                "TARGET,SOURCE,FSTYPE,OPTIONS,UUID",
                capture=True,
            )
        )["filesystems"][0]
    except (subprocess.CalledProcessError, IndexError) as error:
        raise InstallError(
            f"Mount the dedicated disk at {config.mount} before installing."
        ) from error
    if (
        info["target"] != str(config.mount)
        or info["fstype"] != "ext4"
        or "rw" not in info["options"].split(",")
        or config.mount.stat().st_dev == Path("/").stat().st_dev
        or not info["source"].startswith("/dev/")
    ):
        raise InstallError(
            "The configured directory must be a separate writable ext4 block-device mount."
        )
    mount_stat = config.mount.stat()
    if mount_stat.st_uid != 0 or mount_stat.st_mode & 0o022:
        raise InstallError(
            "The dedicated filesystem root must be root-owned and writable by root only."
        )
    if expected_uuid is not None and info.get("uuid") != expected_uuid:
        raise InstallError("The mounted filesystem UUID does not match the operator-approved disk.")
    if (
        not config.directory.exists()
        and shutil.disk_usage(config.mount).free < (config.disk_gib + 8) << 30
    ):
        raise InstallError(
            "The dedicated disk is too small for the guest image and host working space."
        )
    return str(info["source"])


def host_routes(config: Pilot) -> tuple[str, tuple[str, ...]]:
    routes = json.loads(command("ip", "-j", "-4", "route", "show", "table", "main", capture=True))
    uplinks = {route["dev"] for route in routes if route["dst"] == "default" and "dev" in route}
    if len(uplinks) != 1:
        raise InstallError("Expected exactly one IPv4 default uplink for the pilot network.")
    local = set(PRIVATE_DESTINATIONS)
    for route in routes:
        if route["dst"] == "default" or route.get("dev") == config.bridge:
            continue
        network = ipaddress.IPv4Network(route["dst"], strict=False)
        if config.subnet.overlaps(network):
            raise InstallError(f"Pilot network overlaps an existing host route: {network}.")
        local.add(str(network))
    # Collapse overlapping ranges to keep the guest deny policy compact.
    return uplinks.pop(), tuple(
        map(str, ipaddress.collapse_addresses(map(ipaddress.IPv4Network, local)))
    )


def firewall_policy(config: Pilot, uplink: str, blocked: tuple[str, ...]) -> str:
    return (
        json.dumps(
            firewall.policies(
                config.name, config.bridge, config.address, str(config.subnet[1]), uplink, blocked
            )
        )
        + "\n"
    )


def install_firewall(config: Pilot, staging: Path, policy: str) -> None:
    hook = firewall.hook_path(config.name)
    path = firewall.policy_path(config.name)
    rules = staging / "firewall.json"
    rules.write_text(policy, encoding="utf-8")
    command("install", "-d", "-m", "0755", str(path.parent), str(hook.parent), sudo=True)
    command("install", "-m", "0644", str(rules), str(path), sudo=True)
    command("install", "-m", "0755", str(Path(firewall.__file__).resolve()), str(hook), sudo=True)
    command(str(hook), config.name, "validate", "begin", "-", sudo=True)
    # libvirt discovers hooks at daemon startup. Refresh only the active QEMU manager.
    active = command(
        "systemctl",
        "list-units",
        "--type=service",
        "--state=active",
        "--plain",
        "--no-legend",
        "libvirtd.service",
        "virtqemud.service",
        capture=True,
    )
    for unit in ("libvirtd.service", "virtqemud.service"):
        if any(line.split()[0] == unit for line in active.splitlines() if line.strip()):
            command("systemctl", "try-restart", unit, sudo=True)


def guest_mac(name: str) -> str:
    digest = hashlib.sha256(name.encode()).hexdigest()
    return "52:54:00:" + ":".join(digest[i : i + 2] for i in range(0, 6, 2))


def network_xml(config: Pilot) -> str:
    return (
        f"<network><name>{escape(config.name)}</name><forward mode='nat'/>"
        f"<bridge name='{config.bridge}' stp='on' delay='0'/>"
        f"<ip address='{config.subnet[1]}' prefix='24'><dhcp>"
        f"<host mac='{guest_mac(config.name)}' name='{config.name}' ip='{config.address}'/>"
        f"</dhcp></ip></network>"
    )


def lock_down_guest(config: Pilot, public_key: str) -> str:
    if not re.fullmatch(r"ssh-(?:ed25519|rsa) [A-Za-z0-9+/=]+(?: [^\r\n]*)?", public_key):
        raise InstallError("Supply a single OpenSSH Ed25519 or RSA public key.")
    return f"""#cloud-config
hostname: {config.name}
ssh_pwauth: false
disable_root: true
users:
  - name: {config.admin}
    lock_passwd: true
    sudo: 'ALL=(ALL) NOPASSWD:ALL'
    shell: /bin/bash
    ssh_authorized_keys:
      - {json.dumps(" ".join(public_key.split()[:2]))}
write_files:
  - path: /etc/engsys/pilot-guest
    owner: root:root
    permissions: '0644'
    content: {config.name}
"""


def cloud_image(directory: Path) -> Path:
    sums, signature, image = (
        directory / name for name in ("SHA256SUMS", "SHA256SUMS.gpg", IMAGE_NAME)
    )
    for path in (sums, signature):
        download(IMAGE_ROOT + path.name, path)
    command(
        "gpgv",
        "--keyring",
        "/usr/share/keyrings/ubuntu-cloudimage-keyring.gpg",
        str(signature),
        str(sums),
    )
    entries = (line.split() for line in sums.read_text().splitlines())
    digest = next(
        (
            fields[0]
            for fields in entries
            if len(fields) == 2 and fields[1].lstrip("*") == IMAGE_NAME
        ),
        None,
    )
    if digest is None:
        raise InstallError("No signed checksum was found for the Ubuntu image.")
    download(IMAGE_ROOT + IMAGE_NAME, image, digest)
    return image


def prepare(
    config: Pilot,
    key: str,
    uplink: str,
    blocked: tuple[str, ...],
    staging: Path,
    disk_uuid: str,
) -> None:
    command("sudo", "-v")
    command("apt-get", "update", sudo=True)
    command("apt-get", "install", "-y", *PACKAGES, sudo=True)
    command("/usr/bin/python3", "-c", KVM_PROBE, sudo=True)
    if "ubuntu24.04" not in command("virt-install", "--osinfo", "list", capture=True).split():
        raise InstallError("The installed osinfo database must include Ubuntu 24.04.")
    if config.directory.exists():
        raise InstallError(
            f"{config.directory} already exists. Check the previous install before retrying."
        )
    for objects in ("list", "net-list"):
        if (
            config.name
            in command(
                "virsh",
                "-c",
                "qemu:///system",
                objects,
                "--all",
                "--name",
                sudo=True,
                capture=True,
            ).splitlines()
        ):
            raise InstallError(f"The libvirt name {config.name} is already used.")

    image = cloud_image(staging)
    install_firewall(config, staging, firewall_policy(config, uplink, blocked))
    require_storage(config, disk_uuid)
    home = config.mount / "service-home"
    initialize_account(config.service_user, config.service_group, home)
    command(
        "install",
        "-d",
        "-m",
        "0750",
        "-o",
        config.service_user,
        "-g",
        config.service_group,
        str(home),
        sudo=True,
    )
    command("install", "-d", "-m", "0755", str(config.directory), sudo=True)
    user_data, meta_data = (staging / file for file in ("user-data", "meta-data"))
    user_data.write_text(lock_down_guest(config, key), encoding="utf-8")
    meta_data.write_text(
        f"instance-id: {config.name}\nlocal-hostname: {config.name}\n", encoding="utf-8"
    )
    disk = config.directory / "root.qcow2"
    seed = config.directory / "seed.iso"
    command("qemu-img", "convert", "-O", "qcow2", str(image), str(disk), sudo=True)
    command("qemu-img", "resize", str(disk), f"{config.disk_gib}G", sudo=True)
    command("cloud-localds", str(seed), str(user_data), str(meta_data), sudo=True)
    xml = staging / "network.xml"
    xml.write_text(network_xml(config), encoding="utf-8")
    command("virsh", "-c", "qemu:///system", "net-define", str(xml), sudo=True)
    command("virsh", "-c", "qemu:///system", "net-start", config.name, sudo=True)
    command(
        "virt-install",
        "--connect",
        "qemu:///system",
        "--name",
        config.name,
        "--virt-type",
        "kvm",
        "--memory",
        str(config.memory_mib),
        "--vcpus",
        str(config.vcpus),
        "--osinfo",
        "ubuntu24.04",
        "--import",
        "--graphics",
        "none",
        "--noautoconsole",
        "--disk",
        f"path={disk},format=qcow2,bus=virtio",
        "--disk",
        f"path={seed},device=cdrom,readonly=on",
        "--network",
        f"network={config.name},model=virtio,mac={guest_mac(config.name)}",
        sudo=True,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--resume", action="store_true")
    parser.add_argument("--ssh-public-key", type=Path)
    parser.add_argument("--disk-uuid", help="UUID of the new dedicated ext4 filesystem")
    args = parser.parse_args()
    try:
        guard_operator()
        require_ubuntu("24.04", "26.04")
        config = load(args.env_file)
        if platform.machine() != "x86_64" or not Path("/dev/kvm").exists():
            raise InstallError("The pilot requires x86-64 and an exposed /dev/kvm device.")
        if (args.apply or args.resume) and not re.fullmatch(r"[0-9a-f-]{36}", args.disk_uuid or ""):
            raise InstallError("Supply the trusted ext4 filesystem UUID with --disk-uuid.")
        source = require_storage(config, args.disk_uuid)
        uplink, blocked = host_routes(config)
        print(
            f"{config.mount}: {source}; guest {config.name}: {config.address}, "
            f"{config.vcpus} vCPU, {config.memory_mib} MiB, {config.disk_gib} GiB image."
        )
        if args.apply:
            if args.ssh_public_key is None:
                raise InstallError("Pass the operator SSH public key with --ssh-public-key.")
            key = args.ssh_public_key.read_text(encoding="utf-8").strip()
            lock_down_guest(config, key)
            with TemporaryDirectory(prefix="engsys-install-") as directory:
                prepare(config, key, uplink, blocked, Path(directory), args.disk_uuid)
        elif args.resume:
            policy = firewall.policy_path(config.name)
            if not policy.is_file() or policy.read_text(encoding="utf-8") != firewall_policy(
                config, uplink, blocked
            ):
                raise InstallError(
                    "Saved firewall rules do not match current host routes. Review before resuming."
                )
            command(
                str(firewall.hook_path(config.name)),
                config.name,
                "validate",
                "begin",
                "-",
                sudo=True,
            )
            active = command(
                "virsh",
                "-c",
                "qemu:///system",
                "net-list",
                "--name",
                sudo=True,
                capture=True,
            )
            if config.name not in active.splitlines():
                command("virsh", "-c", "qemu:///system", "net-start", config.name, sudo=True)
            running = command(
                "virsh",
                "-c",
                "qemu:///system",
                "list",
                "--name",
                sudo=True,
                capture=True,
            )
            if config.name not in running.splitlines():
                command("virsh", "-c", "qemu:///system", "start", config.name, sudo=True)
            else:
                command(
                    str(firewall.hook_path(config.name)),
                    config.name,
                    "prepare",
                    "begin",
                    "-",
                    sudo=True,
                )
        print(f"Guest SSH target: {config.admin}@{config.address}")
        return 0
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"Host installer stopped: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
