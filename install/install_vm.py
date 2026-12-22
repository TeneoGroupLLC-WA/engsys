"""Install the single-use VM runner pool on a host, or apply changed VM settings.

Creates the VM group and the 16 slot accounts, gives the group sole access to /dev/kvm,
installs the controller, launcher, and network modules as one zipapp, and installs the VM
network and controller units. The controller starts only when ENGSYS_VM_ENABLED=true.
"""

from __future__ import annotations

import argparse
import grp
import io
import pwd
import re
import subprocess
import sys
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory

from . import vm_controller, vm_launcher, vm_network
from .install_common import InstallError, command, guard_operator, require_ubuntu, settings
from .install_job_slots import publish
from .install_runner import NFT_CONFIG, SYSTEMD, check_root, directory, root_text

HOME = vm_controller.SETTINGS.parent
LIBRARY = Path("/usr/local/lib/engsys/vm")
PROGRAM = LIBRARY / "engsys-vm.pyz"
UDEV = Path("/etc/udev/rules.d/60-engsys-vm-kvm.rules")
NETWORK_UNIT = "engsys-vm-network.service"
CONTROLLER_UNIT = "engsys-vm.service"
# Keys the VM units read. Everything else in the deployment file stays out.
KEYS = re.compile(
    r"ENGSYS_(?:VM_[A-Z0-9_]+|GITHUB_APP_ID|GITHUB_APP_KEY_FILE|PRESSURE_SAMPLE_SEC"
    r"|PRIVATE_NETWORKS)"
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


def vm_settings(values: dict[str, str]) -> str:
    """Keep only the VM keys, and check them as the controller and network will."""
    chosen = {key: value for key, value in values.items() if KEYS.fullmatch(key)}
    try:
        vm_controller.parse(chosen)
        vm_network.parse(chosen)
    except ValueError as error:
        raise InstallError(str(error)) from error
    for key in ("ENGSYS_VM_UID_BASE", "ENGSYS_VM_GROUP"):
        if key not in chosen:
            raise InstallError(f"Set {key} in the deployment configuration.")
    return "".join(f"{key}={chosen[key]}\n" for key in sorted(chosen))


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
    return f'KERNEL=="kvm", GROUP="{group}", MODE="0660"\n'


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

[Install]
WantedBy=multi-user.target
"""


def check_include(text: str) -> None:
    """Require the host firewall to include the VM rules, so a reload restores them."""
    lines = [line.strip() for line in text.splitlines()]
    if vm_network.HOST_INCLUDE not in lines:
        raise InstallError(
            f"Add this top-level line to {NFT_CONFIG}, before the runner include: "
            f"{vm_network.HOST_INCLUDE}"
        )


def check_tools(paths: tuple[Path, ...] = (vm_launcher.KVM,)) -> None:
    """Refuse before changing anything when the host cannot run VMs."""
    if not paths[0].exists():
        raise InstallError("/dev/kvm is missing: enable hardware or nested virtualization.")
    for tool in (vm_launcher.QEMU, vm_launcher.QEMU_IMG):
        if not Path(tool).is_file():
            raise InstallError(f"{tool} is missing: install qemu-system-x86 and qemu-utils.")


def verify_kvm(gid: int, device: Path = vm_launcher.KVM) -> None:
    info = device.stat()
    if info.st_gid != gid or info.st_mode & 0o077 != 0o060:
        raise InstallError("/dev/kvm did not take the VM group's rule. Check other udev rules.")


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


def ensure_group(name: str) -> int:
    try:
        return grp.getgrnam(name).gr_gid
    except KeyError:
        command("groupadd", "--system", name, sudo=True)
        return grp.getgrnam(name).gr_gid


def ensure_accounts(uid_base: int, group: str, gid: int) -> None:
    """Create each slot account, or check that an existing one matches exactly."""
    for slot in range(vm_network.MAX_SLOTS):
        uid, name = uid_base + slot, vm_launcher.account(slot)
        try:
            entry = pwd.getpwnam(name)
        except KeyError:
            entry = None
        if entry is None:
            try:
                taken = pwd.getpwuid(uid).pw_name
            except KeyError:
                taken = ""
            if taken:
                raise InstallError(f"UID {uid} belongs to {taken}, not {name}.")
            command(
                "useradd",
                "--system",
                "--uid",
                str(uid),
                "--gid",
                group,
                "--home-dir",
                "/nonexistent",
                "--no-create-home",
                "--shell",
                "/usr/sbin/nologin",
                name,
                sudo=True,
            )
            continue
        if (entry.pw_uid, entry.pw_gid, entry.pw_shell) != (uid, gid, "/usr/sbin/nologin"):
            raise InstallError(f"The account {name} does not match its VM slot identity.")


def install(values: dict[str, str], *, apply: bool, source: Path) -> None:
    content = vm_settings(values)
    exporter = Path(values.get("ENGSYS_METRICS_TEXTFILE_DIR", ""))
    if not re.fullmatch(r"/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+", str(exporter)):
        raise InstallError("Set ENGSYS_METRICS_TEXTFILE_DIR to the node exporter textfile path.")
    run = enabled(values)
    uid_base = int(values["ENGSYS_VM_UID_BASE"])
    group = values["ENGSYS_VM_GROUP"]
    image = Path(values["ENGSYS_VM_IMAGE"])
    print(
        f"{NETWORK_UNIT} and {CONTROLLER_UNIT} ({'enabled' if run else 'installed, not enabled'})"
    )
    print(f"Slot accounts {vm_launcher.account(0)}..{vm_launcher.account(15)} from UID {uid_base}")
    if not apply:
        return
    check_tools()
    check_include(root_text(NFT_CONFIG))
    check_kvm_owner(group)
    check_root(exporter, must_exist=True)
    for path in (HOME.parent, HOME, LIBRARY.parent, LIBRARY):
        check_root(path)
    gid = ensure_group(group)
    ensure_accounts(uid_base, group, gid)
    directory(HOME, mode="0700")
    directory(LIBRARY.parent)
    directory(LIBRARY)
    directory(image.parent, group=group, mode="0750")
    with TemporaryDirectory(prefix="engsys-vm-") as folder:
        stage = Path(folder)
        staged = {
            "settings.env": content,
            "kvm.rules": udev_rule(group),
            NETWORK_UNIT: network_unit(),
            CONTROLLER_UNIT: controller_unit(exporter),
        }
        for name, text in staged.items():
            (stage / name).write_text(text, encoding="utf-8")
        (stage / "engsys-vm.pyz").write_bytes(zipapp(source))
        publish(stage / "engsys-vm.pyz", PROGRAM)
        publish(stage / "settings.env", vm_controller.SETTINGS, mode="0600")
        publish(stage / "kvm.rules", UDEV)
        publish(stage / NETWORK_UNIT, SYSTEMD / NETWORK_UNIT)
        publish(stage / CONTROLLER_UNIT, SYSTEMD / CONTROLLER_UNIT)
    command("udevadm", "control", "--reload", sudo=True)
    command("udevadm", "trigger", "--sysname-match=kvm", "--settle", sudo=True)
    verify_kvm(gid)
    command("systemctl", "daemon-reload", sudo=True)
    if not run:
        print("ENGSYS_VM_ENABLED=false: stopping the VM pool, which ends any running VM job.")
        # Stop the controller first: it stops every VM, so the network can then unload.
        command("systemctl", "disable", "--now", CONTROLLER_UNIT, NETWORK_UNIT, sudo=True)
        return
    command("systemctl", "enable", "--now", NETWORK_UNIT, sudo=True)
    # Reload applies changed network settings; a restart would refuse while VMs run.
    command("systemctl", "reload", NETWORK_UNIT, sudo=True)
    command("systemctl", "enable", CONTROLLER_UNIT, sudo=True)
    state = command(
        "systemctl", "show", "-p", "ActiveState", "--value", CONTROLLER_UNIT, capture=True
    ).strip()
    if state == "active":
        command("systemctl", "reload", CONTROLLER_UNIT, sudo=True)
        # A restart tears down every VM, so leave it to the operator.
        print(
            f"Settings reloaded. To use new code or launcher settings, run "
            f"`sudo systemctl restart {CONTROLLER_UNIT}` when no VM job is running."
        )
    else:
        command("systemctl", "start", CONTROLLER_UNIT, sudo=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", required=True, type=Path)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    try:
        guard_operator()
        require_ubuntu("24.04", "26.04")
        install(settings(args.env_file), apply=args.apply, source=Path(__file__).resolve().parent)
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        print(f"VM runner installer stopped: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
