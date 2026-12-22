"""Publish one engsys runner's local metrics through node exporter's textfile collector."""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from tempfile import NamedTemporaryFile

CGROUP = Path("/sys/fs/cgroup/system.slice")
LABELS = ("pool", "repository", "owner")
# A repository label holds owner/name: up to 39 + 1 + 100 characters.
VALUE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./-]{0,139}")
METRICS = {
    "engsys_metrics_generated_timestamp_seconds": "Unix time of the last completed snapshot.",
    "engsys_runner_service_active": "Whether systemd reports the runner service active.",
    "engsys_runner_policy_active": "Whether systemd reports the runner egress policy active.",
    "engsys_data_mount_ready": "Whether the expected writable ext4 data disk is mounted.",
    "engsys_data_free_bytes": "Available bytes on the expected data filesystem.",
    "engsys_data_reserve_bytes": "Minimum available bytes required to start a runner job.",
    "engsys_runner_memory_bytes": "Memory charged to the runner service and its jobs.",
    "engsys_runner_memory_limit_bytes": "The runner service's hard memory limit.",
    "engsys_runner_memory_peak_bytes": "Peak memory charged since the runner service started.",
    "engsys_runner_oom_kills_total": "Processes the kernel killed at the runner's memory limit.",
    "engsys_runner_info": "Installed runner version, with the value 1.",
    "engsys_runner_registered_timestamp_seconds": "Unix time the runner was registered.",
}
COUNTERS = {"engsys_runner_oom_kills_total"}


def cgroup_memory(path: Path) -> dict[str, int]:
    """Read the runner unit's cgroup memory.

    An inactive unit has no cgroup. A unit that stops during the read loses only these samples,
    so the health gauges are still published.
    """
    try:
        return read_memory(path)
    except (OSError, KeyError, ValueError):
        return {}


def read_memory(path: Path) -> dict[str, int]:
    numbers = {"engsys_runner_memory_bytes": int((path / "memory.current").read_text())}
    limit = (path / "memory.max").read_text().strip()
    if limit != "max":
        numbers["engsys_runner_memory_limit_bytes"] = int(limit)
    peak = path / "memory.peak"
    if peak.is_file():
        numbers["engsys_runner_memory_peak_bytes"] = int(peak.read_text())
    events = dict(line.split() for line in (path / "memory.events").read_text().splitlines())
    numbers["engsys_runner_oom_kills_total"] = int(events["oom_kill"])
    return numbers


def active(unit: str) -> int:
    state = subprocess.check_output(
        ("/usr/bin/systemctl", "show", "--property=ActiveState", "--value", unit),
        text=True,
    )
    return int(state.strip() == "active")


def snapshot(
    unit: str,
    mount: Path,
    uuid: str,
    reserve: int,
    *,
    labels: tuple[tuple[str, str], ...] = (),
    registered: Path | None = None,
    version: str = "",
    cgroup: Path = CGROUP,
) -> str:
    if not re.fullmatch(r"engsys-[a-z0-9][a-z0-9-]*", unit):
        raise ValueError("Expected an engsys runner unit name.")
    keys = [key for key, _ in labels]
    if (
        len(set(keys)) != len(keys)
        or not set(keys) <= set(LABELS)
        or not all(VALUE.fullmatch(value) for _, value in labels)
        or (version and not re.fullmatch(r"[0-9]+(?:\.[0-9]+){2}", version))
    ):
        raise ValueError("Expected pool, repository, or owner labels and a runner version.")
    # The collector sees read-only bind mounts under ProtectSystem=strict.
    disk = subprocess.run(
        (
            "/usr/bin/findmnt",
            "--task",
            "1",
            "--mountpoint",
            str(mount),
            "--noheadings",
            "--output",
            "UUID,FSTYPE,OPTIONS",
        ),
        check=False,
        capture_output=True,
        text=True,
    )
    fields = disk.stdout.strip().split()
    ready = (
        disk.returncode == 0
        and len(fields) == 3
        and fields[:2] == [uuid, "ext4"]
        and "rw" in fields[2].split(",")
    )
    numbers = {
        "engsys_runner_service_active": active(f"{unit}.service"),
        "engsys_runner_policy_active": active(f"{unit}-egress.service"),
        "engsys_data_mount_ready": int(ready),
        "engsys_data_reserve_bytes": reserve,
    }
    if ready:
        numbers["engsys_data_free_bytes"] = shutil.disk_usage(mount).free
    numbers.update(cgroup_memory(cgroup / f"{unit}.service"))
    if registered is not None and registered.is_file():
        numbers["engsys_runner_registered_timestamp_seconds"] = int(registered.stat().st_mtime)
    numbers["engsys_metrics_generated_timestamp_seconds"] = int(time.time())
    common = "".join(f',{key}="{value}"' for key, value in labels)
    series = {name: f'runner="{unit}"{common}' for name in numbers}
    if version:
        numbers["engsys_runner_info"] = 1
        series["engsys_runner_info"] = f'runner="{unit}"{common},version="{version}"'
    return "".join(
        f"# HELP {name} {METRICS[name]}\n"
        f"# TYPE {name} {'counter' if name in COUNTERS else 'gauge'}\n"
        f"{name}{{{series[name]}}} {value}\n"
        for name, value in numbers.items()
    )


def publish(path: Path, content: str) -> None:
    with NamedTemporaryFile(
        mode="w", encoding="utf-8", prefix=".engsys-", dir=path.parent, delete=False
    ) as temporary:
        staging = Path(temporary.name)
        try:
            temporary.write(content)
            temporary.flush()
            os.fchmod(temporary.fileno(), 0o644)
            staging.replace(path)
        finally:
            staging.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("unit")
    parser.add_argument("mount", type=Path)
    parser.add_argument("uuid")
    parser.add_argument("reserve", type=int)
    parser.add_argument("output", type=Path)
    parser.add_argument("--label", action="append", default=[], help="pool, repository, or owner")
    parser.add_argument("--registered", type=Path, help="the runner's registration marker")
    parser.add_argument("--version", default="", help="the installed runner version")
    args = parser.parse_args(argv)
    try:
        labels = tuple(tuple(item.split("=", 1)) for item in args.label)
        if any(len(pair) != 2 for pair in labels):
            raise ValueError("Write each label as name=value.")
        content = snapshot(
            args.unit,
            args.mount,
            args.uuid,
            args.reserve,
            labels=labels,
            registered=args.registered,
            version=args.version,
        )
        publish(args.output, content)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"engsys metrics: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
