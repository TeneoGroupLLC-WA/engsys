"""Provide the pinned Gitleaks release in the trusted tools' bin directory.

Run it from the default branch's checkout: ``python3 -I trusted/ci/install_gitleaks.py
--bin <dir>``. A persistent runner's job ``PATH`` starts with the copy its installer
verified, so if the ``gitleaks`` on ``PATH`` reports the pinned version it is linked.
Otherwise, as on GitHub-hosted runners, it downloads the release archive, checks its
SHA-256 before reading it, and extracts only the ``gitleaks`` binary.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import os
import shutil
import subprocess
import sys
import tarfile
import urllib.request
from collections.abc import Callable, Sequence
from pathlib import Path

VERSION = "8.30.1"
SHA256 = "551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb"
URL = (
    f"https://github.com/gitleaks/gitleaks/releases/download/v{VERSION}/"
    f"gitleaks_{VERSION}_linux_x64.tar.gz"
)
MAX_ARCHIVE = 64 * 1024 * 1024
Download = Callable[[str], bytes]
Version = Callable[[str], str]


class InstallError(Exception):
    """The release cannot be installed safely."""


def download(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=60) as response:  # nosec B310 - fixed https URL
        data: bytes = response.read(MAX_ARCHIVE + 1)
    return data


def binary(archive: bytes) -> bytes:
    """Return the gitleaks binary from a verified archive."""
    if len(archive) > MAX_ARCHIVE:
        raise InstallError("The Gitleaks archive is larger than expected.")
    if hashlib.sha256(archive).hexdigest() != SHA256:
        raise InstallError("The Gitleaks archive does not match its pinned SHA-256.")
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as bundle:
        member = bundle.getmember("gitleaks")
        if not member.isfile():
            raise InstallError("The Gitleaks archive has no regular gitleaks file.")
        stream = bundle.extractfile(member)
        if stream is None:
            raise InstallError("The Gitleaks binary cannot be read.")
        return stream.read()


def reported_version(path: str) -> str:
    try:
        return subprocess.run(
            (path, "version"), capture_output=True, text=True, check=True, timeout=30
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def install(
    directory: Path,
    fetch: Download = download,
    local: str | None = None,
    version: Version = reported_version,
) -> Path:
    target = directory / "gitleaks"
    if target.exists() or target.is_symlink():
        raise InstallError("Gitleaks is already installed in that directory.")
    if local is not None and version(local) == VERSION:
        directory.mkdir(parents=True, exist_ok=True)
        target.symlink_to(Path(local).resolve())
        return target
    data = binary(fetch(URL))
    directory.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o755)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(data)
    return target


def main(
    argv: Sequence[str] | None = None,
    fetch: Download = download,
    which: Callable[[str], str | None] = shutil.which,
    version: Version = reported_version,
) -> int:
    parser = argparse.ArgumentParser(prog="install_gitleaks")
    parser.add_argument("--bin", type=Path, required=True, help="the trusted tools' bin dir")
    args = parser.parse_args(argv)
    try:
        path = install(args.bin, fetch, which("gitleaks"), version)
    except (InstallError, OSError, KeyError, tarfile.TarError) as error:
        print(f"Gitleaks install failed: {error}", file=sys.stderr)
        return 1
    print(f"Installed Gitleaks {VERSION} at {path}.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
