"""Provide a pinned tool release in a bin directory, for jobs on persistent runners.

Run it from the default branch's checkout: ``python3 -I trusted/ci/install_tool.py
<tool> --bin <dir>``. It downloads the release archive, checks its SHA-256 before reading
it, and extracts only the tool's binary. It never uses a copy found on ``PATH`` or in the
runner's tool cache, since an earlier job on a persistent runner could have left it there
and nothing proves it is the pinned release.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import os
import platform
import sys
import tarfile
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

VERSION = "8.30.1"
SHA256 = "551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb"
URL = (
    f"https://github.com/gitleaks/gitleaks/releases/download/v{VERSION}/"
    f"gitleaks_{VERSION}_linux_x64.tar.gz"
)
UV_VERSION = "0.13.17"
UV_SHA256 = "aed32e5d7f83da8d91dc5cd266791282eb2c4d0393ae825d26786d1cf72ac55c"
UV_URL = (
    f"https://github.com/astral-sh/uv/releases/download/{UV_VERSION}/"
    "uv-x86_64-unknown-linux-gnu.tar.gz"
)
MAX_ARCHIVE = 64 * 1024 * 1024
Download = Callable[[str], bytes]


@dataclass(frozen=True)
class Tool:
    name: str
    version: str
    url: str
    sha256: str
    member: str


def tools() -> dict[str, Tool]:
    """The pinned releases, read when called so tests can pin their own."""
    return {
        "gitleaks": Tool("gitleaks", VERSION, URL, SHA256, "gitleaks"),
        "uv": Tool("uv", UV_VERSION, UV_URL, UV_SHA256, "uv-x86_64-unknown-linux-gnu/uv"),
    }


class InstallError(Exception):
    """The release cannot be installed safely."""


def download(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=60) as response:  # nosec B310 - fixed https URL
        data: bytes = response.read(MAX_ARCHIVE + 1)
    return data


def binary(archive: bytes, tool: Tool | None = None) -> bytes:
    """Return the tool's binary from a verified archive."""
    tool = tools()["gitleaks"] if tool is None else tool
    if len(archive) > MAX_ARCHIVE:
        raise InstallError(f"The {tool.name} archive is larger than expected.")
    if hashlib.sha256(archive).hexdigest() != tool.sha256:
        raise InstallError(f"The {tool.name} archive does not match its pinned SHA-256.")
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as bundle:
        member = bundle.getmember(tool.member)
        if not member.isfile():
            raise InstallError(f"The {tool.name} archive has no regular {tool.name} file.")
        stream = bundle.extractfile(member)
        if stream is None:
            raise InstallError(f"The {tool.name} binary cannot be read.")
        return stream.read()


def supported(system: str, machine: str) -> bool:
    """The pinned archives are the Linux x86-64 builds."""
    return system == "Linux" and machine.lower() in {"x86_64", "amd64"}


def host() -> tuple[str, str]:
    return platform.system(), platform.machine()


def install(directory: Path, fetch: Download = download, name: str = "gitleaks") -> Path:
    tool = tools()[name]
    system, machine = host()
    if not supported(system, machine):
        raise InstallError(
            f"The pinned {tool.name} build needs Linux on x86-64, not {system} on {machine}."
            " Choose an x86-64 Linux image for ENGSYS_HOSTED_LABEL."
        )
    target = directory / tool.name
    if target.exists() or target.is_symlink():
        raise InstallError(f"{tool.name} is already installed in that directory.")
    data = binary(fetch(tool.url), tool)
    directory.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o755)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(data)
        # The umask can narrow the mode that open() set, so set it again.
        os.fchmod(stream.fileno(), 0o755)  # nosec B103 - an installed tool must be executable
    return target


def main(argv: Sequence[str] | None = None, fetch: Download = download) -> int:
    parser = argparse.ArgumentParser(prog="install_tool")
    parser.add_argument("tool", choices=sorted(tools()), help="the pinned tool to install")
    parser.add_argument("--bin", type=Path, required=True, help="the bin directory")
    args = parser.parse_args(argv)
    try:
        path = install(args.bin, fetch, args.tool)
    except (InstallError, OSError, KeyError, tarfile.TarError) as error:
        print(f"{args.tool} install failed: {error}", file=sys.stderr)
        return 1
    print(f"Installed {args.tool} {tools()[args.tool].version} at {path}.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
