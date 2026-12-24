"""Install the fallback monitor on the monitoring host, or apply changed monitor settings."""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from . import monitor
from .install_common import (
    InstallError,
    command,
    guard_operator,
    journal_retention,
    require_ubuntu,
    settings,
)
from .install_job_slots import publish, publish_journal
from .install_runner import SYSTEMD, check_root, directory

HOME = monitor.SETTINGS.parent
PROGRAM = HOME / "monitor.py"
SERVICE = "engsys-monitor.service"
TIMER = "engsys-monitor.timer"
NAMESPACE = "engsys-monitor"
KEYS = re.compile(r"ENGSYS_MONITOR_[A-Z0-9_]+")


def monitor_settings(values: dict[str, str]) -> tuple[str, monitor.Settings]:
    """Keep only the monitor's keys and validate them."""
    chosen = {key: value for key, value in values.items() if KEYS.fullmatch(key)}
    try:
        parsed = monitor.parse(chosen)
    except monitor.SettingsError as error:
        raise InstallError(str(error)) from error
    return "".join(f"{key}={chosen[key]}\n" for key in sorted(chosen)), parsed


def service_unit(exporter: Path) -> str:
    output = exporter / "engsys-monitor.prom"
    return f"""[Unit]
Description=engsys fallback monitor
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/bin/python3 -I {PROGRAM} --settings {monitor.SETTINGS} {output}
TimeoutStartSec=15min
StateDirectory=engsys-monitor
StateDirectoryMode=0700
UMask=0077
NoNewPrivileges=yes
CapabilityBoundingSet=
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
RestrictNamespaces=yes
SystemCallArchitectures=native
ReadWritePaths={exporter}
# A crash dump would hold an installation token.
LimitCORE=0
LogNamespace={NAMESPACE}
"""


def timer_unit(poll_sec: int) -> str:
    return f"""[Unit]
Description=Run the engsys fallback monitor

[Timer]
OnBootSec=1min
OnUnitInactiveSec={poll_sec}s
AccuracySec=5s
Unit={SERVICE}

[Install]
WantedBy=timers.target
"""


def check_key(path: Path) -> None:
    """Check the key as every monitor pass will."""
    try:
        monitor.check_private(path)
    except monitor.SettingsError as error:
        raise InstallError(f"{error} Put it where ENGSYS_MONITOR_APP_KEY_FILE says.") from error


def install(values: dict[str, str], exporter: Path, *, apply: bool) -> None:
    if not re.fullmatch(r"/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+", str(exporter)):
        raise InstallError("Set ENGSYS_METRICS_TEXTFILE_DIR to the node exporter textfile path.")
    if exporter.resolve() != exporter:
        raise InstallError("The textfile directory must use its canonical path.")
    # Validate every input before the first change.
    content, parsed = monitor_settings(values)
    retention = journal_retention(values)
    mode = "acts" if parsed.act else "alerts only"
    pools = ", ".join(pool.name for pool in parsed.pools)
    print(f"{TIMER} runs every {parsed.poll_sec}s and {mode}; pools: {pools}.")
    if not apply:
        return
    check_root(exporter, must_exist=True)
    check_key(parsed.app_key)
    for path in (HOME.parent, HOME):
        check_root(path)
    directory(HOME)
    with TemporaryDirectory(prefix="engsys-monitor-") as folder:
        stage = Path(folder)
        staged = {
            "settings.env": content,
            SERVICE: service_unit(exporter),
            TIMER: timer_unit(parsed.poll_sec),
        }
        for name, text in staged.items():
            (stage / name).write_text(text, encoding="utf-8")
        publish_journal(NAMESPACE, retention, stage)
        publish(Path(monitor.__file__).resolve(), PROGRAM)
        # The settings name the key's path, so keep them root's alone.
        publish(stage / "settings.env", monitor.SETTINGS, "0600")
        publish(stage / SERVICE, SYSTEMD / SERVICE)
        publish(stage / TIMER, SYSTEMD / TIMER)
    command("systemctl", "daemon-reload", sudo=True)
    # Each pass starts the program afresh, so new code and settings apply at the next pass.
    command("systemctl", "enable", "--now", TIMER, sudo=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", required=True, type=Path)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    try:
        guard_operator()
        require_ubuntu("24.04", "26.04")
        values = settings(args.env_file)
        install(values, Path(values.get("ENGSYS_METRICS_TEXTFILE_DIR", "")), apply=args.apply)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"Monitor installer stopped: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
