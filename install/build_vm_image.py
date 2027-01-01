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

VIRT_CUSTOMIZE = "/usr/bin/virt-customize"
VIRT_CAT = "/usr/bin/virt-cat"
# The scanner that checks the finished image, and where it runs in the guest.
TRIVY_VERSION = "0.77.0"
TRIVY_SHA256 = "c9504e6ff8184b91e8e7266c84ad8538f76347f1e5488e07cb083855883cd9a6"
SCAN_DIR = "/var/tmp/engsys-scan"
# The appliance's default memory is too small for the scanner.
BUILD_MEMORY_MIB = 4096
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
    # Crash dumps: a single-use guest is thrown away, so nothing would read them, and a dump
    # can hold the job's tokens. A crash kernel also takes memory away from the job.
    "apport.service",
    "apport-autoreport.path",
    "apport-autoreport.service",
    "apport-forward.socket",
    "kdump-tools.service",
    "kdump-tools-dump.service",
    "systemd-coredump.socket",
    "whoopsie.service",
    # Services and timers that a single job never needs: they take memory and CPU from it.
    "cron.service",
    "atd.service",
    "dpkg-db-backup.timer",
    "e2scrub_all.timer",
    "e2scrub_reap.service",
    "fstrim.timer",
    "fwupd-refresh.timer",
    "iscsid.service",
    "iscsid.socket",
    "logrotate.timer",
    "man-db.timer",
    "ModemManager.service",
    "motd-news.timer",
    "multipathd.service",
    "multipathd.socket",
    "open-iscsi.service",
    "packagekit.service",
    "rsyslog.service",
    "udisks2.service",
    "update-notifier-download.timer",
    "update-notifier-motd.timer",
)
# The packages that reserve memory for a crash kernel, removed if the cloud image has them.
# The crash reporter stays installed, because the server metapackage depends on it: its
# services are masked and the core pattern below replaces its own.
CRASH_PACKAGES = ("kdump-tools", "linux-crashdump")
GRUB_BOOT = "/boot/grub"
# Make sure that no boot entry reserves memory for a crash kernel. The crash-kernel packages
# add the reservation through their own GRUB file, which purging them removes, so a
# regeneration drops it. The check reads every line of grub.cfg that is not a comment,
# continued lines included. It does not read custom.cfg or files that grub.cfg sources, which
# a cloud image does not have. If the reservation remains, the build stops: the GRUB settings
# need a manual edit.
NO_CRASH_KERNEL = f"""set -e
reserved() {{
  if [ ! -r {GRUB_BOOT}/grub.cfg ]; then echo "Cannot read the GRUB configuration." >&2; exit 2; fi
  status=0
  grep -v -E '^[[:space:]]*#' {GRUB_BOOT}/grub.cfg | grep -q 'crashkernel=' || status=$?
  [ "$status" -eq 0 ]
}}
if reserved; then update-grub; fi
if reserved; then
  echo "A boot entry still reserves memory for a crash kernel." >&2
  echo "Remove crashkernel= from the GRUB settings in the cloud image." >&2
  exit 1
fi
"""
# No process writes a core file, including the container engine, whose unit raises its limit.
NO_CORE_SYSCTL = "kernel.core_pattern=|/bin/false\nfs.suid_dumpable=0\n"
NO_CORE_LIMIT = "[Manager]\nDefaultLimitCORE=0\n"
REPORT = "/var/lib/engsys/image-report.txt"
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


def build_settings(values: dict[str, str]) -> tuple[str, str, tuple[str, ...], Path, str]:
    """Read the build settings: cloud image URL and digest, extra packages, target, group."""
    url = values.get("ENGSYS_VM_BUILD_CLOUD_IMAGE_URL", "")
    digest = values.get("ENGSYS_VM_BUILD_CLOUD_IMAGE_SHA256", "")
    if not url.startswith("https://"):
        raise InstallError("Set ENGSYS_VM_BUILD_CLOUD_IMAGE_URL to the cloud image's HTTPS URL.")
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
        "--memsize",
        str(BUILD_MEMORY_MIB),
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
        "--run-command",
        remove_bundled_npm(f"{runner}/externals/node24"),
        "--mkdir",
        str(Path(GUEST_PROGRAM).parent),
        "--upload",
        f"{stage / 'vm_guest.py'}:{GUEST_PROGRAM}",
        "--upload",
        f"{stage / GUEST_UNIT}:/etc/systemd/system/{GUEST_UNIT}",
        "--run-command",
        f"systemctl enable {GUEST_UNIT}",
        "--run-command",
        remove_packages(CRASH_PACKAGES),
        "--run-command",
        NO_CRASH_KERNEL,
        "--write",
        f"/etc/sysctl.d/99-engsys-no-core-dumps.conf:{NO_CORE_SYSCTL}",
        "--mkdir",
        "/etc/systemd/system.conf.d",
        "--write",
        f"/etc/systemd/system.conf.d/99-engsys-no-core-dumps.conf:{NO_CORE_LIMIT}",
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
        # Scan the finished image. A failure stops the build, so no image is placed.
        "--mkdir",
        SCAN_DIR,
        "--upload",
        f"{stage / 'trivy.tar.gz'}:{SCAN_DIR}/trivy.tar.gz",
        "--upload",
        f"{stage / 'vm_image_scan.py'}:{SCAN_DIR}/vm_image_scan.py",
        "--run-command",
        f"tar -xzf {SCAN_DIR}/trivy.tar.gz -C {SCAN_DIR} trivy "
        f"&& python3 -I {SCAN_DIR}/vm_image_scan.py {SCAN_DIR} && rm -rf {SCAN_DIR}",
        # Last, so it shows what the finished image starts at boot.
        "--run-command",
        report(),
    ]


def remove_bundled_npm(node: str) -> str:
    """A guest command that removes the npm in the runner's Node.js and keeps `node`.

    The runner doesn't use it, and it has known problems that we can't patch.
    """
    return (
        f"rm -rf {node}/lib/node_modules/npm {node}/lib/node_modules/corepack "
        f"{node}/bin/npm {node}/bin/npx {node}/bin/corepack && test -x {node}/bin/node"
    )


def remove_packages(names: tuple[str, ...]) -> str:
    """A guest command that purges those of the packages that are installed, and no others.

    dpkg refuses to remove a package that another one needs, so the build stops instead of
    removing more than the list. A failed package query stops it too.
    """
    return f"""set -e
installed=
for name in {" ".join(names)}; do
  status=0
  state=$(dpkg-query -W -f='${{db:Status-Status}}' "$name") || status=$?
  if [ "$status" -eq 0 ]; then
    if [ "$state" = installed ]; then installed="$installed $name"; fi
  elif [ "$status" -ne 1 ]; then
    echo "Cannot query the package $name." >&2
    exit "$status"
  fi
done
if [ -n "$installed" ]; then dpkg --purge $installed; fi
"""


REPORT_UNITS = "Enabled unit files:"
REPORT_KERNEL = "Boot entries in grub.cfg and their kernel lines:"


def report() -> str:
    """A guest command that records the unit files the image enables and its kernel lines.

    It stops on any error, and on a list that lacks the guest's own unit.
    """
    folder = Path(REPORT).parent
    return f"""set -e
mkdir -p {folder}
scratch=$(mktemp -d)
systemctl list-unit-files --state=enabled --no-legend --no-pager > "$scratch/units"
grep -q '^{GUEST_UNIT.replace(".", "[.]")}[[:space:]]' "$scratch/units"
grep -E '^[[:space:]]*(menuentry|submenu|linux)[[:space:]]' {GRUB_BOOT}/grub.cfg > "$scratch/kernel"
{{
  echo '{REPORT_UNITS}'
  awk '{{print "  " $1}}' "$scratch/units"
  echo '{REPORT_KERNEL}'
  sed 's/^[[:space:]]*/  /' "$scratch/kernel"
}} > {REPORT}
rm -r "$scratch"
"""


def checked_report(text: str) -> str:
    """The report as virt-cat read it, if it has both sections and lists the guest's unit."""
    units, _, kernel = text.partition(f"{REPORT_KERNEL}\n")
    complete = units.startswith(f"{REPORT_UNITS}\n") and f"  {GUEST_UNIT}\n" in units
    if not complete or not any(line.lstrip().startswith("linux ") for line in kernel.splitlines()):
        raise InstallError(f"The image report in {REPORT} is incomplete.")
    return text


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
    for tool in (VIRT_CUSTOMIZE, VIRT_CAT, vm_launcher.QEMU_IMG):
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
        download(
            f"https://get.trivy.dev/trivy?type=tar.gz&version={TRIVY_VERSION}&os=linux&arch=amd64",
            stage / "trivy.tar.gz",
            TRIVY_SHA256,
        )
        shutil.copyfile(source / "vm_image_scan.py", stage / "vm_image_scan.py")
        shutil.copyfile(source / "vm_guest.py", stage / "vm_guest.py")
        (stage / GUEST_UNIT).write_text(guest_unit(), encoding="utf-8")
        work = stage / "work.qcow2"
        command(vm_launcher.QEMU_IMG, "convert", "-O", "qcow2", str(stage / "cloud.img"), str(work))
        command(vm_launcher.QEMU_IMG, "resize", "-q", str(work), f"{BASE_GIB}G")
        command(*customize(stage, packages), sudo=True)
        built = sha256(work)
        print(
            checked_report(command(VIRT_CAT, "-a", str(work), REPORT, sudo=True, capture=True)),
            end="",
        )
        # Another build may have taken the name since the check above. Copy beside the
        # target, then link: a link never replaces a file, and the name never holds part
        # of an image.
        part = f"{target}.{stage.name}.part"
        try:
            command("install", "-m", "0640", "-o", "root", "-g", group, str(work), part, sudo=True)
            try:
                command("ln", "-T", part, str(target), sudo=True)
            except subprocess.CalledProcessError:
                raise InstallError(
                    f"Cannot place the image at {target}. If another build took that name, "
                    "run the build again in a minute."
                ) from None
        finally:
            command("rm", "-f", part, sudo=True)
    print("Built. To use it, set these and run the VM installer with --apply:")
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
