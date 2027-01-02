"""Boot and stop single-use runner VMs for the VM controller.

Each slot runs QEMU with KVM in a transient systemd unit under its own reserved UID. The
slot's overlay and seed disk are readable only by that UID, so a guest that escaped into its
QEMU process cannot reach another slot's VM, disk, or runner configuration.
"""

from __future__ import annotations

import grp
import io
import json
import os
import pwd
import re
import shutil
import stat
import tarfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from install import vm_controller, vm_network
from install.vm_network import Network, NetworkError, Runner, execute

QEMU = "/usr/bin/qemu-system-x86_64"
QEMU_IMG = "/usr/bin/qemu-img"
SYSTEMCTL = "/usr/bin/systemctl"
SYSTEMD_RUN = "/usr/bin/systemd-run"
JOURNALCTL = "/usr/bin/journalctl"
# A VM can end before its last console line reaches the journal.
CONSOLE_TRIES = 5
BRIDGE_TOOL = "/usr/sbin/bridge"
KVM = Path("/dev/kvm")
PROC = Path("/proc")
# Shared writable places a slot UID could leave files in between jobs.
SHARED = (Path("/tmp"), Path("/var/tmp"), Path("/dev/shm"))  # nosec B108
# The controller, the network unit, and every VM's console share one bounded journal.
LOG_NAMESPACE = "engsys-vm"
SEED_NAME = "seed.tar"
DISK_NAME = "disk.qcow2"


def hidden(path: Path) -> bool:
    """Whether the VM units' ProtectHome=yes hides the path, following symlinks."""
    trees = (Path("/home"), Path("/root"), Path("/run/user"))
    return any(item.is_relative_to(tree) for item in (path, path.resolve()) for tree in trees)


def unit(slot: int) -> str:
    return f"engsys-vm-slot{slot}.service"


def account(slot: int) -> str:
    return f"engsys-vm-slot{slot}"


@dataclass(frozen=True)
class LaunchSettings:
    uid_base: int
    gid: int
    group: str
    vcpus: int
    image: Path
    network: Network
    overhead_mib: int = int(vm_controller.DEFAULTS["ENGSYS_VM_MEMORY_OVERHEAD_MIB"])

    @property
    def root(self) -> Path:
        # Use the configured directory, not the image's resolved one, so retargeting an image
        # link never moves running VMs' storage. check_storage refuses links on this path.
        return self.image.parent / "slots"

    def uid(self, slot: int) -> int:
        return self.uid_base + slot


def check_values(values: dict[str, str]) -> tuple[int, str, int, Path]:
    """Check the launcher values alone: UID base, group, vCPUs, and image path."""
    uid_text = values.get("ENGSYS_VM_UID_BASE", "")
    group = values.get("ENGSYS_VM_GROUP", "")
    vcpus_text = values.get("ENGSYS_VM_VCPUS", "4")
    if not re.fullmatch(r"[1-9][0-9]{3,8}", uid_text):
        raise ValueError("Set ENGSYS_VM_UID_BASE to a UID from 1000 upward.")
    if not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", group):
        raise ValueError("Set ENGSYS_VM_GROUP to the group of the VM slot accounts.")
    if not re.fullmatch(r"[1-9][0-9]?", vcpus_text) or int(vcpus_text) > 64:
        raise ValueError("Set ENGSYS_VM_VCPUS from 1 to 64.")
    uid_base = int(uid_text)
    image = Path(values.get("ENGSYS_VM_IMAGE", ""))
    if not image.is_absolute() or hidden(image):
        raise ValueError("Set ENGSYS_VM_IMAGE to an absolute path outside home directories.")
    if uid_base + vm_network.MAX_SLOTS > 60000:
        raise ValueError("ENGSYS_VM_UID_BASE leaves no room for the VM slot UIDs.")
    return uid_base, group, int(vcpus_text), image


def parse(
    values: dict[str, str],
    *,
    users: Callable[[int], pwd.struct_passwd] = pwd.getpwuid,
    groups: Callable[[str], grp.struct_group] = grp.getgrnam,
    everyone: Callable[[], list[pwd.struct_passwd]] = pwd.getpwall,
    memberships: Callable[[str, int], list[int]] = os.getgrouplist,
) -> LaunchSettings:
    """Read the launcher settings and check the reserved UIDs and group."""
    uid_base, group, vcpus, image = check_values(values)
    for slot in range(vm_network.MAX_SLOTS):
        # systemd needs an account to run a unit under a UID.
        try:
            name = users(uid_base + slot).pw_name
        except KeyError as error:
            raise ValueError(
                f"Create the account {account(slot)} with UID {uid_base + slot}."
            ) from error
        if name != account(slot):
            raise ValueError(f"UID {uid_base + slot} belongs to {name}, not {account(slot)}.")
    try:
        entry = groups(group)
    except KeyError as error:
        raise ValueError(f"The group {group} does not exist.") from error
    # Count accounts whose primary group is the VM group, which gr_mem does not list.
    primary = {item.pw_name for item in everyone() if item.pw_gid == entry.gr_gid}
    strangers = (set(entry.gr_mem) | primary) - {
        account(slot) for slot in range(vm_network.MAX_SLOTS)
    }
    if strangers:
        raise ValueError(
            f"Only VM slot accounts may belong to {group}: {', '.join(sorted(strangers))}."
        )
    # QEMU runs with each account's supplementary groups, so allow none.
    for slot in range(vm_network.MAX_SLOTS):
        if set(memberships(account(slot), entry.gr_gid)) != {entry.gr_gid}:
            raise ValueError(f"The account {account(slot)} must belong to {group} alone.")
    return LaunchSettings(
        uid_base=uid_base,
        gid=entry.gr_gid,
        group=group,
        vcpus=vcpus,
        image=image,
        network=vm_network.parse(values),
        overhead_mib=vm_controller.bounded(
            values, "ENGSYS_VM_MEMORY_OVERHEAD_MIB", *vm_controller.OVERHEAD_RANGE
        ),
    )


ACL = "system.posix_acl_access"


def attributes(path: Path) -> list[str]:
    """List a file's extended attributes. Linux only, like the launcher."""
    names: list[str] = os.listxattr(path)  # type: ignore[attr-defined,unused-ignore]
    return names


def check_kvm(
    settings: LaunchSettings,
    device: Path = KVM,
    listing: Callable[[Path], list[str]] = attributes,
) -> None:
    """Require /dev/kvm to be open to the VM group and no one else."""
    try:
        info = device.stat()
    except OSError as error:
        raise ValueError("/dev/kvm is missing: enable hardware virtualization.") from error
    if (
        not stat.S_ISCHR(info.st_mode)
        or info.st_uid != 0
        or info.st_gid != settings.gid
        or info.st_mode & 0o060 != 0o060
        or info.st_mode & 0o007
    ):
        raise ValueError(
            f"/dev/kvm must be root's and give {settings.group} read and write, and others "
            "no access."
        )
    # With an access list, the group bits are its mask, so the mode check above can pass while
    # a named user still has access.
    if ACL in listing(device):
        raise ValueError(
            "/dev/kvm has an access control list: rerun the VM installer, which removes it."
        )


def group_readable(path: Path, gid: int) -> bool:
    """Whether a member of the group can read the file and reach it."""

    def allows(info: os.stat_result, group_bit: int, other_bit: int) -> bool:
        return bool(info.st_mode & other_bit or (info.st_gid == gid and info.st_mode & group_bit))

    try:
        if not allows(path.stat(), stat.S_IRGRP, stat.S_IROTH):
            return False
        return all(allows(parent.stat(), stat.S_IXGRP, stat.S_IXOTH) for parent in path.parents)
    except OSError:
        return False


def seed(name: str, config: str, network: dict[str, object], test: str = "") -> bytes:
    """Build the seed disk: a tar archive the guest reads from its second disk."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.USTAR_FORMAT) as archive:
        members = [
            ("engsys/name", name + "\n"),
            ("engsys/jitconfig", config + "\n"),
            ("engsys/network.json", json.dumps(network, sort_keys=True) + "\n"),
        ]
        if test:
            members.append(("engsys/test", test + "\n"))
        for member, text in members:
            data = text.encode()
            info = tarfile.TarInfo(member)
            info.size, info.mode, info.mtime = len(data), 0o600, 0
            archive.addfile(info, io.BytesIO(data))
    data = buffer.getvalue()
    return data + b"\0" * (-len(data) % (1 << 20))


def properties(settings: LaunchSettings, slot: int, memory_mib: int, directory: Path) -> list[str]:
    return [
        f"User={settings.uid(slot)}",
        f"Group={settings.group}",
        f"Description=engsys VM slot {slot}",
        "PrivateTmp=yes",
        "RemoveIPC=yes",
        f"LogNamespace={LOG_NAMESPACE}",
        "NoNewPrivileges=yes",
        "ProtectSystem=strict",
        "ProtectHome=yes",
        f"ReadWritePaths={directory}",
        "DevicePolicy=closed",
        f"DeviceAllow={KVM} rw",
        "DeviceAllow=/dev/net/tun rw",
        "CapabilityBoundingSet=",
        "ProtectKernelTunables=yes",
        "ProtectKernelModules=yes",
        "ProtectKernelLogs=yes",
        "ProtectControlGroups=yes",
        "ProtectClock=yes",
        "ProtectHostname=yes",
        "ProtectProc=invisible",
        "ProcSubset=pid",
        "LockPersonality=yes",
        "RestrictRealtime=yes",
        "RestrictSUIDSGID=yes",
        "RestrictNamespaces=yes",
        "RestrictAddressFamilies=AF_UNIX",
        "IPAddressDeny=any",
        "SystemCallArchitectures=native",
        f"MemoryMax={(memory_mib + settings.overhead_mib) << 20}",
        "MemorySwapMax=0",
        "TasksMax=256",
        "CPUWeight=50",
        "TimeoutStopSec=30",
    ]


def qemu(settings: LaunchSettings, slot: int, memory_mib: int, directory: Path) -> list[str]:
    return [
        QEMU,
        "-name",
        f"engsys-vm-slot{slot}",
        "-machine",
        "q35,accel=kvm",
        "-cpu",
        "host",
        "-smp",
        str(settings.vcpus),
        "-m",
        str(memory_mib),
        "-nodefaults",
        "-no-user-config",
        "-display",
        "none",
        "-no-reboot",
        "-serial",
        "stdio",
        "-monitor",
        "none",
        "-sandbox",
        "on,obsolete=deny,elevateprivileges=deny,spawn=deny,resourcecontrol=deny",
        "-drive",
        # Bypass the host page cache: the slot's memory limit counts cached disk writes, and
        # a write-heavy job could otherwise push QEMU over it while they wait for the disk.
        f"file={directory / DISK_NAME},if=virtio,format=qcow2,discard=unmap,cache=none,aio=native",
        "-drive",
        f"file={directory / SEED_NAME},if=virtio,format=raw,readonly=on",
        "-netdev",
        f"tap,id=net0,ifname={vm_network.tap(slot)},script=no,downscript=no",
        "-device",
        f"virtio-net-pci,netdev=net0,mac={vm_network.mac(slot)}",
        "-device",
        "virtio-balloon-pci,free-page-reporting=on",
        "-device",
        "virtio-rng-pci",
    ]


def check_storage(root: Path) -> None:
    """Require the slot directory and every ancestor to be root-owned and root-writable only.

    The launcher runs as root and deletes slot directories, so nobody else may plant a link
    or rename a directory on the way.
    """
    for path in (root, *root.parents):
        try:
            info = path.lstat()
        except FileNotFoundError:
            if path == root:
                continue
            raise
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise OSError(f"Expected a directory that only root can change: {path}.")


class QemuLauncher:
    """The VM controller's launcher: one QEMU unit per slot."""

    def __init__(
        self,
        settings: LaunchSettings,
        run: Runner = execute,
        *,
        proc: Path = PROC,
        shared: Sequence[Path] = SHARED,
        chown: Callable[[Path, int, int], None] = os.chown,
        network_check: Callable[[Network], list[str]] = vm_network.check,
        owner: Callable[[Path], int] = lambda path: path.lstat().st_uid,
        readable: Callable[[Path, int], bool] = group_readable,
        storage: Callable[[Path], None] = check_storage,
        memberships: Callable[[str, int], list[int]] = os.getgrouplist,
        users: Callable[[int], pwd.struct_passwd] = pwd.getpwuid,
        device_check: Callable[[LaunchSettings], None] = check_kvm,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.settings = settings
        self.device_check = device_check
        self.run = run
        self.proc = proc
        self.shared = shared
        self.chown = chown
        self.network_check = network_check
        self.owner = owner
        self.readable = readable
        self.storage = storage
        self.memberships = memberships
        self.users = users
        self.sleep = sleep

    def directory(self, slot: int) -> Path:
        return self.settings.root / str(slot)

    def require(self, *args: str) -> str:
        result = self.run(args)
        if result.returncode:
            raise OSError(f"{' '.join(args)} failed: {result.stderr.strip()}")
        return result.stdout

    def leftovers(self, slot: int) -> list[str]:
        """Return processes and shared files the slot's UID still owns."""
        uid = self.settings.uid(slot)
        found = []
        for entry in self.proc.glob("[0-9]*/status"):
            try:
                text = entry.read_text(encoding="ascii", errors="replace")
            except OSError:
                continue
            match = re.search(r"^Uid:\s+(\d+)", text, re.MULTILINE)
            if match and int(match.group(1)) == uid:
                found.append(f"process {entry.parent.name}")
        for top in (*self.shared, self.settings.image.parent):
            for folder, names, files in os.walk(top):
                base = Path(folder)
                if base == self.directory(slot):
                    names[:] = []
                    continue
                for item in (*names, *files):
                    try:
                        if self.owner(base / item) == uid:
                            found.append(str(base / item))
                    except OSError:
                        continue
        return found

    def network_problems(self) -> list[str]:
        """Return every way the VM network has drifted from what was loaded."""
        return self.network_check(self.settings.network)

    def start(
        self,
        slot: int,
        name: str,
        config: str,
        memory_mib: int,
        disk_gib: int,
        image: Path,
        test: str = "",
    ) -> None:
        problems = self.network_problems()
        if problems:
            raise NetworkError("The VM network has drifted: " + " ".join(problems))
        # A udev change after the controller started could give the device back to others.
        try:
            self.device_check(self.settings)
        except ValueError as error:
            raise OSError(str(error)) from None
        # QEMU opens the resolved path, so check that path: no symlink on the way can lead
        # through a hidden tree or a directory the group cannot reach.
        if hidden(image) or not self.readable(image.resolve(), self.settings.gid):
            raise OSError(f"The VM group {self.settings.group} cannot read {image} outside home.")
        image = image.resolve()
        leftovers = self.leftovers(slot)
        if leftovers:
            raise OSError(f"Slot {slot} UID still owns: {', '.join(leftovers[:5])}")
        uid, gid = self.settings.uid(slot), self.settings.gid
        # systemd runs QEMU as whichever account has the UID now, with that account's groups,
        # so check the account behind the UID at every start.
        try:
            entry = self.users(uid)
        except KeyError:
            raise OSError(f"No account has the UID {uid} of {account(slot)}.") from None
        if (
            entry.pw_name != account(slot)
            or entry.pw_gid != gid
            or set(self.memberships(entry.pw_name, gid)) != {gid}
        ):
            raise OSError(
                f"The account {account(slot)} must belong to {self.settings.group} alone."
            )
        self.storage(self.settings.root)
        directory = self.directory(slot)
        self.settings.root.mkdir(exist_ok=True)
        # Set the mode explicitly: the controller's umask may be stricter.
        self.settings.root.chmod(0o711)
        shutil.rmtree(directory, ignore_errors=True)
        directory.mkdir(mode=0o700)
        disk = directory / DISK_NAME
        self.require(
            QEMU_IMG,
            "create",
            "-q",
            "-f",
            "qcow2",
            "-F",
            "qcow2",
            "-b",
            str(image),
            str(disk),
            f"{disk_gib}G",
        )
        disk_seed = directory / SEED_NAME
        descriptor = os.open(disk_seed, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(seed(name, config, self.settings.network.guest(slot), test))
        for path in (directory, disk, disk_seed):
            self.chown(path, uid, gid)
        disk.chmod(0o600)
        device = vm_network.tap(slot)
        self.run((vm_network.IP, "link", "delete", "dev", device))
        self.require(vm_network.IP, "tuntap", "add", "dev", device, "mode", "tap", "user", str(uid))
        self.require(vm_network.IP, "link", "set", "dev", device, "master", vm_network.BRIDGE)
        # Only frames for this guest's MAC reach its tap: no unknown-unicast or multicast
        # flooding, so a guest cannot see replies meant for another slot.
        self.require(
            BRIDGE_TOOL,
            "fdb",
            "replace",
            vm_network.mac(slot),
            "dev",
            device,
            "master",
            "static",
        )
        self.require(
            BRIDGE_TOOL,
            "link",
            "set",
            "dev",
            device,
            "isolated",
            "on",
            "learning",
            "off",
            "flood",
            "off",
            "mcast_flood",
            "off",
        )
        self.require(vm_network.IP, "link", "set", "dev", device, "up")
        self.run((SYSTEMCTL, "reset-failed", unit(slot)))
        # Without --collect, a failed unit stays loaded until stop() resets it, so the
        # controller can read how the VM ended.
        arguments = [SYSTEMD_RUN, f"--unit={unit(slot)}", "--quiet"]
        arguments += [
            f"--property={item}" for item in properties(self.settings, slot, memory_mib, directory)
        ]
        self.require(*arguments, "--", *qemu(self.settings, slot, memory_mib, directory))

    def active(self, slot: int) -> bool:
        result = self.run((SYSTEMCTL, "is-active", "--quiet", unit(slot)))
        # 3 is inactive or failed and 4 is an unknown unit; anything else is an error.
        if result.returncode not in (0, 3, 4):
            raise OSError(f"The state of {unit(slot)} is unknown: {result.stderr.strip()}")
        return result.returncode == 0

    def outcome(self, slot: int) -> str:
        """systemd's result for the slot's last VM: "success", or for example "oom-kill"."""
        result = self.run((SYSTEMCTL, "show", "--property=Result", "--value", unit(slot)))
        if result.returncode:
            raise OSError(f"The result of {unit(slot)} is unknown: {result.stderr.strip()}")
        # A unit that ended cleanly is unloaded at once, and an unloaded unit shows success.
        return result.stdout.strip() or "success"

    def console_holds(self, slot: int, line: str, since: float) -> bool:
        """Whether the slot's VM printed the line on its console since the given time."""
        journal = (JOURNALCTL, f"--namespace={LOG_NAMESPACE}")
        for attempt in range(CONSOLE_TRIES):
            if attempt:
                self.sleep(1)
            self.run((*journal, "--sync"))
            output = self.require(
                *journal, f"--unit={unit(slot)}", f"--since=@{int(since)}", "--output=cat"
            )
            if line in output:
                return True
        return False

    def stop(self, slot: int) -> None:
        """Stop the VM and delete its tap device, overlay, and seed. Safe to repeat."""
        result = self.run((SYSTEMCTL, "stop", unit(slot)))
        # 5 means the unit is not loaded, which is already stopped.
        if result.returncode not in (0, 5):
            raise OSError(f"{unit(slot)} did not stop: {result.stderr.strip()}")
        if self.active(slot):
            raise OSError(f"{unit(slot)} did not stop.")
        self.run((SYSTEMCTL, "reset-failed", unit(slot)))
        device = vm_network.tap(slot)
        if vm_network.link_exists(self.run, device):
            self.require(vm_network.IP, "link", "delete", "dev", device)
        # Check before deleting as root: a link on the way could lead the deletion elsewhere.
        self.storage(self.settings.root)
        directory = self.directory(slot)
        if directory.exists():
            shutil.rmtree(directory)

    def resident_bytes(self, slot: int) -> int:
        result = self.run((SYSTEMCTL, "show", "--property=MemoryCurrent", "--value", unit(slot)))
        value = result.stdout.strip()
        return int(value) if not result.returncode and value.isdigit() else 0

    def disk_bytes(self, slot: int) -> int:
        try:
            return (self.directory(slot) / DISK_NAME).stat().st_blocks * 512
        except OSError:
            return 0


def build(values: dict[str, str]) -> QemuLauncher:
    settings = parse(values)
    check_kvm(settings)
    return QemuLauncher(settings)
