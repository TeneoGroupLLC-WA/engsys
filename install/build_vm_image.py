"""Build a VM runner base image from a verified cloud image and the pinned Actions runner.

Run as an ordinary operator on the VM host; the builder calls sudo for virt-customize and to
place the image. It writes a new image next to ENGSYS_VM_IMAGE, named for the build time, and
prints the settings to use it. The previous image stays in place for rollback.
"""

from __future__ import annotations

import argparse
import hashlib
import re
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from . import vm_controller, vm_launcher
from .install_common import (
    InstallError,
    command,
    download,
    guard_operator,
    require_ubuntu,
    settings,
)
from .install_runner import RUNNER_SHA256, RUNNER_VERSION

OS_RELEASE = Path("/etc/os-release")

VIRT_CUSTOMIZE = "/usr/bin/virt-customize"
BASE_GIB = vm_controller.MIN_DISK_GIB
GUEST_UNIT = "engsys-vm-guest.service"
GUEST_PROGRAM = "/usr/local/lib/engsys/vm_guest.py"
PACKAGES = (
    "build-essential",
    "ca-certificates",
    "cloud-guest-utils",
    "curl",
    "docker.io",
    "git",
    "jq",
    "python3",
    "unzip",
    "zip",
)
# Services a single-use guest must not run: remote access, its own network or resolver
# management, and background updates that would change the image's behavior mid-job.
MASKED = (
    "ssh.service",
    "ssh.socket",
    "systemd-networkd.service",
    "systemd-networkd-wait-online.service",
    "systemd-resolved.service",
    "snapd.service",
    "snapd.socket",
    "unattended-upgrades.service",
    "apt-daily.timer",
    "apt-daily-upgrade.timer",
)
PACKAGE = re.compile(r"[a-z0-9][a-z0-9+.-]{0,63}")


def guest_unit() -> str:
    return f"""[Unit]
Description=engsys single-use runner
After=local-fs.target
# Power off however the program ends, even if it is killed before its own power-off.
SuccessAction=poweroff
FailureAction=poweroff

[Service]
# exec, not oneshot: boot reaches its target while the job runs.
Type=exec
ExecStart=/usr/bin/python3 -I {GUEST_PROGRAM}
StandardOutput=journal+console
StandardError=journal+console

[Install]
WantedBy=multi-user.target
"""


def host_release(path: Path = OS_RELEASE) -> tuple[str, str]:
    """The host's Ubuntu version and codename, such as ("24.04", "noble")."""
    fields = dict(
        line.split("=", 1) for line in path.read_text("utf-8").splitlines() if "=" in line
    )
    version = fields.get("VERSION_ID", "").strip('"')
    codename = fields.get("VERSION_CODENAME", "").strip('"')
    if not version or not codename:
        raise InstallError(f"{path} does not name the host's release.")
    return version, codename


def build_settings(
    values: dict[str, str], release: tuple[str, str] | None = None
) -> tuple[str, str, tuple[str, ...], Path, str]:
    """Read the build settings: cloud image URL and digest, extra packages, target, group."""
    url = values.get("ENGSYS_VM_BUILD_CLOUD_IMAGE_URL", "")
    digest = values.get("ENGSYS_VM_BUILD_CLOUD_IMAGE_SHA256", "")
    if not url.startswith("https://"):
        raise InstallError("Set ENGSYS_VM_BUILD_CLOUD_IMAGE_URL to the cloud image's HTTPS URL.")
    # Guests run the host's Ubuntu release, so one release is patched and supported on both.
    # Ubuntu names cloud images ubuntu-<version>-... in releases and <codename>-... in dailies.
    version, codename = release or host_release()
    name = url.rsplit("/", 1)[-1]
    if not name.startswith((f"ubuntu-{version}-", f"{codename}-")):
        raise InstallError(
            f"ENGSYS_VM_BUILD_CLOUD_IMAGE_URL must be an Ubuntu {version} ({codename}) "
            "cloud image, the host's release."
        )
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise InstallError("Set ENGSYS_VM_BUILD_CLOUD_IMAGE_SHA256 to its SHA-256 digest.")
    extra = tuple(values.get("ENGSYS_VM_BUILD_PACKAGES", "").replace(",", " ").split())
    for name in extra:
        if not PACKAGE.fullmatch(name):
            raise InstallError(f"ENGSYS_VM_BUILD_PACKAGES has an invalid package name: {name}.")
    try:
        _, group, _, image = vm_launcher.check_values(values)
        # The builder runs before the image exists, so check the rest with a placeholder digest.
        vm_controller.parse(values | {"ENGSYS_VM_IMAGE_SHA256": "0" * 64})
    except ValueError as error:
        raise InstallError(str(error)) from error
    return url, digest, tuple(sorted(set(PACKAGES + extra))), image, group


def customize(stage: Path, packages: tuple[str, ...]) -> list[str]:
    """The virt-customize arguments that turn the cloud image into a runner base image."""
    runner = "/opt/actions-runner"
    return [
        VIRT_CUSTOMIZE,
        # virt-customize applies --format only to disks added after it.
        "--format",
        "qcow2",
        "--add",
        str(stage / "work.qcow2"),
        "--run-command",
        "growpart /dev/sda 1 && resize2fs /dev/sda1",
        "--update",
        "--install",
        ",".join(packages),
        "--run-command",
        "useradd --create-home --shell /bin/bash --groups docker,sudo runner",
        # Jobs get root inside the guest, as on a GitHub-hosted runner.
        "--write",
        "/etc/sudoers.d/runner:runner ALL=(ALL) NOPASSWD:ALL\n",
        "--chmod",
        "0440:/etc/sudoers.d/runner",
        "--mkdir",
        runner,
        "--upload",
        f"{stage / 'actions-runner.tar.gz'}:/tmp/actions-runner.tar.gz",
        "--run-command",
        f"tar -xzf /tmp/actions-runner.tar.gz -C {runner} && rm /tmp/actions-runner.tar.gz "
        f"&& {runner}/bin/installdependencies.sh && chown -R runner:runner {runner}",
        "--mkdir",
        str(Path(GUEST_PROGRAM).parent),
        "--upload",
        f"{stage / 'vm_guest.py'}:{GUEST_PROGRAM}",
        "--upload",
        f"{stage / GUEST_UNIT}:/etc/systemd/system/{GUEST_UNIT}",
        "--run-command",
        f"systemctl enable {GUEST_UNIT}",
        "--run-command",
        "systemctl mask " + " ".join(MASKED),
        # The guest program starts Docker after it configures the network, so Docker never
        # picks an address range that overlaps the guest's uplink.
        "--run-command",
        "systemctl disable docker.service docker.socket containerd.service",
        "--touch",
        "/etc/cloud/cloud-init.disabled",
        "--root-password",
        "disabled",
        "--run-command",
        "apt-get clean",
        "--truncate",
        "/etc/machine-id",
    ]


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def build(values: dict[str, str], *, apply: bool, source: Path, now: datetime) -> Path:
    url, digest, packages, image, group = build_settings(values)
    target = image.parent / f"base-{now.strftime('%Y%m%d%H%M')}.qcow2"
    print(f"Build {target} from {url}")
    print(f"Actions runner {RUNNER_VERSION}; packages: {', '.join(packages)}")
    if not apply:
        return target
    for tool in (VIRT_CUSTOMIZE, vm_launcher.QEMU_IMG):
        if not Path(tool).is_file():
            raise InstallError(f"{tool} is missing: install libguestfs-tools and qemu-utils.")
    # The image directory is closed to the operator, so look as root.
    try:
        command("test", "!", "-e", str(target), sudo=True)
    except subprocess.CalledProcessError:
        raise InstallError(f"{target} already exists.") from None
    with TemporaryDirectory(prefix="engsys-vm-image-") as folder:
        stage = Path(folder)
        download(url, stage / "cloud.img", digest)
        download(
            f"https://github.com/actions/runner/releases/download/v{RUNNER_VERSION}/"
            f"actions-runner-linux-x64-{RUNNER_VERSION}.tar.gz",
            stage / "actions-runner.tar.gz",
            RUNNER_SHA256,
        )
        shutil.copyfile(source / "vm_guest.py", stage / "vm_guest.py")
        (stage / GUEST_UNIT).write_text(guest_unit(), encoding="utf-8")
        work = stage / "work.qcow2"
        command(vm_launcher.QEMU_IMG, "convert", "-O", "qcow2", str(stage / "cloud.img"), str(work))
        command(vm_launcher.QEMU_IMG, "resize", "-q", str(work), f"{BASE_GIB}G")
        command(*customize(stage, packages), sudo=True)
        built = sha256(work)
        command(
            "install", "-m", "0640", "-o", "root", "-g", group, str(work), str(target), sudo=True
        )
    print("Built. To use it, set these and run the VM installer with --apply --restart:")
    print(f"ENGSYS_VM_IMAGE={target}")
    print(f"ENGSYS_VM_IMAGE_SHA256={built}")
    return target


def main(argv: list[str] | None = None, now: datetime | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", required=True, type=Path)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    try:
        guard_operator()
        require_ubuntu("24.04", "26.04")
        build(
            settings(args.env_file),
            apply=args.apply,
            source=Path(__file__).resolve().parent,
            now=now or datetime.now(UTC),
        )
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"VM image build stopped: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
