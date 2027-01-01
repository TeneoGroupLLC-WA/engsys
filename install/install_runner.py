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

from . import firewall, loopback, runtime, units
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
BSDTAR = Path("/usr/bin/bsdtar")
NFT_CONFIG = Path("/etc/nftables.conf")
NFT_DROP_IN = "60-engsys-policy.conf"
NFT_STOP = Path("/etc/engsys/nftables-stop.nft")
LOOPBACK_DROP_IN = "60-engsys-private-loopback.conf"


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


def root_text(path: Path) -> str:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        raise InstallError(f"Expected a root-owned configuration file: {path}.")
    return command("cat", str(path), sudo=True, capture=True)


def check_firewall(*, installed: bool) -> None:
    lines = [
        line.strip()
        for line in root_text(NFT_CONFIG).splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    if lines[-1:] != [firewall.HOST_INCLUDE]:
        if firewall.HOST_INCLUDE in lines:
            raise InstallError(
                f"This line is in {NFT_CONFIG} but is not its last line. Move it to the end: "
                f"{firewall.HOST_INCLUDE}"
            )
        raise InstallError(
            f"Add this top-level line at the end of {NFT_CONFIG}: {firewall.HOST_INCLUDE}"
        )
    drop_in = SYSTEMD / "nftables.service.d"
    check_root(drop_in)
    args = {
        "ExecStart": f"{runtime.NFT} -f {NFT_CONFIG}",
        "ExecReload": f"{runtime.NFT} -f {NFT_CONFIG}",
        "ExecStop": f"{runtime.NFT} --file {NFT_STOP}",
    }
    stock_stop = f"{runtime.NFT} flush ruleset"
    show = command(
        "systemctl",
        "show",
        "nftables.service",
        "-p",
        "ExecStart",
        "-p",
        "ExecReload",
        "-p",
        "ExecStop",
        capture=True,
    )
    for key, value in args.items():
        line = next((line for line in show.splitlines() if line.startswith(key + "=")), "")
        allowed = [value, stock_stop] if key == "ExecStop" and not installed else [value]
        if line.count("argv[]=") != 1 or not any(f"argv[]={item} ;" in line for item in allowed):
            raise InstallError(f"Unexpected nftables.service {key}. Review the host firewall unit.")
    command(runtime.NFT, "--check", "--file", str(NFT_CONFIG), sudo=True)
    if installed:
        if root_text(NFT_STOP) != firewall.HOST_STOP_RULES:
            raise InstallError(f"Host firewall stop policy changed: {NFT_STOP}.")
        command(runtime.NFT, "--check", "--file", str(NFT_STOP), sudo=True)


def install_firewall_stop(stage: Path) -> None:
    drop_in = SYSTEMD / "nftables.service.d"
    directory(drop_in)
    for path, content in (
        (NFT_STOP, firewall.HOST_STOP_RULES),
        (
            drop_in / NFT_DROP_IN,
            f"[Service]\nExecStop=\nExecStop={runtime.NFT} --file {NFT_STOP}\n",
        ),
    ):
        try:
            if root_text(path) != content:
                raise InstallError(f"Unexpected content in {path}. Review the host firewall setup.")
        except FileNotFoundError:
            staged = stage / path.name
            staged.write_text(content, encoding="utf-8")
            put(staged, path)


def publish_egress(source: Path, data: Path, group: str) -> None:
    pending = data / ".egress.nft.pending"
    put(source, pending, "0640", group)
    for base in (NFT_CONFIG, NFT_STOP):
        batch = f'include "{base}"\ninclude "{pending}"\n'
        command(runtime.NFT, "--check", "--file", "-", sudo=True, stdin=batch)
    command("mv", "-T", "--", str(pending), str(data / "egress.nft"), sudo=True)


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
    fields = asdict(spec)
    if not spec.github_group:
        fields.pop("github_group")
    if not spec.instance:
        fields.pop("instance")
    fields.pop("private_loopback")
    return json.dumps(fields, sort_keys=True, default=str) + "\n"


def conflicts(spec: HostSettings, data: Path) -> tuple[Path, ...]:
    unit_paths = (
        SYSTEMD / name for name in units.files(spec, data) if name.endswith((".service", ".timer"))
    )
    drop_in = SYSTEMD / f"{spec.unit}.service.d" / LOOPBACK_DROP_IN
    return tuple(
        path
        for path in (spec.home, data, *unit_paths, drop_in)
        if path.exists() or path.is_symlink()
    )


def firewall_table(spec: HostSettings) -> str:
    return "engsys_" + hashlib.sha256(spec.registration_key.encode()).hexdigest()[:24]


def runtime_manifest(spec: HostSettings, uid: int, gid: int) -> runtime.Runtime:
    """What the listener's runtime checks read: its mount, identity, firewall table and limits."""
    return runtime.Runtime(
        str(spec.mount),
        spec.uuid,
        str(spec.home),
        firewall_table(spec),
        f"{spec.unit}.service",
        spec.free_bytes,
        spec.days,
        spec.log_bytes * (spec.log_backups + 1),
        spec.user,
        spec.group,
        uid,
        gid,
    )


def prepare(spec: HostSettings, data: Path, stage: Path) -> None:
    existing = conflicts(spec, data)
    if existing:
        raise InstallError(
            f"Runner installation paths already exist: {existing[0]}. "
            "Inspect an interrupted installation before retrying. "
            "For another listener, choose a unique ENGSYS_RUNNER_INSTANCE and service identity."
        )
    needs_bsdtar = platform.freedesktop_os_release().get("VERSION_ID") == "26.04"
    if needs_bsdtar and not os.access(BSDTAR, os.X_OK):
        raise InstallError("Install libarchive-tools before preparing the runner on Ubuntu 26.04.")
    command("sudo", "-v")
    check_firewall(installed=False)
    bundle = packages(stage)
    check_storage(spec, data)
    directory(data.parent)
    command("mkdir", "-m", "0750", str(data), sudo=True)
    initialize_account(spec.user, spec.group, spec.home)
    command("chgrp", spec.group, str(data), sudo=True)
    account = pwd.getpwnam(spec.user)
    uid = account.pw_uid
    manifest = runtime_manifest(spec, uid, account.pw_gid)
    table = manifest.table
    # Keep the whole tree unreachable by the runner UID during privileged writes.
    directory(spec.home, group=spec.group, mode="0700")
    entries = sorted(bundle.iterdir())
    installed = tuple(str(spec.home / entry.name) for entry in entries)
    command(
        "cp",
        "-a",
        "--no-preserve=ownership",
        *(str(entry) for entry in entries),
        str(spec.home),
        sudo=True,
    )
    command("chgrp", "-Rh", spec.group, *installed, sudo=True)
    command("chmod", "-R", "u=rwX,g=rX,o=", *installed, sudo=True)
    for name in ("_work", "_work/_home", "_diag", "_temp", "_temp/registration"):
        directory(spec.home / name, mode="0700")
    registration = spec.home / "_temp" / "registration"
    command("cp", "-a", "--no-preserve=ownership", str(bundle) + "/.", str(registration), sudo=True)
    command(
        "chown",
        "-Rh",
        f"{spec.user}:{spec.group}",
        *(str(spec.home / name) for name in ("_work", "_diag", "_temp")),
        sudo=True,
    )
    command("chmod", "0750", str(spec.home), sudo=True)
    put(Path(runtime.__file__).resolve(), data / "runtime.py", "0640", spec.group)
    put(stage / "gitleaks", data / "gitleaks", "0750", spec.group)
    if needs_bsdtar:
        command("ln", "-sT", str(BSDTAR), str(data / "tar"), sudo=True)

    files = units.files(spec, data) | {"runtime.json": json.dumps(asdict(manifest)) + "\n"}
    journal = Path(f"/etc/systemd/journald@{spec.journal_namespace}.conf.d")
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
    install_firewall_stop(stage)
    command("systemctl", "daemon-reload", sudo=True)
    check_firewall(installed=True)
    egress = stage / "egress.nft"
    egress.write_text(firewall.policy(table, uid, spec.dns, spec.denied_networks), encoding="utf-8")
    publish_egress(egress, data, spec.group)
    command("systemctl", "start", f"{spec.unit}-egress.service", sudo=True)
    if spec.private_loopback:
        publish_loopback(spec, data, stage)
    saved_plan = stage / "plan.json"
    saved_plan.write_text(plan(spec), encoding="utf-8")
    put(saved_plan, data / "plan.json", "0640", spec.group)


def transient(
    spec: HostSettings,
    data: Path,
    action: str,
    *args: str,
    stdin: str | None = None,
    program: tuple[str, ...] | None = None,
) -> None:
    writable = " ".join(str(spec.home / name) for name in ("_work", "_diag", "_temp"))
    mount = units.mount_unit(spec.mount)
    sandbox = units.sandbox(spec, data, writable, private_loopback=spec.private_loopback)
    if program is None:
        program = (
            "/usr/bin/python3",
            "-I",
            str(data / "runtime.py"),
            action,
            str(data / "runtime.json"),
        )
    command(
        "systemd-run",
        "--quiet",
        "--wait",
        "--pipe",
        "--collect",
        f"--unit={spec.unit}-{action}",
        "--property=Type=exec",
        f"--property=Requires={spec.unit}-egress.service {spec.unit}-watch.timer",
        f"--property=BindsTo={mount}",
        f"--property=After={mount} {spec.unit}-egress.service {spec.unit}-watch.timer",
        f"--property=ExecStartPre=+{units.program(data, 'verify')}",
        *(f"--property={option}" for option in sandbox),
        f"--setenv=HOME={spec.home}/_temp",
        *program,
        *args,
        sudo=True,
        stdin=stdin,
    )


def verify_sandbox(spec: HostSettings, data: Path) -> None:
    # Create empty, exclusive fixtures in the host namespaces under test.
    with (
        NamedTemporaryFile(dir=Path.home(), prefix=".engsys-probe-") as home,
        NamedTemporaryFile(dir="/tmp", prefix="engsys-probe-") as scratch,  # nosec B108
        NamedTemporaryFile(dir="/dev/shm", prefix="engsys-probe-") as shared,  # nosec B108
        socket.create_server(("127.0.0.1", 0)) as server,
    ):
        for item in (home, scratch, shared):
            os.chmod(item.name, 0o644)
        transient(
            spec,
            data,
            "probe",
            str(server.getsockname()[1]),
            home.name,
            scratch.name,
            shared.name,
            f"/proc/{os.getpid()}/cmdline",
        )
    if spec.private_loopback:
        verify_loopback(spec, data)


def verify_loopback(spec: HostSettings, data: Path) -> None:
    with (
        socket.create_server(("127.0.0.1", 0)) as ipv4,
        socket.create_server(("::1", 0), family=socket.AF_INET6) as ipv6,
    ):
        for server in (ipv4, ipv6):
            address, port, *_ = server.getsockname()
            with socket.create_connection((address, port), timeout=1):
                server.accept()[0].close()
        transient(
            spec,
            data,
            "probe",
            "--verify",
            str(ipv4.getsockname()[1]),
            str(ipv6.getsockname()[1]),
            program=(str(data / loopback.LAUNCHER),),
        )


def require_stopped(unit: str) -> None:
    service = f"{unit}.service"
    state = command("systemctl", "show", "-p", "ActiveState", "--value", service, capture=True)
    if state.strip() != "inactive":
        raise InstallError(f"Wait for jobs to finish and stop {service} before changing loopback.")


def publish_loopback(spec: HostSettings, data: Path, stage: Path) -> None:
    require_stopped(spec.unit)
    drop_ins = SYSTEMD / f"{spec.unit}.service.d"
    check_root(drop_ins)
    destination = drop_ins / LOOPBACK_DROP_IN
    if destination.exists() or destination.is_symlink():
        if root_text(destination) not in (
            units.LOOPBACK_DROP_IN,
            *units.PREVIOUS_LOOPBACK_DROP_INS,
        ):
            raise InstallError(f"Expected an engsys private loopback drop-in: {destination}.")
    launcher = data / loopback.LAUNCHER
    if spec.private_loopback:
        put(Path(loopback.__file__).resolve(), launcher, "0750", spec.group)
        verify_loopback(spec, data)
        require_stopped(spec.unit)
        directory(drop_ins)
        source = stage / LOOPBACK_DROP_IN
        source.write_text(units.LOOPBACK_DROP_IN, encoding="utf-8")
        put(source, destination)
    else:
        command("rm", "-f", "--", str(destination), sudo=True)
    command("systemctl", "daemon-reload", sudo=True)


def read_plan(data: Path) -> str:
    return command("cat", str(data / "plan.json"), sudo=True, capture=True)


def configure_loopback(spec: HostSettings, data: Path, stage: Path) -> None:
    check_root(data, must_exist=True)
    check_root(spec.home, must_exist=True)
    entries = command("ls", "-1A", str(data), sudo=True, capture=True).splitlines()
    if "registered" not in entries:
        raise InstallError("Configure private loopback on a registered runner.")
    root_text(SYSTEMD / f"{spec.unit}.service")
    expected, installed = json.loads(plan(spec)), json.loads(read_plan(data))
    # Resource overrides can be applied independently of the prepared plan.
    for key in ("memory_high", "memory_max"):
        expected.pop(key, None)
        installed.pop(key, None)
    if installed != expected:
        raise InstallError("The runner settings differ from the prepared installation.")
    check_firewall(installed=True)
    publish_loopback(spec, data, stage)


def register(spec: HostSettings, data: Path) -> None:
    check_root(data, must_exist=True)
    check_root(spec.home, must_exist=True)
    if read_plan(data) != plan(spec):
        raise InstallError("The runner settings differ from the prepared installation.")
    drop_in = SYSTEMD / f"{spec.unit}.service.d" / LOOPBACK_DROP_IN
    loopback_enabled = drop_in.exists() or drop_in.is_symlink()
    if loopback_enabled != spec.private_loopback or (
        loopback_enabled and root_text(drop_in) != units.LOOPBACK_DROP_IN
    ):
        raise InstallError("The private loopback setting differs from the prepared installation.")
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
    token = getpass.getpass("Short-lived GitHub runner registration token: ").strip()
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
        f"https://github.com/{spec.owner if spec.github_group else spec.repository}",
        *(("--runnergroup", spec.github_group) if spec.github_group else ()),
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
    mode.add_argument(
        "--configure-loopback",
        action="store_true",
        help="update private loopback on a stopped runner",
    )
    mode.add_argument(
        "--upgrade",
        action="store_true",
        help="upgrade a registered runner to this release after its running job finishes",
    )
    args = parser.parse_args(argv)
    try:
        guard_operator()
        require_ubuntu("24.04", "26.04")
        if platform.machine() != "x86_64":
            raise InstallError("The pinned runner and scanner require Linux x86-64.")
        values = settings(args.env_file)
        spec = host_settings(values)
        data = CONTROL / spec.registration_key
        check_storage(spec, data)
        print(f"{spec.repository} → {spec.unit}.service ({spec.user}:{spec.group})")
        print(f"Workspace: {spec.home}; label: {spec.label}; resolver: {spec.dns}")
        print(f"Runner configuration: {data}")
        print(f"Journal namespace: {spec.journal_namespace}")
        if spec.github_group:
            print(f"Organization registration: {spec.owner}, runner group: {spec.github_group}")
        if args.apply:
            with TemporaryDirectory(prefix="engsys-runner-") as folder:
                prepare(spec, data, Path(folder))
            verify_sandbox(spec, data)
            exporter = values.get("ENGSYS_METRICS_TEXTFILE_DIR", "")
            if exporter:
                # Every prepared listener reports its health, and each --apply refreshes the
                # collector so it reports the runner version just installed.
                from .install_metrics import install as install_metrics

                install_metrics(spec, Path(exporter), apply=True)
        elif args.register:
            if not sys.stdin.isatty():
                raise InstallError("Use an interactive operator login to register the runner.")
            command("sudo", "-v")
            check_firewall(installed=True)
            register(spec, data)
        elif args.upgrade:
            command("sudo", "-v")
            from .upgrade_runner import apply as upgrade

            upgrade([values])
        elif args.configure_loopback:
            command("sudo", "-v")
            with TemporaryDirectory(prefix="engsys-loopback-") as folder:
                configure_loopback(spec, data, Path(folder))
        else:
            for path in conflicts(spec, data):
                print(f"Existing installation path: {path}")
        return 0
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"Runner installer stopped: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
