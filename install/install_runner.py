#!/usr/bin/env python3
"""Prepare and register one repo-scoped Actions runner on Ubuntu."""

from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import os
import platform
import pwd
import re
import shutil
import socket
import stat
import subprocess
import sys
import tarfile
from dataclasses import asdict
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory

from engsys.host_config import HostSettings, host_settings

from . import firewall, runtime, units
from .install_common import (
    InstallError,
    command,
    download,
    guard_operator,
    initialize_account,
    require_ubuntu,
    settings,
)

RUNNER_VERSION = "2.339.1"
RUNNER_SHA256 = "54f810059f43463d2caf9d57fec2fc04fab8f57fd207c6d77be57ff7f07ba11f"
GITLEAKS_VERSION = "8.30.1"
GITLEAKS_SHA256 = "551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb"
CONTROL = Path("/etc/engsys/runners")
SYSTEMD = Path("/etc/systemd/system")


def check_root(path: Path, *, must_exist: bool = False) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        if must_exist:
            raise
        return
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        raise InstallError(f"Expected a root-owned directory: {path}.")


def check_storage(spec: HostSettings, data: Path) -> None:
    if spec.mount.resolve() != spec.mount:
        raise InstallError("The data mount must be a canonical path.")
    runtime.mount_check(spec.mount, spec.uuid)
    for parent in (*reversed(spec.home.parents[:2]), spec.home, CONTROL.parent, CONTROL, data):
        check_root(parent)
    if shutil.disk_usage(spec.mount).free < spec.free_bytes:
        raise InstallError("The dedicated disk is below the configured free-space reserve.")


def directory(path: Path, owner: str = "root", group: str = "root", mode: str = "0755") -> None:
    command("install", "-d", "-m", mode, "-o", owner, "-g", group, str(path), sudo=True)


def put(source: Path, path: Path, mode: str = "0644", group: str = "root") -> None:
    command("install", "-m", mode, "-o", "root", "-g", group, str(source), str(path), sudo=True)


def packages(stage: Path) -> Path:
    runner = stage / "actions-runner.tar.gz"
    scanner = stage / "gitleaks.tar.gz"
    download(
        f"https://github.com/actions/runner/releases/download/v{RUNNER_VERSION}/"
        f"actions-runner-linux-x64-{RUNNER_VERSION}.tar.gz",
        runner,
        RUNNER_SHA256,
    )
    download(
        f"https://github.com/gitleaks/gitleaks/releases/download/v{GITLEAKS_VERSION}/"
        f"gitleaks_{GITLEAKS_VERSION}_linux_x64.tar.gz",
        scanner,
        GITLEAKS_SHA256,
    )
    bundle = stage / "runner"
    bundle.mkdir()
    with tarfile.open(runner) as archive:
        archive.extractall(bundle, filter="data")
    with tarfile.open(scanner) as archive:
        matches = [
            item for item in archive if item.name.removeprefix("./") == "gitleaks" and item.isfile()
        ]
        if len(matches) != 1:
            raise InstallError("Expected one regular Gitleaks binary in the verified release.")
        stream = archive.extractfile(matches[0])
        if stream is None:
            raise InstallError("Could not read the Gitleaks binary.")
        with stream, (stage / "gitleaks").open("wb") as target:
            shutil.copyfileobj(stream, target)
    return bundle


def plan(spec: HostSettings) -> str:
    return json.dumps(asdict(spec), sort_keys=True, default=str) + "\n"


def prepare(spec: HostSettings, data: Path, stage: Path) -> None:
    if any(
        path.exists()
        for path in (
            spec.home,
            data,
            *(
                SYSTEMD / name
                for name in units.files(spec, data)
                if name.endswith((".service", ".timer"))
            ),
        )
    ):
        raise InstallError("Runner installation paths already exist. Inspect the earlier attempt.")
    command("sudo", "-v")
    bundle = packages(stage)
    check_storage(spec, data)
    directory(data.parent)
    command("mkdir", "-m", "0750", str(data), sudo=True)
    initialize_account(spec.user, spec.group, spec.home)
    command("chgrp", spec.group, str(data), sudo=True)
    account = pwd.getpwnam(spec.user)
    uid = account.pw_uid
    table = "engsys_" + hashlib.sha256(spec.owner.encode()).hexdigest()[:24]
    manifest = runtime.Runtime(
        str(spec.mount),
        spec.uuid,
        str(spec.home),
        table,
        f"{spec.unit}.service",
        spec.free_bytes,
        spec.days,
        spec.log_bytes * (spec.log_backups + 1),
        spec.user,
        spec.group,
        uid,
        account.pw_gid,
    )
    directory(spec.home, group=spec.group, mode="0750")
    command("cp", "-a", "--no-preserve=ownership", str(bundle) + "/.", str(spec.home), sudo=True)
    command("chgrp", "-Rh", spec.group, str(spec.home), sudo=True)
    command("chmod", "-R", "u=rwX,g=rX,o=", str(spec.home), sudo=True)
    for name in ("_work", "_work/_home", "_diag", "_temp", "_temp/registration"):
        directory(spec.home / name, spec.user, spec.group, "0700")
    registration = spec.home / "_temp" / "registration"
    command("cp", "-a", "--no-preserve=ownership", str(bundle) + "/.", str(registration), sudo=True)
    command("chown", "-Rh", f"{spec.user}:{spec.group}", str(registration), sudo=True)
    put(Path(runtime.__file__).resolve(), data / "runtime.py", "0640", spec.group)
    put(stage / "gitleaks", data / "gitleaks", "0750", spec.group)

    files = units.files(spec, data) | {
        "egress.nft": firewall.policy(table, uid, spec.dns, spec.denied_networks),
        "runtime.json": json.dumps(asdict(manifest)) + "\n",
    }
    journal = Path(f"/etc/systemd/journald@{spec.unit}.conf.d")
    directory(journal)
    for name, value in files.items():
        source = stage / name
        source.write_text(value, encoding="utf-8")
        if name.endswith((".service", ".timer")):
            put(source, SYSTEMD / name)
        elif name == "retention.conf":
            put(source, journal / name)
        elif name == "reserve.sh":
            put(source, data / name, "0750", spec.group)
        else:
            put(source, data / name, "0640", spec.group)
    command("systemctl", "daemon-reload", sudo=True)
    command("systemctl", "start", f"{spec.unit}-egress.service", sudo=True)
    saved_plan = stage / "plan.json"
    saved_plan.write_text(plan(spec), encoding="utf-8")
    put(saved_plan, data / "plan.json", "0640", spec.group)


def transient(
    spec: HostSettings, data: Path, action: str, *args: str, stdin: str | None = None
) -> None:
    writable = " ".join(str(spec.home / name) for name in ("_work", "_diag", "_temp"))
    command(
        "systemd-run",
        "--quiet",
        "--wait",
        "--pipe",
        "--collect",
        f"--unit={spec.unit}-{action}",
        f"--property=Requires={spec.unit}-egress.service {spec.unit}-watch.timer",
        f"--property=After={spec.unit}-egress.service {spec.unit}-watch.timer",
        f"--property=ExecStartPre=+{units.program(data, 'verify')}",
        *(f"--property={option}" for option in units.sandbox(spec, writable)),
        f"--setenv=HOME={spec.home}/_temp",
        "/usr/bin/python3",
        "-I",
        str(data / "runtime.py"),
        action,
        str(data / "runtime.json"),
        *args,
        sudo=True,
        stdin=stdin,
    )


def verify_sandbox(spec: HostSettings, data: Path) -> None:
    with (
        NamedTemporaryFile(dir=Path.home(), prefix=".engsys-probe-") as home,
        NamedTemporaryFile(dir="/tmp", prefix="engsys-probe-") as scratch,  # nosec B108
        socket.create_server(("127.0.0.1", 0)) as server,
    ):
        for item in (home, scratch):
            os.chmod(item.name, 0o644)
        transient(
            spec,
            data,
            "probe",
            str(server.getsockname()[1]),
            home.name,
            scratch.name,
            f"/proc/{os.getpid()}/cmdline",
        )


def register(spec: HostSettings, data: Path) -> None:
    check_root(data, must_exist=True)
    check_root(spec.home, must_exist=True)
    saved = command("cat", str(data / "plan.json"), sudo=True, capture=True)
    if saved != plan(spec):
        raise InstallError("The runner settings differ from the prepared installation.")
    if "registering" in command("ls", "-1A", str(data), sudo=True, capture=True).splitlines():
        raise InstallError("Registration already started. Reconcile it in GitHub before retrying.")
    registration = spec.home / "_temp" / "registration"
    for root in (registration, spec.home):
        present = command(
            "find",
            str(root),
            "-maxdepth",
            "1",
            "(",
            "-name",
            ".runner",
            "-o",
            "-name",
            ".credentials",
            "-o",
            "-name",
            ".credentials_rsaparams",
            ")",
            "-print",
            "-quit",
            sudo=True,
            capture=True,
        )
        if present:
            raise InstallError(
                "Registration already started. Reconcile it in GitHub before retrying."
            )
    verify_sandbox(spec, data)
    token = getpass.getpass("Short-lived GitHub repository runner registration token: ").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{12,512}", token):
        raise InstallError("The runner registration token format is invalid.")
    control = ("/usr/bin/python3", "-I", str(data / "runtime.py"))
    manifest = str(data / "runtime.json")
    command(*control, "mark", manifest, sudo=True)
    transient(
        spec,
        data,
        "register",
        str(registration),
        "--url",
        f"https://github.com/{spec.repository}",
        "--name",
        spec.name,
        "--no-default-labels",
        "--labels",
        spec.label,
        "--work",
        "_work",
        stdin=token,
    )
    del token
    command(
        *control,
        "seal",
        manifest,
        str(registration),
        sudo=True,
    )
    command("sudo", "-u", spec.user, "--", "rm", "-r", "--", str(registration))
    command("systemctl", "enable", "--now", f"{spec.unit}.service", sudo=True)
    command("systemctl", "is-active", f"{spec.unit}.service", sudo=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--apply", action="store_true", help="prepare the host and verify the sandbox"
    )
    mode.add_argument(
        "--register", action="store_true", help="register and start a prepared runner"
    )
    args = parser.parse_args(argv)
    try:
        guard_operator()
        require_ubuntu("24.04", "26.04")
        if platform.machine() != "x86_64":
            raise InstallError("The pinned runner and scanner require Linux x86-64.")
        spec = host_settings(settings(args.env_file))
        data = CONTROL / spec.owner
        check_storage(spec, data)
        print(f"{spec.repository} → {spec.unit}.service ({spec.user}:{spec.group})")
        print(f"Workspace: {spec.home}; label: {spec.label}; resolver: {spec.dns}")
        if args.apply:
            with TemporaryDirectory(prefix="engsys-runner-") as folder:
                prepare(spec, data, Path(folder))
            verify_sandbox(spec, data)
        elif args.register:
            if not sys.stdin.isatty():
                raise InstallError("Use an interactive operator login to register the runner.")
            command("sudo", "-v")
            register(spec, data)
        return 0
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"Runner installer stopped: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
