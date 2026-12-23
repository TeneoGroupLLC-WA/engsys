"""Apply a staged engsys release to this host.

The deploy service runs this module from the release folder, as root. Each settings file in
the deploy settings folder enables one component:

- `pressure.env`: the pressure governor, which restarts or reloads without stopping work;
- `vm.env`: the VM pool, changed only when its code or settings differ, and restarted only
  after its running VM jobs finish.

Last, the release reinstalls the deploy service from its own code.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

from engsys.config import read_env
from engsys.evidence import EvidenceError

from . import install_deploy, install_pressure, install_vm, pressure
from .install_common import require_ubuntu


def apply(folder: Path, source: Path) -> None:
    """Apply each enabled component, then the deploy service. `source` is the install folder."""
    deploy_values = read_env(folder / "deploy.env")
    governor = folder / "pressure.env"
    if governor.exists():
        values = read_env(governor)
        print("Pressure governor: apply.")
        install_pressure.install(
            values,
            Path(values.get("ENGSYS_METRICS_TEXTFILE_DIR", "")),
            pressure.total_memory_mib(pressure.PROC),
            apply=True,
        )
    pool = folder / "vm.env"
    if pool.exists():
        values = read_env(pool)
        action = install_vm.pending(values, source)
        print(f"VM pool: {action}.")
        if action != "none":
            install_vm.install(values, apply=True, source=source, restart=action == "restart")
    print("Deploy service: apply.")
    install_deploy.install(deploy_values, apply=True, root=source.parent)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--settings-dir", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        if os.geteuid() != 0:
            raise EvidenceError("The deploy service applies releases as root.")
        require_ubuntu("24.04", "26.04")
        apply(args.settings_dir, Path(__file__).resolve().parent)
    except (EvidenceError, OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        print(f"Release apply stopped: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
