"""Apply a staged engsys release to this host.

The deploy service runs this module from the release folder, as root. Each settings file in
the deploy settings folder enables one component:

- `pressure.env`: the pressure governor, which reloads or restarts without stopping work;
- `vm.env`: the VM pool. A running pool is reloaded, which keeps its VMs, unless its code,
  units or restart-only settings differ. Then it restarts after its running VM jobs finish.
  The deploy service never turns the pool off.
- `monitor.env`: the fallback monitor, on the monitoring host. Its next pass runs the new code.
- `runner-NAME.env`, one for each registered host runner listener: a listener whose files
  differ from the release's is upgraded after its running job finishes. Its registration is
  kept, and the deploy service never prepares or registers a listener.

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

from . import (
    deploy,
    install_deploy,
    install_monitor,
    install_pressure,
    install_vm,
    pressure,
    upgrade_runner,
)
from .install_common import InstallError, require_ubuntu


def apply(folder: Path, source: Path) -> None:
    """Apply each enabled component, then the deploy service. `source` is the install folder."""
    deploy_values = read_env(folder / "deploy.env")
    runners = [name for name in deploy.components(folder) if deploy.RUNNERS.fullmatch(name)]
    if runners:
        # Refuse a listener upgrade that cannot run before any component changes.
        upgrade_runner.preflight([read_env(folder / name) for name in runners])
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
        if action == "none" and install_vm.enabled(values):
            # A reload keeps running VMs. It also finishes an earlier apply that wrote the
            # settings but failed before the controller loaded them.
            action = "reload"
        print(f"VM pool: {action}.")
        if action == "disable":
            # Turning the pool off stops every VM at once. Leave that to the operator.
            raise InstallError(
                "vm.env turns the VM pool off, which ends running VM jobs. Turn it off with "
                "the VM installer by hand, or remove vm.env to leave the pool alone."
            )
        if action != "none":
            install_vm.install(values, apply=True, source=source, restart=action == "restart")
    watcher = folder / "monitor.env"
    if watcher.exists():
        values = read_env(watcher)
        print("Fallback monitor: apply.")
        install_monitor.install(
            values, Path(values.get("ENGSYS_METRICS_TEXTFILE_DIR", "")), apply=True
        )
    if runners:
        print("Runner listeners: check.")
        upgrade_runner.apply([read_env(folder / name) for name in runners])
    print("Deploy service: apply.")
    install_deploy.install(deploy_values, apply=True, root=source.parent, start=False)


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
