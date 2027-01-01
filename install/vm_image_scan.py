"""Scan the finished VM image for known problems. The image builder runs this in the guest.

It takes the folder that holds the scanner, and scans the whole guest file system. It exits 0
only if the scanner ran with current vulnerability data, listed the operating system's
packages, and found no high or critical problem that has a fix.
"""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

MAX_DATA_AGE = timedelta(days=7)


def scan_command(folder: Path, root: str) -> list[str]:
    return [
        str(folder / "trivy"),
        "rootfs",
        # No settings or ignore file from the image or the current folder changes the result.
        "--config",
        "",
        "--ignorefile",
        "",
        "--cache-dir",
        str(folder / "cache"),
        "--scanners",
        "vuln",
        "--severity",
        "HIGH,CRITICAL",
        "--ignore-unfixed",
        "--list-all-pkgs",
        "--disable-telemetry",
        "--skip-version-check",
        "--no-progress",
        "--timeout",
        "30m",
        "--skip-dirs",
        str(folder),
        "--format",
        "json",
        "--output",
        str(folder / "report.json"),
        root,
    ]


def findings(report: dict[str, Any]) -> list[str]:
    """One line for each problem in the report, which must list the system's packages."""
    results = report["Results"]
    if not any(r.get("Class") == "os-pkgs" and r.get("Packages") for r in results):
        raise ValueError("The scan listed no operating system packages.")
    return [
        f"{v['Severity']} {v['VulnerabilityID']} {v['PkgName']} {v['InstalledVersion']}, "
        f"fixed in {v['FixedVersion']}: {v.get('PkgPath') or r['Target']}"
        for r in results
        for v in r.get("Vulnerabilities", [])
    ]


def checked_data(metadata: dict[str, Any], now: datetime) -> None:
    updated = datetime.fromisoformat(metadata["UpdatedAt"])
    if now - updated > MAX_DATA_AGE:
        raise ValueError(f"The vulnerability data is from {updated:%Y-%m-%d}, which is too old.")


def main(argv: list[str], now: datetime | None = None, root: str = "/") -> int:
    folder = Path(argv[0])
    try:
        # An empty cache, so the scanner downloads the newest data.
        subprocess.run(scan_command(folder, root), check=True)
        metadata = (folder / "cache" / "db" / "metadata.json").read_text(encoding="utf-8")
        checked_data(json.loads(metadata), now or datetime.now(UTC))
        found = findings(json.loads((folder / "report.json").read_text(encoding="utf-8")))
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        print(f"Image scan failed: {error!r}", file=sys.stderr)
        return 1
    if found:
        print("\n".join(found), file=sys.stderr)
        print(f"Image scan found problems that have a fix: {len(found)}.", file=sys.stderr)
        return 1
    print("Image scan found no high or critical problem that has a fix.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
