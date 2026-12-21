#!/usr/bin/python3
"""Runtime mount, firewall, registration, and job checks for a host runner."""

from __future__ import annotations

import argparse
import grp
import hashlib
import io
import json
import os
import pwd
import shutil
import socket
import stat
import subprocess
import sys
import tarfile
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

NFT = "/usr/sbin/nft"
SYSTEMCTL = "/usr/bin/systemctl"
REGISTRATION_FILES = (".runner", ".credentials", ".credentials_rsaparams")
JOB_LIMIT = Path("/etc/engsys/job-slots/limit")
JOB_SOCKET = "/run/engsys-job-slots.sock"


@dataclass(frozen=True)
class Runtime:
    mount: str
    uuid: str
    home: str
    table: str
    unit: str
    free_bytes: int
    days: int
    log_bytes: int
    user: str
    group: str
    uid: int
    gid: int

    @classmethod
    def load(cls, path: Path) -> Runtime:
        return cls(**json.loads(path.read_text(encoding="utf-8")))


def output(*args: str) -> str:
    return subprocess.check_output(args, text=True)


def mount_check(mount: Path, uuid: str) -> None:
    result = json.loads(
        output(
            "/usr/bin/findmnt",
            "--json",
            "--mountpoint",
            str(mount),
            "--output",
            "TARGET,FSTYPE,OPTIONS,UUID",
        )
    )["filesystems"]
    if len(result) != 1:
        raise ValueError("Expected exactly one mount at the configured path.")
    info = result[0]
    metadata = mount.lstat()
    if (
        info["target"] != str(mount)
        or info["fstype"] != "ext4"
        or info.get("uuid") != uuid
        or "rw" not in info["options"].split(",")
        or metadata.st_dev == Path("/").stat().st_dev
        or not stat.S_ISDIR(metadata.st_mode)
        or metadata.st_uid != 0
        or metadata.st_mode & 0o022
    ):
        raise ValueError("The dedicated ext4 mount does not match its expected identity.")


def disk_check(spec: Runtime) -> None:
    if shutil.disk_usage(spec.mount).free < spec.free_bytes:
        raise ValueError("Runner filesystem is below its free-space reserve.")


def identity_check(spec: Runtime) -> None:
    user = pwd.getpwnam(spec.user)
    group = grp.getgrnam(spec.group)
    if (
        (user.pw_uid, user.pw_gid, group.gr_gid) != (spec.uid, spec.gid, spec.gid)
        or set(os.getgrouplist(spec.user, spec.gid)) != {spec.gid}
        or set(group.gr_mem) - {spec.user}
        or any(entry.gr_name != spec.group and entry.gr_gid == spec.gid for entry in grp.getgrall())
        or any(
            entry.pw_name != spec.user and (entry.pw_uid == spec.uid or entry.pw_gid == spec.gid)
            for entry in pwd.getpwall()
        )
    ):
        raise ValueError("The service UID or private group changed after provisioning.")


def policy_digest(table: str) -> str:
    data = json.loads(output(NFT, "-j", "-n", "list", "table", "inet", table))["nftables"]
    entries = []
    for entry in data:
        for kind, properties in entry.items():
            if kind != "metainfo":
                entries.append(
                    {kind: {key: val for key, val in properties.items() if key != "handle"}}
                )
    if not entries:
        raise ValueError("The installed runner firewall table is empty.")
    return hashlib.sha256(json.dumps(entries, sort_keys=True).encode()).hexdigest()


def load_policy(spec: Runtime, directory: Path) -> None:
    rules = str(directory / "egress.nft")
    subprocess.run((NFT, "--check", "--file", rules), check=True)
    subprocess.run((NFT, "--file", rules), check=True)
    digest = policy_digest(spec.table)
    with TemporaryDirectory(dir=directory) as stage:
        replacement = Path(stage) / "policy.sha256"
        replacement.write_text(digest + "\n", encoding="ascii")
        replacement.replace(directory / replacement.name)


def verify_policy(spec: Runtime, directory: Path) -> None:
    expected = (directory / "policy.sha256").read_text(encoding="ascii").strip()
    if expected != policy_digest(spec.table):
        raise ValueError("Runner egress rules changed.")


def watch(spec: Runtime, directory: Path) -> None:
    try:
        mount_check(Path(spec.mount), spec.uuid)
        identity_check(spec)
        verify_policy(spec, directory)
    except Exception:
        prefix = spec.unit.removesuffix(".service")
        runners = (spec.unit, f"{prefix}-probe.service", f"{prefix}-register.service")
        subprocess.run(
            (SYSTEMCTL, "kill", "--kill-whom=all", "--signal=SIGKILL", *runners),
            check=False,
        )
        # The two transient units may already have exited. Always reset the
        # persistent policy unit so a later start reloads the isolated table.
        subprocess.run(
            (SYSTEMCTL, "stop", *runners, f"{prefix}-egress.service", f"{prefix}-watch.timer"),
            check=False,
        )
        raise


def register(home: str, args: list[str]) -> None:
    os.chdir(home)
    token = sys.stdin.read().strip()
    if not token:
        raise ValueError("A GitHub runner registration token is required.")
    os.environ["ACTIONS_RUNNER_INPUT_TOKEN"] = token
    os.execv("./config.sh", ["./config.sh", "--unattended", "--disableupdate", *args])


def sync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def marker(path: Path) -> None:
    with path.open("xb") as file:
        os.fsync(file.fileno())
    sync_directory(path.parent)


def seal(spec: Runtime, source: Path) -> None:
    """Copy only the known credential files into the root-owned runner home."""
    files = {}
    directory = os.open(source, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for name in REGISTRATION_FILES:
            with os.fdopen(
                os.open(name, os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory), "rb"
            ) as stream:
                info = os.fstat(stream.fileno())
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_uid != spec.uid
                    or info.st_nlink != 1
                    or not 0 < info.st_size <= 65536
                ):
                    raise ValueError(f"Registration produced an unsafe {name} file.")
                data = stream.read(65537)
                if len(data) != info.st_size:
                    raise ValueError(f"Registration file changed while sealing: {name}.")
                files[name] = data
    finally:
        os.close(directory)
    for name, data in files.items():
        path = Path(spec.home) / name
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fchown(stream.fileno(), 0, spec.gid)
            os.fchmod(stream.fileno(), 0o640)
            os.fsync(stream.fileno())
    sync_directory(Path(spec.home))


def probe_archive(home: Path) -> None:
    # GitHub Actions extracts nested action archives with the first tar on PATH.
    with TemporaryDirectory(dir=home / "_temp", prefix="engsys-archive-") as folder:
        staging = Path(folder)
        archive = staging / "action.tar.gz"
        contents = b"engsys archive probe\n"
        member = tarfile.TarInfo("action/file.txt")
        member.size = len(contents)
        with tarfile.open(archive, "w:gz") as stream:
            stream.addfile(member, io.BytesIO(contents))
        output("tar", "-xzf", str(archive), "-C", str(staging))
        if (staging / member.name).read_bytes() != contents:
            raise ValueError("The runner could not verify action archive extraction.")


def probe(spec: Runtime, port: int, fixtures: list[str]) -> None:
    home = Path(spec.home)
    disk_check(spec)
    for fixture in fixtures:
        if os.access(fixture, os.R_OK):
            raise ValueError(f"The runner can read protected fixture {fixture}.")
    for name in ("_work", "_diag", "_temp"):
        path = home / name / ".engsys-probe"
        with path.open("x", encoding="utf-8"):
            pass
        path.unlink()
    probe_archive(home)
    with urllib.request.urlopen("https://github.com/", timeout=10) as response:  # nosec B310
        if response.status != 200:
            raise ValueError("The runner could not verify GitHub HTTPS.")
    if not output(str(home / "bin" / "Runner.Listener"), "--version").strip():
        raise ValueError("The runner listener did not report a release version.")
    if not output(str(Path(__file__).with_name("gitleaks")), "version").strip():
        raise ValueError("Gitleaks did not report a release version.")
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            raise ValueError("The runner reached an unexpected loopback service.")
    except OSError:
        pass


def wait_for_job_slot() -> None:
    try:
        JOB_LIMIT.stat()
    except FileNotFoundError:
        return
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.connect(JOB_SOCKET)
        print("Waiting for an engsys host job slot.", flush=True)
        if client.recv(1) != b"1":
            raise ValueError("The host job admission service did not grant a slot.")


def reserve(spec: Runtime) -> None:
    wait_for_job_slot()
    disk_check(spec)
    # The listener runs one job at a time. Keep the newest log of each active writer.
    cutoff = time.time() - spec.days * 86400
    root = Path(spec.home) / "_diag"
    for prefix in ("Runner_", "Worker_"):
        logs = sorted(root.glob(prefix + "*.log"), reverse=True)
        used = 0
        for path in logs:
            info = path.lstat()
            if stat.S_ISREG(info.st_mode):
                used += info.st_size
                if path != logs[0] and (info.st_mtime < cutoff or used > spec.log_bytes):
                    path.unlink()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action",
        choices=("policy", "verify", "watch", "mark", "register", "seal", "probe", "reserve"),
    )
    parser.add_argument("manifest", type=Path)
    parser.add_argument("args", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    try:
        spec = Runtime.load(args.manifest)
        match args.action:
            case "policy":
                mount_check(Path(spec.mount), spec.uuid)
                identity_check(spec)
                load_policy(spec, args.manifest.parent)
            case "verify":
                mount_check(Path(spec.mount), spec.uuid)
                identity_check(spec)
                verify_policy(spec, args.manifest.parent)
            case "watch":
                watch(spec, args.manifest.parent)
            case "register":
                register(args.args[0], args.args[1:])
            case "mark":
                marker(args.manifest.parent / "registering")
            case "seal":
                seal(spec, Path(args.args[0]))
                marker(args.manifest.parent / "registered")
            case "probe":
                probe(spec, int(args.args[0]), args.args[1:])
            case "reserve":
                reserve(spec)
        return 0
    except (OSError, ValueError, IndexError, KeyError, subprocess.CalledProcessError) as error:
        print(f"engsys {args.action}: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
