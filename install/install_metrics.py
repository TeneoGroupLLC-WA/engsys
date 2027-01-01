"""Install the Prometheus textfile collector for a configured host runner."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from engsys.host_config import HostSettings, host_settings

from . import metrics
from .install_common import InstallError, command, guard_operator, require_ubuntu, settings
from .install_runner import (
    CONTROL,
    RUNNER_VERSION,
    SYSTEMD,
    check_root,
    directory,
    plan,
    put,
    read_plan,
)

COLLECTORS = Path("/etc/engsys/metrics")


def units(spec: HostSettings, exporter: Path) -> dict[Path, str]:
    """The collector's systemd units for a listener, by installed path."""
    service = f"{spec.unit}-metrics"
    runtime = COLLECTORS / spec.registration_key / "metrics.py"
    registration = CONTROL / spec.registration_key
    output = exporter / f"{spec.unit}.prom"
    scope = f"owner={spec.owner}" if spec.github_group else f"repository={spec.repository}"
    exec_start = (
        f"/usr/bin/python3 -I {runtime} {spec.unit} {spec.mount} "
        f"{spec.uuid} {spec.free_bytes} {output} --label pool={spec.label} --label {scope} "
        f"--registered {registration / 'registered'} --version {RUNNER_VERSION}"
    )
    return {
        SYSTEMD / f"{service}.service": f"""[Unit]
Description=Publish engsys host metrics

[Service]
Type=oneshot
ExecStart={exec_start}
NoNewPrivileges=yes
CapabilityBoundingSet=
ProtectHome=yes
ProtectSystem=strict
PrivateTmp=yes
PrivateDevices=yes
RestrictAddressFamilies=AF_UNIX
ReadWritePaths={exporter}
TimeoutStartSec=20s
LogNamespace={spec.journal_namespace}
""",
        SYSTEMD / f"{service}.timer": f"""[Unit]
Description=Refresh engsys host metrics

[Timer]
OnActiveSec=1s
OnUnitActiveSec=30s
AccuracySec=5s
Unit={service}.service

[Install]
WantedBy=timers.target
""",
    }


def files(spec: HostSettings, exporter: Path) -> dict[Path, str]:
    """Every file the collector installs for a listener, by installed path."""
    program = COLLECTORS / spec.registration_key / "metrics.py"
    code = Path(metrics.__file__).resolve().read_text(encoding="utf-8")
    return units(spec, exporter) | {program: code}


def install(spec: HostSettings, exporter: Path, *, apply: bool) -> None:
    if not re.fullmatch(r"/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+", str(exporter)):
        raise InstallError("Set ENGSYS_METRICS_TEXTFILE_DIR to the node exporter textfile path.")
    if exporter.resolve() != exporter:
        raise InstallError("The textfile directory must use its canonical path.")
    check_root(exporter, must_exist=True)
    # Refused in the preview too, which an upgrade runs before it stops the listener.
    other = CONTROL / f"{spec.registration_key}-metrics"
    if other.exists() or other.is_symlink():
        raise InstallError(f"The metrics service name is reserved by a runner: {other}.")
    output = exporter / f"{spec.unit}.prom"
    service = f"{spec.unit}-metrics"
    print(f"{service}.timer → {output}")
    if not apply:
        return
    registration = CONTROL / spec.registration_key
    check_root(CONTROL.parent, must_exist=True)
    check_root(CONTROL, must_exist=True)
    check_root(registration, must_exist=True)
    prepared = json.loads(read_plan(registration))
    requested = json.loads(plan(spec))
    fields = ("repository", "github_group", "instance", "mount", "uuid", "free_bytes")
    if not isinstance(prepared, dict) or any(
        prepared.get(field) != requested.get(field) for field in fields
    ):
        raise InstallError(
            "The metrics settings differ from the prepared runner's scope or storage."
        )
    data = COLLECTORS / spec.registration_key
    for path in (data.parent.parent, data.parent, data):
        check_root(path)
    directory(data)
    put(Path(metrics.__file__).resolve(), data / "metrics.py")
    with TemporaryDirectory(prefix="engsys-metrics-") as folder:
        stage = Path(folder)
        for path, content in units(spec, exporter).items():
            source = stage / path.name
            source.write_text(content, encoding="utf-8")
            put(source, path)
    command("systemctl", "daemon-reload", sudo=True)
    command("systemctl", "start", f"{service}.service", sudo=True)
    command("systemctl", "enable", "--now", f"{service}.timer", sudo=True)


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
        install(host_settings(values), exporter, apply=args.apply)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"Metrics installer stopped: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
