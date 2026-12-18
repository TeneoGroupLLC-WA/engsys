"""Shared primitives for the operator-run installer entry points."""

from __future__ import annotations

import grp
import hashlib
import os
import platform
import pwd
import re
import shutil
import subprocess
import sys
import urllib.request
from http.client import HTTPMessage
from pathlib import Path
from typing import IO


class InstallError(ValueError):
    """An installation precondition failed."""


GUEST_NAME = r"[a-z](?:[a-z0-9-]{0,10}[a-z0-9])?"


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


def settings(path: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    for n, original in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = original.strip()
        if not line or line.startswith("#"):
            continue
        key, _, value = line.partition("=")
        if not re.fullmatch(r"ENGSYS_[A-Z0-9_]+=[A-Za-z0-9_./:@%+,-]+", line) or key in result:
            raise InstallError(f"Invalid or duplicate setting on line {n}.")
        result[key] = value
    return result


def setting(values: dict[str, str], key: str, pattern: str) -> str:
    value = values.get(key, "")
    if not re.fullmatch(pattern, value):
        raise InstallError(f"Set a valid {key} in the deployment configuration.")
    return value


def command(*args: str, sudo: bool = False, capture: bool = False, stdin: str | None = None) -> str:
    argv = ("sudo", "--", *args) if sudo else args
    return (
        subprocess.run(
            argv,
            check=True,
            text=True,
            input=stdin,
            stdout=subprocess.PIPE if capture else None,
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
    """Create the requested account or verify that an existing account is restricted."""
    try:
        entry = grp.getgrnam(group)
    except KeyError:
        command("groupadd", "--system", group, sudo=True)
        entry = grp.getgrnam(group)
    if entry.gr_gid == 0:
        raise InstallError("The runner group cannot be privileged.")
    try:
        account = pwd.getpwnam(user)
    except KeyError:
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
        account = pwd.getpwnam(user)
    if (
        account.pw_uid == 0
        or account.pw_gid != entry.gr_gid
        or account.pw_dir != str(home)
        or Path(account.pw_shell).name not in {"nologin", "false"}
        or set(os.getgrouplist(user, entry.gr_gid)) != {entry.gr_gid}
    ):
        raise InstallError(
            f"Existing account {user} does not match the dedicated service identity."
        )


def download(url: str, target: Path, expected: str | None = None) -> None:
    """Download into a staging directory and check a pinned digest when supplied."""
    if not url.startswith("https://"):
        raise InstallError("Artifact downloads require HTTPS.")
    opener = urllib.request.build_opener(HttpsRedirects())
    with opener.open(url, timeout=60) as source, target.open("wb") as output:
        shutil.copyfileobj(source, output)
    if expected is not None:
        verify(target, expected)


def verify(path: Path, expected: str) -> None:
    with path.open("rb") as stream:
        actual = hashlib.file_digest(stream, "sha256").hexdigest()
    if actual != expected:
        raise InstallError(f"SHA-256 verification failed for {path.name}.")
