"""Shared primitives for the operator-run installer entry points."""

from __future__ import annotations

import grp
import hashlib
import json
import os
import platform
import pwd
import re
import shutil
import stat
import subprocess
import sys
import urllib.request
from http.client import HTTPMessage
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import IO

from engsys.config import read_env as settings
from engsys.evidence import EvidenceError as InstallError

__all__ = ["InstallError", "settings"]


ACCOUNT_RECORDS = Path("/etc/engsys/identities")


class HttpsRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        if not newurl.startswith("https://"):
            raise InstallError("Artifact download redirected away from HTTPS.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def setting(values: dict[str, str], key: str, pattern: str) -> str:
    value = values.get(key, "")
    if not re.fullmatch(pattern, value):
        raise InstallError(f"Set a valid {key} in the deployment configuration.")
    return value


def journal_retention(values: dict[str, str]) -> str:
    """A journal namespace's limits from the deployment's log settings, as for host runners."""

    def number(key: str, pattern: str, default: str) -> int:
        return int(setting({key: values.get(key, default)}, key, pattern))

    days = number("ENGSYS_LOG_RETENTION_DAYS", r"[1-9][0-9]{0,2}", "7")
    size = number("ENGSYS_LOG_MAX_BYTES", r"[1-9][0-9]{0,9}", "10485760") * (
        number("ENGSYS_LOG_BACKUP_COUNT", r"[1-9][0-9]?", "5") + 1
    )
    # Rotate daily, so retention can remove old entries even from a quiet journal: vacuuming
    # skips the file being written.
    return (
        f"[Journal]\nSystemMaxUse={size}\nRuntimeMaxUse={size}\nMaxRetentionSec={days}day\n"
        "MaxFileSec=1day\n"
    )


def journal_config(namespace: str) -> Path:
    return Path(f"/etc/systemd/journald@{namespace}.conf.d/retention.conf")


def command(
    *args: str,
    sudo: bool = False,
    capture: bool = False,
    stdin: str | None = None,
    quiet: bool = False,
) -> str:
    """Run a command and fail on a nonzero exit. `quiet` hides an expected error message.

    `sudo` asks for root. The deploy service already runs as root, so it runs the command as is.
    """
    argv = ("sudo", "--", *args) if sudo and os.geteuid() != 0 else args
    return (
        subprocess.run(
            argv,
            check=True,
            text=True,
            input=stdin,
            stdout=subprocess.PIPE if capture else None,
            stderr=subprocess.DEVNULL if quiet else None,
        ).stdout
        or ""
    )


def guard_operator() -> None:
    if not sys.platform.startswith("linux") or os.geteuid() == 0:
        raise InstallError(
            "Run as an ordinary operator on Linux. The installer invokes sudo as needed."
        )


def require_ubuntu(*supported: str) -> None:
    release = platform.freedesktop_os_release()
    if release.get("ID") != "ubuntu" or release.get("VERSION_ID") not in supported:
        versions = ", ".join(supported)
        raise InstallError(f"Run this installer on Ubuntu {versions}.")


def initialize_account(user: str, group: str, home: Path) -> None:
    """Provision or reuse an exact service identity recorded by the installer."""
    try:
        entry = grp.getgrnam(group)
    except KeyError:
        entry = None
    try:
        account = pwd.getpwnam(user)
    except KeyError:
        account = None
    created = entry is None and account is None
    if created:
        command("groupadd", "--system", group, sudo=True)
        command(
            "useradd",
            "--system",
            "--gid",
            group,
            "--home-dir",
            str(home),
            "--shell",
            "/usr/sbin/nologin",
            "--no-create-home",
            user,
            sudo=True,
        )
        entry = grp.getgrnam(group)
        account = pwd.getpwnam(user)
    if entry is None or account is None:
        raise InstallError(
            "The service identity is partial. Inspect the existing account and group."
        )
    if (
        not account.pw_uid
        or not entry.gr_gid
        or account.pw_gid != entry.gr_gid
        or account.pw_dir != str(home)
        or account.pw_shell != "/usr/sbin/nologin"
        or set(os.getgrouplist(user, entry.gr_gid)) != {entry.gr_gid}
        or set(entry.gr_mem) - {user}
        or any(alias.gr_name != group and alias.gr_gid == entry.gr_gid for alias in grp.getgrall())
        or any(
            member.pw_name != user
            and (member.pw_gid == entry.gr_gid or member.pw_uid == account.pw_uid)
            for member in pwd.getpwall()
        )
    ):
        raise InstallError("The account and group do not match the dedicated service identity.")

    receipt = ACCOUNT_RECORDS / f"{user}.json"
    identity = {
        "user": user,
        "group": group,
        "uid": account.pw_uid,
        "gid": entry.gr_gid,
        "home": str(home),
    }
    if not created:
        try:
            directory = receipt.parent.lstat()
            info = receipt.lstat()
            if (
                directory.st_uid != 0
                or directory.st_mode & 0o022
                or not stat.S_ISDIR(directory.st_mode)
                or info.st_uid != 0
                or info.st_mode & 0o022
                or not stat.S_ISREG(info.st_mode)
                or json.loads(receipt.read_text(encoding="utf-8")) != identity
            ):
                raise InstallError("The service identity record does not match the account.")
        except FileNotFoundError as error:
            raise InstallError(
                "The existing service identity was not provisioned by engsys."
            ) from error
        return

    with TemporaryDirectory(prefix="engsys-account-") as folder:
        staged = Path(folder) / "identity.json"
        staged.write_text(json.dumps(identity) + "\n", encoding="utf-8")
        command(
            "install",
            "-d",
            "-m",
            "0755",
            "-o",
            "root",
            "-g",
            "root",
            str(receipt.parent),
            sudo=True,
        )
        command(
            "install",
            "-m",
            "0644",
            "-o",
            "root",
            "-g",
            "root",
            str(staged),
            str(receipt),
            sudo=True,
        )


def download(url: str, target: Path, expected: str | None = None) -> None:
    """Download into a staging directory and check a pinned digest when supplied."""
    if not url.startswith("https://"):
        raise InstallError("Artifact downloads require HTTPS.")
    opener = urllib.request.build_opener(HttpsRedirects())
    # Some download services refuse the default Python user agent.
    request = urllib.request.Request(url, headers={"User-Agent": "engsys"})
    with opener.open(request, timeout=60) as source, target.open("wb") as output:
        shutil.copyfileobj(source, output)
    if expected is not None:
        verify(target, expected)


def verify(path: Path, expected: str) -> None:
    with path.open("rb") as stream:
        actual = hashlib.file_digest(stream, "sha256").hexdigest()
    if actual != expected:
        raise InstallError(f"SHA-256 verification failed for {path.name}.")
