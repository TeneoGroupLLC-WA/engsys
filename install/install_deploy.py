"""Install the engsys deploy service: a root timer that deploys the protected deployment branch.

Run it once with sudo to bootstrap. The settings are root-only, so unlike the other installers
it runs as root. After that, each deployed release reinstalls the service from its own code.
"""

from __future__ import annotations

import argparse
import io
import os
import stat
import subprocess
import sys
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory

from engsys.config import read_env
from engsys.evidence import EvidenceError

from . import deploy
from .install_common import InstallError, command, journal_retention, require_ubuntu
from .install_job_slots import publish, publish_journal
from .install_runner import SYSTEMD, check_root, directory

LIBRARY = Path("/usr/local/lib/engsys/deploy")
PROGRAM = LIBRARY / "engsys-deploy.pyz"
SERVICE = "engsys-deploy.service"
TIMER = "engsys-deploy.timer"
NAMESPACE = "engsys-deploy"
# Archive path → path in a release or checkout.
MODULES = {
    "install/__init__.py": "install/__init__.py",
    "install/deploy.py": "install/deploy.py",
    "engsys/__init__.py": "src/engsys/__init__.py",
    "engsys/config.py": "src/engsys/config.py",
    "engsys/evidence.py": "src/engsys/evidence.py",
}
ENTRY = '''"""engsys deploy service."""

import sys

from install import deploy

if __name__ == "__main__":
    sys.exit(deploy.main(sys.argv[1:]))
'''


def zipapp(root: Path) -> bytes:
    """Bundle the deployer so it imports its modules under `python3 -I`."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        entries = {name: (root / path).read_bytes() for name, path in MODULES.items()}
        entries["__main__.py"] = ENTRY.encode()
        for name, content in entries.items():
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.external_attr = 0o644 << 16
            archive.writestr(info, content)
    return buffer.getvalue()


def service_unit() -> str:
    # No sandboxing beyond a private /tmp: the service installs units, udev rules and files
    # across the host as root, like the operator's installers.
    return f"""[Unit]
Description=Deploy engsys host services from the deployment branch
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/bin/python3 -I {PROGRAM}
# A VM pool restart waits for running VM jobs, up to the longest VM lifetime.
TimeoutStartSec=infinity
UMask=0077
PrivateTmp=yes
LogNamespace={NAMESPACE}
"""


def timer_unit(interval_min: int) -> str:
    return f"""[Unit]
Description=Check for engsys releases to deploy

[Timer]
OnBootSec=5min
OnUnitInactiveSec={interval_min}min
RandomizedDelaySec=30s
Unit={SERVICE}

[Install]
WantedBy=timers.target
"""


def check_key(path: Path) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError as error:
        raise InstallError(f"Put the read-only deploy key at {path}.") from error
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
        raise InstallError(f"The deploy key must be a root-owned file with mode 0600: {path}.")


def smoke_test(program: Path) -> None:
    """Run the new deployer's help under the service's interpreter and flags before it
    replaces the working one, so a broken bundle cannot strand deployment."""
    result = subprocess.run(
        ("/usr/bin/python3", "-I", str(program), "--help"),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if result.returncode != 0:
        raise InstallError(f"The new deploy program does not start: {result.stderr.strip()}")


def install(values: dict[str, str], *, apply: bool, root: Path, start: bool = True) -> None:
    """Install the deploy service. `start` starts the timer: the operator's bootstrap does.
    A deployed release only restarts a running timer, so a timer stopped for maintenance stays
    stopped."""
    # Validate every input before the first change, so a failure leaves the old service whole.
    try:
        config = deploy.parse(values)
    except deploy.DeployError as error:
        raise InstallError(str(error)) from error
    retention = journal_retention(values)
    components = [name for name in deploy.COMPONENTS if (deploy.SETTINGS_DIR / name).exists()]
    print(
        f"{TIMER} deploys {config.target} every {config.interval_min} min from "
        f"{deploy.SETTINGS_DIR}: {', '.join(components) or 'no components yet'}."
    )
    if not apply:
        return
    for path in (deploy.SETTINGS_DIR.parent, deploy.SETTINGS_DIR):
        check_root(path, must_exist=True)
    check_key(config.key_file)
    if config.exporter is not None:
        check_root(config.exporter, must_exist=True)
    for path in (LIBRARY.parent, LIBRARY):
        check_root(path)
    directory(LIBRARY.parent)
    directory(LIBRARY)
    with TemporaryDirectory(prefix="engsys-deploy-") as folder:
        stage = Path(folder)
        staged = {
            "known_hosts": deploy.GITHUB_HOST_KEY + "\n",
            SERVICE: service_unit(),
            TIMER: timer_unit(config.interval_min),
        }
        for name, text in staged.items():
            (stage / name).write_text(text, encoding="utf-8")
        (stage / "engsys-deploy.pyz").write_bytes(zipapp(root))
        smoke_test(stage / "engsys-deploy.pyz")
        # The journal step checks its folders, so run it before the program changes.
        publish_journal(NAMESPACE, retention, stage)
        publish(stage / "engsys-deploy.pyz", PROGRAM)
        publish(stage / "known_hosts", deploy.KNOWN_HOSTS)
        publish(stage / SERVICE, SYSTEMD / SERVICE)
        publish(stage / TIMER, SYSTEMD / TIMER)
    command("systemctl", "daemon-reload", sudo=True)
    command("systemctl", "enable", TIMER, sudo=True)
    command("systemctl", "start" if start else "try-restart", TIMER, sudo=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    try:
        if not sys.platform.startswith("linux") or os.geteuid() != 0:
            raise InstallError("Run with sudo: the deploy settings are root-only.")
        require_ubuntu("24.04", "26.04")
        install(
            read_env(deploy.SETTINGS),
            apply=args.apply,
            root=Path(__file__).resolve().parent.parent,
        )
    except (EvidenceError, OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"Deploy service installer stopped: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
