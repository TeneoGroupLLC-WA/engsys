"""Install or tune the host-wide queue for engsys runner jobs."""

from __future__ import annotations

import argparse
import json
import re
import stat
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from . import job_slots, runtime
from .install_common import (
    InstallError,
    command,
    guard_operator,
    journal_config,
    journal_retention,
    require_ubuntu,
    settings,
)
from .install_runner import CONTROL, SYSTEMD, check_root, directory, put, root_text

LIMIT = job_slots.LIMIT
SOCKET = "engsys-job-slots.socket"
SERVICE = "engsys-job-slots@.service"
NAMESPACE = "engsys-job-slots"


def installed_runners() -> dict[Path, runtime.Runtime]:
    check_root(CONTROL.parent)
    check_root(CONTROL)
    if not CONTROL.is_dir():
        return {}
    manifests = command(
        "find",
        str(CONTROL),
        "-mindepth",
        "2",
        "-maxdepth",
        "2",
        "-name",
        "runtime.json",
        "-print",
        sudo=True,
        capture=True,
    )
    runners = {}
    for name in manifests.splitlines():
        path = Path(name)
        check_root(path.parent, must_exist=True)
        raw_mode, owner = command(
            "stat", "-c", "%f %u", "--", name, sudo=True, capture=True
        ).split()
        mode = int(raw_mode, 16)
        if owner != "0" or not stat.S_ISREG(mode) or mode & 0o022:
            raise InstallError(f"Expected a root-owned runner manifest: {path}.")
        spec = runtime.Runtime(**json.loads(command("cat", name, sudo=True, capture=True)))
        if not re.fullmatch(r"engsys-[a-z0-9-]+\.service", spec.unit) or not re.fullmatch(
            r"[a-z_][a-z0-9_-]*", spec.group
        ):
            raise InstallError("An installed runner has an invalid service name or group.")
        runners[path.parent] = spec
    return runners


def require_stopped(runners: dict[Path, runtime.Runtime]) -> None:
    active = [
        spec.unit
        for spec in runners.values()
        if command(
            "systemctl", "show", "-p", "ActiveState", "--value", spec.unit, capture=True
        ).strip()
        != "inactive"
    ]
    if active:
        raise InstallError(
            "Drain and stop these listeners before installing admission files: " + ", ".join(active)
        )


def unit_files(program: Path) -> dict[str, str]:
    return {
        SOCKET: f"""[Unit]
Description=engsys host job admission socket

[Socket]
ListenStream={runtime.JOB_SOCKET}
Accept=yes
SocketMode=0666
RemoveOnStop=yes

[Install]
WantedBy=sockets.target
""",
        SERVICE: f"""[Unit]
Description=Admit an engsys job

[Service]
Type=exec
StandardInput=socket
StandardOutput=journal
StandardError=journal
LogNamespace={NAMESPACE}
ExecStart=/usr/bin/python3 -I {program}
RuntimeDirectory=engsys-job-slots
RuntimeDirectoryMode=0700
RuntimeDirectoryPreserve=yes
UMask=0077
NoNewPrivileges=yes
CapabilityBoundingSet=CAP_SYS_PTRACE CAP_DAC_READ_SEARCH
ProtectSystem=strict
ProtectHome=yes
PrivateDevices=yes
RestrictAddressFamilies=AF_UNIX
""",
    }


def publish(source: Path, target: Path, mode: str = "0644", group: str = "root") -> None:
    pending = command(
        "mktemp", "--", str(target.with_name(f".{target.name}-XXXXXX")), sudo=True, capture=True
    ).strip()
    try:
        put(source, Path(pending), mode, group)
        command("mv", "-T", "--", pending, str(target), sudo=True)
    finally:
        command("rm", "-f", "--", pending, sudo=True)


def publish_journal(namespace: str, retention: str, stage: Path) -> None:
    """Bound a journal namespace by size and age, and apply a change to a running one."""
    config = journal_config(namespace)
    check_root(config.parent.parent)
    check_root(config.parent)
    # Restarting a journal can drop lines in flight, so do nothing when the limits stand.
    if config.is_file() and root_text(config) == retention:
        return
    directory(config.parent)
    source = stage / f"{namespace}-retention.conf"
    source.write_text(retention, encoding="utf-8")
    publish(source, config)
    command("systemctl", "try-restart", f"systemd-journald@{namespace}.service", sudo=True)


def refresh_admission(stage: Path, runners: dict[Path, runtime.Runtime]) -> None:
    """Publish the admission code and units, and each runner's copy of the runtime, then
    restart the socket. Every listener must be stopped."""
    require_stopped(runners)
    directory(LIMIT.parent)
    program = LIMIT.parent / "job_slots.py"
    publish(Path(job_slots.__file__).resolve(), program)
    for name, contents in unit_files(program).items():
        source = stage / name
        source.write_text(contents, encoding="utf-8")
        publish(source, SYSTEMD / name)
    for path, spec in runners.items():
        publish(Path(runtime.__file__).resolve(), path / "runtime.py", "0640", spec.group)
    require_stopped(runners)
    command("systemctl", "daemon-reload", sudo=True)
    command("systemctl", "enable", SOCKET, sudo=True)
    command("systemctl", "restart", SOCKET, sudo=True)


def text(path: Path) -> str:
    """A world-readable installed file's text, or nothing when it is missing."""
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


def pending() -> bool:
    """Whether installed host admission runs code or units other than this release's. A host
    without admission has nothing to refresh."""
    if not LIMIT.is_file():
        return False
    program = LIMIT.parent / "job_slots.py"
    expected = {program: Path(job_slots.__file__).resolve().read_text(encoding="utf-8")}
    expected |= {SYSTEMD / name: value for name, value in unit_files(program).items()}
    return any(text(path) != value for path, value in expected.items())


def install(
    number: int, *, apply: bool, refresh: bool = False, retention: str | None = None
) -> None:
    if number < 1:
        raise InstallError("Expected a positive integer for ENGSYS_RUNNER_SLOTS.")
    check_root(LIMIT.parent.parent)
    check_root(LIMIT.parent)
    configured = LIMIT.is_file()
    redeploy = refresh or not configured
    action = "Install host-wide job admission" if redeploy else "Update the host job limit"
    print(f"{action} with {number} concurrent jobs.")
    if not apply:
        return
    with TemporaryDirectory(prefix="engsys-job-slots-") as folder:
        stage = Path(folder)
        limit = stage / "limit"
        limit.write_text(f"{number}\n", encoding="ascii")
        if redeploy:
            refresh_admission(stage, installed_runners())
        publish(limit, LIMIT)
        # Journal limits apply without a drain, so publish them on every apply.
        publish_journal(NAMESPACE, retention or journal_retention({}), stage)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", required=True, type=Path)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--refresh", action="store_true", help="replace installed admission files")
    args = parser.parse_args(argv)
    try:
        guard_operator()
        require_ubuntu("24.04", "26.04")
        values = settings(args.env_file)
        value = values.get("ENGSYS_RUNNER_SLOTS", "1")
        if not re.fullmatch(r"[1-9][0-9]*", value):
            raise InstallError("Expected a positive integer for ENGSYS_RUNNER_SLOTS.")
        install(
            int(value),
            apply=args.apply,
            refresh=args.refresh,
            retention=journal_retention(values),
        )
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        print(f"Host job slots installer stopped: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
