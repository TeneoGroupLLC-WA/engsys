"""Install the host pressure governor, or apply changed governor settings."""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from . import pressure
from .install_common import (
    InstallError,
    command,
    guard_operator,
    journal_retention,
    require_ubuntu,
    settings,
)
from .install_job_slots import publish, publish_journal
from .install_runner import SYSTEMD, check_root, directory, root_text

HOME = pressure.SETTINGS.parent
PROGRAM = HOME / "pressure.py"
RESTART_OWED = HOME / "restart-owed"
SERVICE = "engsys-pressure.service"
KEYS = re.compile(r"ENGSYS_(?:PRESSURE_[A-Z0-9_]+|VM_MAX|VM_MEMORY_MIB|VM_HOST_RESERVE_MIB)")


NAMESPACE = "engsys-pressure"


def governor_settings(values: dict[str, str], total_mib: int) -> tuple[str, pressure.Settings]:
    """Keep only the governor's keys and validate them against this host's memory."""
    chosen = {key: value for key, value in values.items() if KEYS.fullmatch(key)}
    try:
        parsed = pressure.parse(chosen, total_mib)
    except pressure.SettingsError as error:
        raise InstallError(str(error)) from error
    return "".join(f"{key}={chosen[key]}\n" for key in sorted(chosen)), parsed


def unit(exporter: Path) -> str:
    output = exporter / "engsys-pressure.prom"
    return f"""[Unit]
Description=engsys host pressure governor

[Service]
Type=exec
ExecStart=/usr/bin/python3 -I {PROGRAM} --settings {pressure.SETTINGS} {output}
ExecReload=/bin/kill -HUP $MAINPID
Restart=always
RestartSec=5s
StateDirectory=engsys-pressure
StateDirectoryMode=0700
RuntimeDirectory=engsys-pressure
RuntimeDirectoryMode=0755
RuntimeDirectoryPreserve=restart
UMask=0022
NoNewPrivileges=yes
CapabilityBoundingSet=
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
PrivateNetwork=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
RestrictAddressFamilies=AF_UNIX
RestrictNamespaces=yes
SystemCallArchitectures=native
ReadWritePaths={exporter}
LogNamespace={NAMESPACE}

[Install]
WantedBy=multi-user.target
"""


def install(values: dict[str, str], exporter: Path, total_mib: int, *, apply: bool) -> None:
    if not re.fullmatch(r"/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+", str(exporter)):
        raise InstallError("Set ENGSYS_METRICS_TEXTFILE_DIR to the node exporter textfile path.")
    if exporter.resolve() != exporter:
        raise InstallError("The textfile directory must use its canonical path.")
    content, parsed = governor_settings(values, total_mib)
    retention = journal_retention(values)
    pools = ", ".join(f"{name} (maximum {rules.maximum})" for name, rules in parsed.pools.items())
    print(f"{SERVICE} governs: {pools}")
    if not apply:
        return
    check_root(exporter, must_exist=True)
    for path in (HOME.parent, HOME):
        check_root(path)
    directory(HOME)
    program = Path(pressure.__file__).resolve()
    installed = SYSTEMD / SERVICE
    current = (
        PROGRAM.is_file()
        and installed.is_file()
        and root_text(PROGRAM) == program.read_text(encoding="utf-8")
        and root_text(installed) == unit(exporter)
    )
    active = (
        command("systemctl", "show", "-p", "ActiveState", "--value", SERVICE, capture=True).strip()
        == "active"
    )
    # Mark a restart as owed before any code or unit changes, and clear it only after the
    # restart, so an interrupted apply cannot leave old code running under matching files.
    owed = not current or not active or RESTART_OWED.exists()
    if owed:
        command("touch", "--", str(RESTART_OWED), sudo=True)
    with TemporaryDirectory(prefix="engsys-pressure-") as folder:
        stage = Path(folder)
        staged = {"settings.env": content, SERVICE: unit(exporter)}
        for name, text in staged.items():
            (stage / name).write_text(text, encoding="utf-8")
        publish(program, PROGRAM)
        publish(stage / "settings.env", pressure.SETTINGS)
        publish(stage / SERVICE, SYSTEMD / SERVICE)
        publish_journal(NAMESPACE, retention, stage)
    command("systemctl", "daemon-reload", sudo=True)
    command("systemctl", "enable", SERVICE, sudo=True)
    # A settings-only change keeps the running governor. Its state survives a restart too.
    command("systemctl", "restart" if owed else "reload", SERVICE, sudo=True)
    if owed:
        command("rm", "-f", "--", str(RESTART_OWED), sudo=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", required=True, type=Path)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    try:
        guard_operator()
        require_ubuntu("24.04", "26.04")
        values = settings(args.env_file)
        exporter = Path(values.get("ENGSYS_METRICS_TEXTFILE_DIR", ""))
        install(values, exporter, pressure.total_memory_mib(pressure.PROC), apply=args.apply)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"Pressure governor installer stopped: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
