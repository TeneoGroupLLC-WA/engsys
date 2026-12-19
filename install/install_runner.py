#!/usr/bin/env python3
"""Install one repo-scoped Actions runner inside the isolated pilot guest."""

from __future__ import annotations

import argparse
import getpass
import platform
import re
import stat
import subprocess
import sys
import tarfile
from pathlib import Path
from tempfile import TemporaryDirectory

from engsys.config import validate_label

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

RUNNER_VERSION = "2.339.1"
RUNNER_SHA256 = "54f810059f43463d2caf9d57fec2fc04fab8f57fd207c6d77be57ff7f07ba11f"
GITLEAKS_VERSION = "8.30.1"
GITLEAKS_SHA256 = "551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb"
GUEST_MARKER = Path("/etc/engsys/pilot-guest")
EXTRACT = "import sys,tarfile; tarfile.open(sys.argv[1]).extractall(sys.argv[2],filter='data')"
REGISTER = """import os, sys
os.chdir(sys.argv[1])
os.environ['ACTIONS_RUNNER_INPUT_TOKEN'] = sys.stdin.read().strip()
os.execv('./config.sh', ['./config.sh', '--unattended', '--disableupdate', *sys.argv[2:]])
"""


def require_guest(name: str, marker: Path = GUEST_MARKER) -> None:
    try:
        info = marker.lstat()
    except FileNotFoundError as error:
        raise InstallError(
            "Connect to the isolated pilot guest before installing the runner."
        ) from error
    if (
        info.st_uid != 0
        or info.st_mode & 0o022
        or not stat.S_ISREG(info.st_mode)
        or marker.read_text(encoding="utf-8").strip() != name
    ):
        raise InstallError("The root-owned guest marker does not match the configured VM.")


def runner_service(user: str, group: str, home: Path, days: int, size: int) -> str:
    # The runner interprets LOGSIZE in MiB. Round up and retain by age.
    mib = (size + (1 << 20) - 1) >> 20
    return f"""[Unit]
Description=Isolated engsys GitHub Actions runner
After=network-online.target
Wants=network-online.target
ConditionPathExists={GUEST_MARKER}

[Service]
User={user}
Group={group}
WorkingDirectory={home}
ExecStart={home}/bin/runsvc.sh
Environment=HOME={home}/_work/_home
Environment=PATH=/usr/local/bin:/usr/bin:/bin
Environment=RUNNER_LOGSIZE={mib}
Environment=WORKER_LOGSIZE={mib}
Environment=RUNNER_LOGRETENTION={days}
Environment=WORKER_LOGRETENTION={days}
LogNamespace=engsys
NoNewPrivileges=true
PrivateTmp=true
PrivateDevices=true
ProtectHome=true
ProtectSystem=strict
ReadWritePaths={home}/_work {home}/_diag
UMask=0077
Restart=on-failure
RestartSec=10s
KillMode=mixed
TimeoutStopSec=90s

[Install]
WantedBy=multi-user.target
"""


def install(
    staging: Path,
    name: str,
    user: str,
    group: str,
    home: Path,
    repository: str,
    label: str,
    days: int,
    size: int,
    backups: int,
) -> None:
    if home.exists():
        raise InstallError(f"{home} already exists. Inspect the previous install before retrying.")
    command("sudo", "-v")
    command("apt-get", "update", sudo=True)
    command(
        "apt-get",
        "install",
        "-y",
        "ca-certificates",
        "git",
        "libicu74",
        "libssl3t64",
        "libkrb5-3",
        "zlib1g",
        sudo=True,
    )
    runner = staging / "actions-runner.tar.gz"
    scanner = staging / "gitleaks.tar.gz"
    download(
        f"https://github.com/actions/runner/releases/download/v{RUNNER_VERSION}/"
        f"actions-runner-linux-x64-{RUNNER_VERSION}.tar.gz",
        runner,
        RUNNER_SHA256,
    )
    download(
        f"https://github.com/gitleaks/gitleaks/releases/download/v{GITLEAKS_VERSION}/"
        f"gitleaks_{GITLEAKS_VERSION}_linux_x64.tar.gz",
        scanner,
        GITLEAKS_SHA256,
    )
    with tarfile.open(scanner) as archive:
        matches = [
            item for item in archive if item.name.removeprefix("./") == "gitleaks" and item.isfile()
        ]
        if len(matches) != 1:
            raise InstallError("Expected one regular Gitleaks binary in the verified release.")
        stream = archive.extractfile(matches[0])
        if stream is None:
            raise InstallError("Could not read the Gitleaks binary.")
        with stream:
            (staging / "gitleaks").write_bytes(stream.read())
    command(
        "install",
        "-m",
        "0755",
        str(staging / "gitleaks"),
        "/usr/local/bin/gitleaks",
        sudo=True,
    )
    if command("/usr/local/bin/gitleaks", "version", capture=True).strip() != GITLEAKS_VERSION:
        raise InstallError("Gitleaks did not report the expected release version.")

    token = getpass.getpass("Short-lived GitHub repository runner registration token: ").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{12,512}", token):
        raise InstallError("The runner registration token format is invalid.")
    initialize_account(user, group, home)
    command("install", "-d", "-m", "0750", "-o", user, "-g", group, str(home), sudo=True)
    # Only the verified public runner archive is exposed to the unprivileged account.
    staging.chmod(0o711)
    runner.chmod(0o644)
    command(
        "sudo",
        "-u",
        user,
        "-H",
        "--",
        "/usr/bin/python3",
        "-c",
        EXTRACT,
        str(runner),
        str(home),
    )
    command(
        "sudo",
        "-u",
        user,
        "-H",
        "--",
        "/usr/bin/python3",
        "-c",
        REGISTER,
        str(home),
        "--url",
        f"https://github.com/{repository}",
        "--name",
        name,
        "--no-default-labels",
        "--labels",
        label,
        "--work",
        "_work",
        stdin=token,
    )
    del token
    command("chown", "-R", "--no-dereference", f"root:{group}", str(home), sudo=True)
    command("chmod", "-R", "g=rX,o=", str(home), sudo=True)
    command(
        "install",
        "-d",
        "-m",
        "0700",
        "-o",
        user,
        "-g",
        group,
        str(home / "_work"),
        str(home / "_work" / "_home"),
        str(home / "_diag"),
        sudo=True,
    )
    command("chown", "-R", "--no-dereference", f"{user}:{group}", str(home / "_diag"), sudo=True)

    service = staging / "engsys-runner.service"
    service.write_text(runner_service(user, group, home, days, size), encoding="utf-8")
    journal = staging / "retention.conf"
    limit = size * (backups + 1)
    journal.write_text(
        f"[Journal]\nSystemMaxUse={limit}\nRuntimeMaxUse={limit}\nMaxRetentionSec={days}day\n",
        encoding="utf-8",
    )
    directory = "/etc/systemd/journald@engsys.conf.d"
    command("install", "-d", "-m", "0755", directory, sudo=True)
    command("install", "-m", "0644", str(journal), directory + "/retention.conf", sudo=True)
    command(
        "install",
        "-m",
        "0644",
        str(service),
        "/etc/systemd/system/engsys-runner.service",
        sudo=True,
    )
    command("systemctl", "daemon-reload", sudo=True)
    command("systemctl", "enable", "--now", "engsys-runner.service", sudo=True)
    command("systemctl", "is-active", "engsys-runner.service", sudo=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path, required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    try:
        guard_operator()
        values = settings(args.env_file)
        account = r"[a-z_][a-z0-9_-]{0,30}"
        vm = setting(values, "ENGSYS_GUEST_NAME", GUEST_NAME)
        require_guest(vm)
        require_ubuntu("24.04")
        if platform.machine() != "x86_64":
            raise InstallError("The pinned pilot runner and scanner are Linux x86-64 builds.")
        user = setting(values, "ENGSYS_RUNNER_USER", account)
        group = setting(values, "ENGSYS_RUNNER_GROUP", account)
        home = Path(setting(values, "ENGSYS_GUEST_RUNNER_HOME", r"/var/lib/[a-zA-Z0-9_/-]+"))
        if home != home.resolve() or user == "root" or group == "root":
            raise InstallError("Use a canonical dedicated home and a non-root service identity.")
        repository = setting(values, "ENGSYS_GITHUB_REPOSITORY", r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
        label = setting(values, "ENGSYS_RUNNER_LABEL", r"[a-zA-Z0-9][a-zA-Z0-9_-]+")
        name = setting(values, "ENGSYS_RUNNER_NAME", r"[a-zA-Z0-9][a-zA-Z0-9_-]+")
        days = int(setting(values, "ENGSYS_LOG_RETENTION_DAYS", r"[1-9][0-9]{0,2}"))
        size = int(setting(values, "ENGSYS_LOG_MAX_BYTES", r"[1-9][0-9]{0,9}"))
        backups = int(setting(values, "ENGSYS_LOG_BACKUP_COUNT", r"[1-9][0-9]?"))
        validate_label(label)
        print(
            f"Pilot guest {vm}: runner {name}, repository {repository}, label {label}, home {home}."
        )
        if args.apply:
            if not sys.stdin.isatty():
                raise InstallError("Use an interactive guest login for the registration prompt.")
            with TemporaryDirectory(prefix="engsys-guest-install-") as directory:
                install(
                    Path(directory),
                    name,
                    user,
                    group,
                    home,
                    repository,
                    label,
                    days,
                    size,
                    backups,
                )
        return 0
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"Runner installer stopped: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
