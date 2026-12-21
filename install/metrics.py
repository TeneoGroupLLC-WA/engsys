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

METRICS = {
    "engsys_metrics_generated_timestamp_seconds": "Unix time of the last completed snapshot.",
    "engsys_runner_service_active": "Whether systemd reports the runner service active.",
    "engsys_runner_policy_active": "Whether systemd reports the runner egress policy active.",
    "engsys_data_mount_ready": "Whether the expected writable ext4 data disk is mounted.",
    "engsys_data_free_bytes": "Available bytes on the expected data filesystem.",
    "engsys_data_reserve_bytes": "Minimum available bytes required to start a runner job.",
}


def active(unit: str) -> int:
    state = subprocess.check_output(
        ("/usr/bin/systemctl", "show", "--property=ActiveState", "--value", unit),
        text=True,
    )
    return int(state.strip() == "active")


def snapshot(unit: str, mount: Path, uuid: str, reserve: int) -> str:
    if not re.fullmatch(r"engsys-[a-z0-9][a-z0-9-]*", unit):
        raise ValueError("Expected an engsys runner unit name.")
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
    numbers["engsys_metrics_generated_timestamp_seconds"] = int(time.time())
    return "".join(
        f'# HELP {name} {METRICS[name]}\n# TYPE {name} gauge\n{name}{{runner="{unit}"}} {value}\n'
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
    args = parser.parse_args(argv)
    try:
        publish(args.output, snapshot(args.unit, args.mount, args.uuid, args.reserve))
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"engsys metrics: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
