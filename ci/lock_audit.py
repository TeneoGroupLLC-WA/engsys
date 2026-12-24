"""Audit a pull request's ``uv.lock`` as data, without installing or resolving anything.

Run it from the default branch's checkout with the trusted tools' ``pip-audit``. It reads
the lockfile with ``tomllib``, refuses any package that does not come from the public
registry, writes every pinned version with its hashes, and asks ``pip-audit`` to look
those exact versions up with pip disabled, so no package is built or installed.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tomllib
from collections.abc import Sequence
from pathlib import Path
from tempfile import TemporaryDirectory

REGISTRY = "https://pypi.org/simple"
NAME = re.compile(r"[A-Za-z0-9]([A-Za-z0-9._-]*[A-Za-z0-9])?", re.ASCII)
VERSION = re.compile(r"[A-Za-z0-9.!+_-]{1,64}", re.ASCII)
HASH = re.compile(r"sha256:[0-9a-f]{64}", re.ASCII)
PROJECT_SOURCES = ({"editable": "."}, {"virtual": "."})


class LockError(Exception):
    """The lockfile cannot be audited safely."""


def hashes(package: dict[str, object]) -> list[str]:
    artifacts: list[object] = []
    sdist = package.get("sdist")
    if sdist is not None:
        artifacts.append(sdist)
    wheels = package.get("wheels", [])
    if not isinstance(wheels, list):
        raise LockError("A package's wheels are not a list.")
    artifacts.extend(wheels)
    found: list[str] = []
    for artifact in artifacts:
        if not isinstance(artifact, dict) or not isinstance(artifact.get("hash"), str):
            raise LockError("A package artifact has no hash.")
        if not HASH.fullmatch(artifact["hash"]):
            raise LockError("A package artifact has a hash that is not SHA-256.")
        found.append(artifact["hash"])
    if not found:
        raise LockError("A registry package has no hashed artifact.")
    return sorted(set(found))


def requirements(text: str) -> list[str]:
    """Return one hashed ``name==version`` requirement per registry package.

    A uv lockfile always lists the project itself, so a file without exactly one project
    entry is refused rather than read as having nothing to audit.
    """
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise LockError("The lockfile is not valid TOML.") from error
    packages = data.get("package")
    if not isinstance(packages, list):
        raise LockError("The lockfile has no package list.")
    lines: dict[tuple[str, str], str] = {}
    projects = 0
    for package in packages:
        if not isinstance(package, dict):
            raise LockError("A lockfile package is not a table.")
        name, version, source = package.get("name"), package.get("version"), package.get("source")
        if not isinstance(name, str) or not NAME.fullmatch(name):
            raise LockError("A lockfile package has an invalid name.")
        if source in PROJECT_SOURCES:
            projects += 1
            continue
        if source != {"registry": REGISTRY}:
            raise LockError(f"Package {name} does not come from {REGISTRY}.")
        if not isinstance(version, str) or not VERSION.fullmatch(version):
            raise LockError(f"Package {name} has an invalid version.")
        pins = " ".join(f"--hash={digest}" for digest in hashes(package))
        lines[(name.lower(), version)] = f"{name}=={version} {pins}"
    if projects != 1:
        raise LockError("The lockfile must list exactly one project entry.")
    return [lines[key] for key in sorted(lines)]


def audit(lock: Path, pip_audit: Path) -> int:
    lines = requirements(lock.read_text(encoding="utf-8"))
    if not lines:
        print("Dependency audit: no registry packages to audit.")
        return 0
    with TemporaryDirectory(prefix="engsys-lock-audit-") as directory:
        path = Path(directory) / "requirements.txt"
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        command = (
            str(pip_audit),
            "--strict",
            "--disable-pip",
            "--require-hashes",
            "--no-deps",
            "--progress-spinner",
            "off",
            "-r",
            str(path),
        )
        return subprocess.run(command, check=False).returncode


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="lock_audit")
    parser.add_argument("--lock", type=Path, required=True)
    parser.add_argument("--pip-audit", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        return audit(args.lock, args.pip_audit)
    except (LockError, OSError, UnicodeError) as error:
        print(f"Dependency audit failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
