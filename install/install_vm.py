"""Install the single-use VM runner pool on a host, or apply changed VM settings.

Creates the VM group and the 16 slot accounts, gives the group sole access to /dev/kvm,
installs the controller, launcher, and network modules as one zipapp, and installs the VM
network and controller units. The controller starts only when ENGSYS_VM_ENABLED=true.
"""

from __future__ import annotations

import argparse
import grp
import hashlib
import io
import json
import os
import pwd
import re
import secrets
import subprocess
import sys
import time
import zipfile
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory

from . import vm_controller, vm_launcher, vm_network
from .install_common import (
    InstallError,
    command,
    guard_operator,
    journal_config,
    journal_retention,
    require_ubuntu,
    settings,
)
from .install_job_slots import publish, publish_journal
from .install_runner import NFT_CONFIG, SYSTEMD, check_root, directory, root_text

SETFACL = "/usr/bin/setfacl"
HOME = vm_controller.SETTINGS.parent
LIBRARY = Path("/usr/local/lib/engsys/vm")
PROGRAM = LIBRARY / "engsys-vm.pyz"
# Numbered after systemd's 70-uaccess.rules, so this rule can drop the uaccess tag that would
# let a desktop's console user open /dev/kvm.
UDEV = Path("/etc/udev/rules.d/71-engsys-vm-kvm.rules")
LEGACY_UDEV = Path("/etc/udev/rules.d/60-engsys-vm-kvm.rules")
DRAIN_POLL_SEC = 15
# How long the controller may take to confirm a drain: a few of its passes.
DRAIN_ACK_SEC = 120
# A test boot waits for a slot and then runs, each within the controller's limit.
TEST_WAIT_SEC = 2 * vm_controller.TEST_SEC + DRAIN_ACK_SEC
NETWORK_UNIT = "engsys-vm-network.service"
CONTROLLER_UNIT = "engsys-vm.service"
WANTS = "multi-user.target.wants"
# Keys the VM units read. Everything else in the deployment file stays out.
KEYS = re.compile(
    r"ENGSYS_(?:VM_(?!BUILD_)[A-Z0-9_]+|GITHUB_APP_ID|GITHUB_APP_KEY_FILE|PRESSURE_SAMPLE_SEC"
    r"|PRIVATE_NETWORKS|FREE_BYTES|METRICS_TEXTFILE_DIR)"
)
# Settings that running VMs or slot records depend on. Changing one needs a drained restart.
RESTART_KEYS = (
    "ENGSYS_METRICS_TEXTFILE_DIR",
    "ENGSYS_PRIVATE_NETWORKS",
    "ENGSYS_VM_DNS_RESOLVERS",
    "ENGSYS_VM_GROUP",
    "ENGSYS_VM_HOST_ID",
    "ENGSYS_VM_MEMORY_OVERHEAD_MIB",
    "ENGSYS_VM_SUBNET",
    "ENGSYS_VM_UID_BASE",
    "ENGSYS_VM_UPLINK",
    "ENGSYS_VM_UPLINK_GATEWAY",
    "ENGSYS_VM_VCPUS",
)
MODULES = ("__init__.py", "vm_controller.py", "vm_launcher.py", "vm_network.py")
ENTRY = '''"""engsys VM runner pool: `controller OUTPUT` or `network load|check|unload`."""

import sys

from install import vm_controller, vm_network

if __name__ == "__main__":
    action, arguments = (sys.argv[1:2] or [""])[0], sys.argv[2:]
    if action == "controller":
        sys.exit(vm_controller.main(arguments))
    if action == "network":
        sys.exit(vm_network.main(arguments))
    print("Usage: engsys-vm.pyz controller OUTPUT | network load|check|unload", file=sys.stderr)
    sys.exit(2)
'''


def vm_settings(values: dict[str, str]) -> dict[str, str]:
    """Keep only the VM keys, and check them as the controller, launcher, and network will."""
    chosen = {key: value for key, value in values.items() if KEYS.fullmatch(key)}
    try:
        vm_controller.parse(chosen)
        vm_network.parse(chosen)
        vm_launcher.check_values(chosen)
    except ValueError as error:
        raise InstallError(str(error)) from error
    # The controller runs with ProtectHome, so it cannot read a key in a home directory.
    if vm_launcher.hidden(Path(chosen["ENGSYS_GITHUB_APP_KEY_FILE"])):
        raise InstallError("Keep ENGSYS_GITHUB_APP_KEY_FILE outside home directories.")
    return chosen


def render(chosen: dict[str, str]) -> str:
    return "".join(f"{key}={chosen[key]}\n" for key in sorted(chosen))


def parse_env(text: str) -> dict[str, str]:
    pairs = (line.split("=", 1) for line in text.splitlines() if "=" in line)
    return {key: value for key, value in pairs}


def installed_settings() -> dict[str, str]:
    """The settings the running pool was given, or none on a first install."""
    try:
        return parse_env(
            command("cat", "--", str(vm_controller.SETTINGS), sudo=True, capture=True, quiet=True)
        )
    except subprocess.CalledProcessError:
        return {}


def installed_rules() -> str:
    try:
        return command("cat", "--", str(vm_network.PERSIST), sudo=True, capture=True, quiet=True)
    except subprocess.CalledProcessError:
        return ""


def running_slots() -> list[str]:
    listed = command(
        "systemctl",
        "list-units",
        "--plain",
        "--no-legend",
        "--state=active,activating,deactivating,reloading",
        "engsys-vm-slot*.service",
        capture=True,
    ).split()
    return [word for word in listed if word.endswith(".service")]


def require_slots_stopped() -> None:
    """Refuse to go on while any VM's unit still runs, so no guest outlives its network."""
    units = running_slots()
    if units:
        raise InstallError(f"VMs are still running: {', '.join(units)}. Rerun once they stop.")


def filesystem_size(image: Path) -> int:
    """Return the size of the filesystem that will hold the VM overlays, as root, because
    the image folder is closed to other accounts. On a new host the folders do not exist
    yet, so the nearest folder that exists stands for the filesystem they will be made on."""
    for folder in (image.parent / "slots", image.parent, *image.parent.parents):
        try:
            found = command(
                "stat", "-f", "-c", "%b %S", "--", str(folder), sudo=True, capture=True, quiet=True
            )
        except subprocess.CalledProcessError:
            continue
        blocks, size = found.split()
        return int(blocks) * int(size)
    raise InstallError(f"Cannot measure the filesystem for {image}.")


def check_host(chosen: dict[str, str]) -> None:
    """Run the controller's memory and disk checks and the network's route and uplink checks
    before any change."""
    try:
        settings = vm_controller.parse(chosen)
        vm_controller.check_host(
            settings, vm_controller.meminfo("MemTotal"), filesystem_size(settings.image)
        )
    except ValueError as error:
        raise InstallError(str(error)) from error
    network = vm_network.parse(chosen)
    overlapping = vm_network.routes_overlap(network, vm_network.execute)
    if overlapping:
        raise InstallError(f"ENGSYS_VM_SUBNET overlaps host routes: {', '.join(overlapping)}.")
    # Refuse a broken uplink here, before a drain stops a working pool.
    problems = vm_network.uplink_conflicts(network, vm_network.execute)
    if problems:
        raise InstallError(" ".join(problems))


def check_key(path: str) -> None:
    """Resolve the App key as root, as the controller will, and keep it outside home."""
    resolved = command("readlink", "-e", "--", path, sudo=True, capture=True).strip()
    if vm_launcher.hidden(Path(resolved)):
        raise InstallError("ENGSYS_GITHUB_APP_KEY_FILE leads into a home directory.")
    command("test", "-f", resolved, "-a", "-s", resolved, sudo=True)


def confirmed(token: str) -> bool:
    """Whether the controller has confirmed this drain request after a whole pass."""
    try:
        return vm_controller.DRAIN_ACK.read_text(encoding="ascii").strip() == token
    except OSError:
        return False


def end_drain() -> None:
    command("rm", "-f", "--", str(vm_controller.DRAIN), sudo=True)


def slot_lifetimes() -> list[int]:
    """The lifetime caps running VMs started with, from the controller's state."""
    try:
        text = command("cat", "--", str(vm_controller.STATE), sudo=True, capture=True, quiet=True)
        slots = json.loads(text).get("slots", {})
        return [int(record["lifetime_sec"]) for record in slots.values()]
    except (subprocess.CalledProcessError, ValueError, KeyError, TypeError, AttributeError):
        return []


def drain(
    limit_sec: float,
    ack_sec: float,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    token: str | None = None,
) -> None:
    """Have the controller start no VM, then wait for its running VMs to end.

    The request carries a fresh token. The controller writes it back after a whole pass that
    honored the request, so no start is in flight once it appears. An interrupted, refused, or
    timed-out drain resumes the pool before the installer stops.
    """
    token = token or secrets.token_hex(16)
    deadline = clock() + limit_sec
    acknowledged = clock() + ack_sec
    try:
        command("tee", "--", str(vm_controller.DRAIN), stdin=token, sudo=True, capture=True)
        while not confirmed(token):
            if clock() >= acknowledged:
                raise InstallError(
                    "The controller did not confirm the drain. It may predate draining: then "
                    "rerun with --restart --now, which ends running VM jobs. Otherwise check "
                    "its journal and rerun."
                )
            sleep(DRAIN_POLL_SEC)
        while units := running_slots():
            if clock() >= deadline:
                raise InstallError(f"VMs still run after the drain limit: {', '.join(units)}.")
            print(f"Draining: waiting for {len(units)} VM job(s) to finish.", flush=True)
            sleep(DRAIN_POLL_SEC)
        if not confirmed(token):
            raise InstallError("The drain ended before the restart.")
    except (Exception, KeyboardInterrupt) as error:
        # Whatever stopped the wait, end the drain so the pool takes jobs again.
        reason = str(error) or "Interrupted."
        try:
            end_drain()
        except (OSError, subprocess.CalledProcessError) as failure:
            raise InstallError(
                f"{reason} The drain could not be ended ({failure}): run "
                f"sudo rm -f {vm_controller.DRAIN}."
            ) from None
        raise InstallError(f"{reason} The pool takes jobs again; nothing was changed.") from None


def test_image(
    image: Path,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    token: str | None = None,
) -> None:
    """Have the controller boot one VM from the image with no job. Raise unless it passed."""
    if not image.is_absolute():
        raise InstallError("Give --test-image an absolute path.")
    if not controller_active():
        raise InstallError(f"Start {CONTROLLER_UNIT} before testing an image.")
    digest = installed_digest(image)
    if not digest:
        raise InstallError(f"The image {image} could not be read.")
    token = token or secrets.token_hex(16)
    request = json.dumps({"image": str(image), "sha256": digest, "token": token})
    answer = vm_controller.TEST.with_name(vm_controller.TEST.name + ".result")
    deadline = clock() + TEST_WAIT_SEC
    try:
        command(
            "install",
            "-m",
            "0600",
            "/dev/stdin",
            str(vm_controller.TEST),
            stdin=request,
            sudo=True,
            capture=True,
        )
        while True:
            try:
                found = json.loads(installed_text(answer))
            except ValueError:
                found = {}
            if found.get("token") == token:
                break
            if clock() >= deadline:
                raise InstallError(
                    "Test boot not run: the controller did not answer. It may predate test "
                    "boots; otherwise check its journal."
                )
            sleep(DRAIN_POLL_SEC)
    finally:
        # Withdrawing the request also stops a test VM that still runs.
        command("rm", "-f", "--", str(vm_controller.TEST), sudo=True)
    if found.get("result") != "pass" or found.get("sha256") != digest:
        raise InstallError(f"Test boot {found.get('result')}: {found.get('reason')}")
    print(f"Test boot passed: {image} with SHA-256 {digest}.")


def controller_active() -> bool:
    state = command(
        "systemctl", "show", "-p", "ActiveState", "--value", CONTROLLER_UNIT, capture=True
    )
    return state.strip() in ("active", "reloading", "activating")


def installed_text(path: Path) -> str:
    """A root-only file's text, or nothing when it is missing."""
    try:
        return command("cat", "--", str(path), sudo=True, capture=True, quiet=True)
    except subprocess.CalledProcessError:
        return ""
    except UnicodeDecodeError:
        # A damaged file isn't missing: it must match no expected text, and an unfinished
        # upgrade's record must still count.
        return "\ufffd"


def installed_digest(path: Path) -> str:
    try:
        listing = command("sha256sum", "--", str(path), sudo=True, capture=True, quiet=True)
    except subprocess.CalledProcessError:
        return ""
    return listing.split(" ", 1)[0]


def restart_keys_changed(previous: dict[str, str], chosen: dict[str, str]) -> list[str]:
    """The changed settings that need a drained restart. Without the running pool's settings,
    assume that every one of them changed."""
    changed = [key for key in RESTART_KEYS if not previous or previous.get(key) != chosen.get(key)]
    # The controller reloads a new image file, but the launcher keeps the slots folder beside
    # the image that it started with.
    key = "ENGSYS_VM_IMAGE"
    if Path(previous.get(key, "")).parent != Path(chosen[key]).parent:
        changed.append("the VM image's folder")
    return changed


def pending(values: dict[str, str], source: Path) -> str:
    """What applying these settings and this code would take: none, reload, restart, start, or
    disable. The deploy service uses it to leave an unchanged pool alone."""
    if not enabled(values):
        return "disable" if controller_active() else "none"
    chosen = vm_settings(values)
    if not controller_active():
        return "start"
    exporter = Path(values.get("ENGSYS_METRICS_TEXTFILE_DIR", ""))
    previous = installed_settings()
    restart = (
        bool(restart_keys_changed(previous, chosen))
        or installed_rules() != vm_network.rules(vm_network.parse(chosen))
        or installed_digest(PROGRAM) != hashlib.sha256(zipapp(source)).hexdigest()
        or installed_text(SYSTEMD / NETWORK_UNIT) != network_unit()
        or installed_text(SYSTEMD / CONTROLLER_UNIT) != controller_unit(exporter)
    )
    if restart:
        return "restart"
    reload = (
        previous != chosen
        or installed_text(UDEV) != udev_rule(chosen["ENGSYS_VM_GROUP"])
        or installed_text(journal_config(vm_launcher.LOG_NAMESPACE)) != journal_retention(values)
    )
    return "reload" if reload else "none"


def enabled(values: dict[str, str]) -> bool:
    flag = values.get("ENGSYS_VM_ENABLED", "false")
    if flag not in ("true", "false"):
        raise InstallError("Set ENGSYS_VM_ENABLED to true or false.")
    return flag == "true"


def zipapp(source: Path) -> bytes:
    """Bundle the VM modules so they import each other under `python3 -I`."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in MODULES:
            info = zipfile.ZipInfo(f"install/{name}", date_time=(1980, 1, 1, 0, 0, 0))
            info.external_attr = 0o644 << 16
            archive.writestr(info, (source / name).read_bytes())
        info = zipfile.ZipInfo("__main__.py", date_time=(1980, 1, 1, 0, 0, 0))
        info.external_attr = 0o644 << 16
        archive.writestr(info, ENTRY)
    return buffer.getvalue()


def udev_rule(group: str) -> str:
    return f'KERNEL=="kvm", GROUP="{group}", MODE="0660", TAG-="uaccess"\n'


def network_unit() -> str:
    return f"""[Unit]
Description=engsys VM runner network
Wants=network-online.target
After=network-online.target nftables.service docker.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/bin/python3 -I {PROGRAM} network load
ExecReload=/usr/bin/python3 -I {PROGRAM} network load
ExecStop=/usr/bin/python3 -I {PROGRAM} network unload
UMask=0077
LogNamespace={vm_launcher.LOG_NAMESPACE}

[Install]
WantedBy=multi-user.target
"""


def controller_unit(exporter: Path) -> str:
    # No PrivateTmp: the launcher checks the shared /tmp for files left by a slot UID.
    return f"""[Unit]
Description=engsys VM runner controller
Requires={NETWORK_UNIT}
After={NETWORK_UNIT} engsys-pressure.service

[Service]
Type=exec
ExecStart=/usr/bin/python3 -I {PROGRAM} controller {exporter / "engsys-vm.prom"}
ExecReload=/bin/kill -HUP $MAINPID
Restart=always
RestartSec=10s
TimeoutStopSec=300
StateDirectory=engsys-vm
StateDirectoryMode=0700
UMask=0077
NoNewPrivileges=yes
ProtectHome=yes
LogNamespace={vm_launcher.LOG_NAMESPACE}

[Install]
WantedBy=multi-user.target
"""


def nft_commands(text: str) -> list[str]:
    """Split an nftables file into its top-level commands: join continued lines, drop
    comments, split on newlines and semicolons outside quotes, and skip lines inside blocks.
    Whitespace inside a command is collapsed."""
    commands: list[str] = []
    current: list[str] = []
    quoted = False
    depth = start = 0
    blank = True  # Whether the physical line so far holds only whitespace.
    joined = text
    index = 0
    while index < len(joined):
        char = joined[index]
        if char == '"':
            quoted = not quoted
        elif char in "{}" and not quoted:
            depth += 1 if char == "{" else -1
        elif char == "\\" and joined[index + 1 : index + 2] == "\n" and not quoted:
            # A continued line. Checked after comments are skipped, as nftables reads it.
            current.append(" ")
            index += 2
            blank = True
            continue
        elif char == "#" and not quoted:
            end = joined.find("\n", index)
            # nftables drops a comment-only line whole, newline included, so it does not end
            # a continued command. An inline comment's newline still ends its command.
            index = len(joined) if end < 0 else end + (1 if blank else 0)
            continue
        elif char in "\n;" and not quoted:
            # Keep only top-level commands: those that start outside any block.
            if start == 0:
                commands.append(" ".join("".join(current).split()))
            current = []
            start = depth
            blank = blank if char == ";" else True
            index += 1
            continue
        if not char.isspace():
            blank = False
        current.append(char)
        index += 1
    if start == 0:
        commands.append(" ".join("".join(current).split()))
    return [item for item in commands if item]


def check_include(text: str) -> None:
    """Require the host firewall to include the VM rules after its last flush."""
    commands = nft_commands(text)
    flushes = [index for index, item in enumerate(commands) if re.match(r"flush\s+ruleset\b", item)]
    includes = [index for index, item in enumerate(commands) if item == vm_network.HOST_INCLUDE]
    if not includes or (flushes and includes[-1] < flushes[-1]):
        raise InstallError(
            f"Add this top-level line to {NFT_CONFIG}, after any flush ruleset and before "
            "the runner include, which stays last: "
            f"{vm_network.HOST_INCLUDE}"
        )


def check_tools(paths: tuple[Path, ...] = (vm_launcher.KVM,)) -> None:
    """Refuse before changing anything when the host cannot run VMs."""
    if not paths[0].exists():
        raise InstallError("/dev/kvm is missing: enable hardware or nested virtualization.")
    for tool in (vm_launcher.QEMU, vm_launcher.QEMU_IMG):
        if not Path(tool).is_file():
            raise InstallError(f"{tool} is missing: install qemu-system-x86 and qemu-utils.")
    if not Path(SETFACL).is_file():
        raise InstallError(f"{SETFACL} is missing: install acl.")


def verify_kvm(
    gid: int,
    device: Path = vm_launcher.KVM,
    listing: Callable[[Path], list[str]] = vm_launcher.attributes,
    tags: Callable[[], str] | None = None,
) -> None:
    info = device.stat()
    if info.st_gid != gid or info.st_mode & 0o077 != 0o060:
        raise InstallError("/dev/kvm did not take the VM group's rule. Check other udev rules.")
    # An access control list would let others open the device despite its group.
    if vm_launcher.ACL in listing(device):
        raise InstallError("/dev/kvm still has an access control list. Check other udev rules.")
    # logind grants a console user access to a device that still carries the uaccess tag, for
    # example after a seat switch, so another rule must not restore it.
    current = (tags or kvm_tags)()
    if "uaccess" in current.split(":"):
        raise InstallError("Another udev rule gives /dev/kvm the uaccess tag. Remove that rule.")


def kvm_tags() -> str:
    """The udev tags /dev/kvm currently carries."""
    info = command("udevadm", "info", "--query=property", f"--name={vm_launcher.KVM}", capture=True)
    for line in info.splitlines():
        if line.startswith("CURRENT_TAGS="):
            return line.removeprefix("CURRENT_TAGS=")
    return ""


def check_direct_io(folder: Path) -> None:
    """QEMU opens VM disks with direct I/O, which some file systems such as tmpfs refuse."""
    kind = command("stat", "-f", "-c", "%T", "--", str(folder), capture=True).strip()
    # A memory-backed file system would charge the VM's disk writes to its memory cap.
    if kind in ("tmpfs", "ramfs"):
        raise InstallError(f"{folder} is on {kind}. Keep the VM image on ext4 or XFS.")
    # A fresh directory of its own, so the probe cannot overwrite an existing file.
    scratch = command(
        "mktemp", "-d", f"--tmpdir={folder}", "engsys-io.XXXXXX", sudo=True, capture=True
    ).strip()
    try:
        command(
            "dd",
            "if=/dev/zero",
            f"of={scratch}/probe",
            "bs=4096",
            "count=1",
            "oflag=direct",
            "status=none",
            sudo=True,
            quiet=True,
        )
    except subprocess.CalledProcessError:
        raise InstallError(
            f"{folder} does not support direct I/O. Keep the VM image on ext4 or XFS."
        ) from None
    finally:
        command("rm", "-rf", "--", scratch, sudo=True)


def check_kvm_owner(group: str, device: Path = vm_launcher.KVM) -> None:
    """Refuse to take /dev/kvm from a group other than Ubuntu's default or the VM group."""
    try:
        current = grp.getgrgid(device.stat().st_gid).gr_name
    except KeyError:
        current = ""
    if current not in ("kvm", group):
        raise InstallError(
            f"/dev/kvm belongs to {current or 'an unknown group'}. Remove the rule that sets it "
            f"before giving /dev/kvm to {group}."
        )


def check_identities(uid_base: int, group: str) -> list[int]:
    """Check the group and slot accounts before changing anything. Return the slots to create."""
    try:
        entry = grp.getgrnam(group)
    except KeyError:
        entry = None
    names = {vm_launcher.account(slot) for slot in range(vm_network.MAX_SLOTS)}
    if entry is not None:
        # Accept an existing group only if this installer made it: a slot account uses it.
        everyone = pwd.getpwall()
        if not any(item.pw_name in names and item.pw_gid == entry.gr_gid for item in everyone):
            raise InstallError(
                f"The group {group} already exists. Name a new group for ENGSYS_VM_GROUP; "
                f"the installer creates it."
            )
        aliases = [
            item.gr_name
            for item in grp.getgrall()
            if item.gr_gid == entry.gr_gid and item.gr_name != group
        ]
        if aliases:
            raise InstallError(f"The GID of {group} is shared with {', '.join(aliases)}.")
        primary = {item.pw_name for item in everyone if item.pw_gid == entry.gr_gid}
        strangers = (set(entry.gr_mem) | primary) - names
        if strangers:
            raise InstallError(
                f"Only VM slot accounts may belong to {group}: {', '.join(sorted(strangers))}."
            )
    missing = []
    for slot in range(vm_network.MAX_SLOTS):
        uid, name = uid_base + slot, vm_launcher.account(slot)
        try:
            account = pwd.getpwnam(name)
        except KeyError:
            try:
                taken = pwd.getpwuid(uid).pw_name
            except KeyError:
                missing.append(slot)
                continue
            raise InstallError(f"UID {uid} belongs to {taken}, not {name}.") from None
        if (
            entry is None
            or (account.pw_uid, account.pw_gid, account.pw_shell)
            != (uid, entry.gr_gid, "/usr/sbin/nologin")
            or set(os.getgrouplist(name, entry.gr_gid)) != {entry.gr_gid}
        ):
            raise InstallError(
                f"The account {name} does not match its VM slot identity. ENGSYS_VM_UID_BASE "
                f"and ENGSYS_VM_GROUP are fixed once the slot accounts exist."
            )
    return missing


def create_identities(uid_base: int, group: str, missing: list[int]) -> int:
    try:
        gid = grp.getgrnam(group).gr_gid
    except KeyError:
        command("groupadd", "--system", group, sudo=True)
        gid = grp.getgrnam(group).gr_gid
    for slot in missing:
        command(
            "useradd",
            "--system",
            "--uid",
            str(uid_base + slot),
            "--gid",
            group,
            "--home-dir",
            "/nonexistent",
            "--no-create-home",
            "--shell",
            "/usr/sbin/nologin",
            vm_launcher.account(slot),
            sudo=True,
        )
    return gid


def disable() -> None:
    """Stop the controller, which stops every VM, then remove the network and its rules."""
    # Stop the controller and check that every VM stopped before the network goes away.
    # On a host where the units were never installed, there is nothing to stop.
    if (SYSTEMD / CONTROLLER_UNIT).exists():
        command("systemctl", "disable", "--now", CONTROLLER_UNIT, sudo=True)
    else:
        if controller_active():
            # The unit file is gone but the controller still runs: stop it anyway.
            command("systemctl", "stop", CONTROLLER_UNIT, sudo=True)
        # Remove any boot link left behind, so restoring the file cannot start the pool.
        command("rm", "-f", "--", str(SYSTEMD / WANTS / CONTROLLER_UNIT), sudo=True)
    require_slots_stopped()
    if (SYSTEMD / NETWORK_UNIT).exists():
        command("systemctl", "disable", "--now", NETWORK_UNIT, sudo=True)
    else:
        command("rm", "-f", "--", str(SYSTEMD / WANTS / NETWORK_UNIT), sudo=True)
    # Unload again directly: the unit may already be stopped with the network left behind.
    # This refuses while a VM's tap remains, so the installer cannot report a false success.
    if PROGRAM.exists():
        command("python3", "-I", str(PROGRAM), "network", "unload", sudo=True)


def install(
    values: dict[str, str],
    *,
    apply: bool,
    source: Path,
    restart: bool = False,
    now: bool = False,
) -> None:
    if not enabled(values):
        print(f"ENGSYS_VM_ENABLED=false: stop and disable {CONTROLLER_UNIT} and {NETWORK_UNIT}.")
        if apply:
            print("Stopping the VM pool ends any running VM job.")
            disable()
        return
    chosen = vm_settings(values)
    exporter = Path(values.get("ENGSYS_METRICS_TEXTFILE_DIR", ""))
    if not re.fullmatch(r"/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+", str(exporter)):
        raise InstallError("Set ENGSYS_METRICS_TEXTFILE_DIR to the node exporter textfile path.")
    uid_base, group, _, image = vm_launcher.check_values(chosen)
    retention = journal_retention(values)
    print(f"{NETWORK_UNIT} and {CONTROLLER_UNIT}")
    print(f"Slot accounts {vm_launcher.account(0)}..{vm_launcher.account(15)} from UID {uid_base}")
    if not apply:
        return
    # Check everything before the first change.
    check_tools()
    check_include(root_text(NFT_CONFIG))
    check_kvm_owner(group)
    check_root(exporter, must_exist=True)
    for path in (HOME.parent, HOME, LIBRARY.parent, LIBRARY):
        check_root(path)
    check_key(chosen["ENGSYS_GITHUB_APP_KEY_FILE"])
    check_host(chosen)
    missing = check_identities(uid_base, group)
    active = controller_active()
    previous = installed_settings()
    changed = restart_keys_changed(previous, chosen)
    # New code can generate different rules for the same settings.
    if installed_rules() != vm_network.rules(vm_network.parse(chosen)):
        changed.append("the VM network rules")
    # A reload keeps the running code and unit, so a change to either waits for a restart.
    # The files on disk then always match a running controller.
    # Build the program once, so the bundle checked is the bundle published.
    bundle = zipapp(source)
    if installed_digest(PROGRAM) != hashlib.sha256(bundle).hexdigest():
        changed.append("the VM program")
    for name, text in (
        (NETWORK_UNIT, network_unit()),
        (CONTROLLER_UNIT, controller_unit(exporter)),
    ):
        if installed_text(SYSTEMD / name) != text:
            changed.append(name)
    if active and changed and not restart:
        raise InstallError(
            f"Changing {', '.join(changed)} needs a restart. Rerun with --restart, which waits "
            f"for running VM jobs to finish."
        )
    gid = create_identities(uid_base, group, missing)
    directory(HOME, mode="0700")
    directory(LIBRARY.parent)
    directory(LIBRARY)
    # Set the owner and mode only on a directory this installer creates.
    if not image.parent.exists():
        directory(image.parent, group=group, mode="0750")
    # QEMU also opens the backing image with direct I/O, wherever a symlink leads.
    for place in dict.fromkeys((image.parent, image.resolve().parent)):
        # Probe as root only where no other account can swap the probe's path.
        check_root(place, must_exist=True)
        check_direct_io(place)
    with TemporaryDirectory(prefix="engsys-vm-") as folder:
        stage = Path(folder)
        staged = {
            "settings.env": render(chosen),
            "kvm.rules": udev_rule(group),
            NETWORK_UNIT: network_unit(),
            CONTROLLER_UNIT: controller_unit(exporter),
        }
        for name, text in staged.items():
            (stage / name).write_text(text, encoding="utf-8")
        (stage / "engsys-vm.pyz").write_bytes(bundle)
        if active and restart:
            if not now:
                # Let running jobs finish first. Running VMs keep the lifetime they started
                # with, so allow the longest one and a margin.
                lifetimes = [vm_controller.parse(chosen).lifetime_sec, *slot_lifetimes()]
                polls = [vm_controller.parse(chosen).poll_sec]
                with suppress(ValueError):
                    lifetimes.append(vm_controller.parse(previous).lifetime_sec)
                    polls.append(vm_controller.parse(previous).poll_sec)
                # A pass can take a whole poll interval to see the request, and another to end.
                drain(
                    max(lifetimes) + 10 * DRAIN_POLL_SEC,
                    max(DRAIN_ACK_SEC, 3 * max(polls)),
                )
            # Stop the VMs before the network or the code changes under them. Whether the stop
            # works or not, a new controller must start with the pool open.
            try:
                command("systemctl", "stop", CONTROLLER_UNIT, sudo=True)
            finally:
                end_drain()
        if restart or not active:
            # A VM can outlive a controller that failed to stop it. Never change the network
            # under one.
            require_slots_stopped()
        publish(stage / "engsys-vm.pyz", PROGRAM)
        publish(stage / "settings.env", vm_controller.SETTINGS, mode="0600")
        publish(stage / "kvm.rules", UDEV)
        command("rm", "-f", "--", str(LEGACY_UDEV), sudo=True)
        publish(stage / NETWORK_UNIT, SYSTEMD / NETWORK_UNIT)
        publish(stage / CONTROLLER_UNIT, SYSTEMD / CONTROLLER_UNIT)
        publish_journal(vm_launcher.LOG_NAMESPACE, retention, stage)
    command("udevadm", "control", "--reload", sudo=True)
    command("udevadm", "trigger", "--sysname-match=kvm", "--settle", sudo=True)
    # Without the uaccess tag nothing re-adds a console user's entry, so clear the list once.
    command(SETFACL, "--remove-all", "--", str(vm_launcher.KVM), sudo=True)
    verify_kvm(gid)
    command("systemctl", "daemon-reload", sudo=True)
    command("systemctl", "enable", "--now", NETWORK_UNIT, sudo=True)
    # Without restart-only changes, the network rules are the same and the reload keeps VMs.
    command("systemctl", "reload", NETWORK_UNIT, sudo=True)
    command("systemctl", "enable", CONTROLLER_UNIT, sudo=True)
    if not active:
        # A request an interrupted installer left behind would hold the new controller.
        end_drain()
    if active and not restart:
        command("systemctl", "reload", CONTROLLER_UNIT, sudo=True)
        print("Settings reloaded. Running VMs keep going.")
    else:
        command("systemctl", "start", CONTROLLER_UNIT, sudo=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", required=True, type=Path)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument(
        "--restart",
        action="store_true",
        help="apply every change: wait for running VM jobs to finish, then restart the pool",
    )
    parser.add_argument(
        "--now",
        action="store_true",
        help="with --restart, restart at once, ending running VM jobs",
    )
    parser.add_argument(
        "--test-image",
        type=Path,
        help="boot one VM from this image with no job, and change nothing",
    )
    args = parser.parse_args(argv)
    if args.test_image and (args.apply or args.restart):
        parser.error("--test-image applies alone")
    if args.now and not args.restart:
        parser.error("--now applies only with --restart")
    try:
        guard_operator()
        require_ubuntu("24.04", "26.04")
        if args.test_image:
            test_image(args.test_image)
            return 0
        install(
            settings(args.env_file),
            apply=args.apply,
            source=Path(__file__).resolve().parent,
            restart=args.restart,
            now=args.now,
        )
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        print(f"VM runner installer stopped: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
