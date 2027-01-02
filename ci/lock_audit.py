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


def normalized(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def source_key(source: object) -> str:
    """Return a source table in one form, so that two can be compared."""
    if not isinstance(source, dict):
        raise LockError("A source is not a table.")
    return repr(sorted(source.items()))


def references(package: dict[str, object]) -> set[tuple[str, str | None, str | None]]:
    """Return the packages that this package's dependency lists name.

    uv adds the version and the source to an entry when the name alone does not say which
    package it means. Each is returned as the normalized name, and the version and source or
    None. The name and the version are checked, because errors print them.
    """
    lists: list[object] = [package.get("dependencies", [])]
    for key in ("optional-dependencies", "dev-dependencies"):
        groups = package.get(key, {})
        if not isinstance(groups, dict):
            raise LockError("A package's dependency groups are not a table.")
        lists.extend(groups.values())
    found: set[tuple[str, str | None, str | None]] = set()
    for entries in lists:
        if not isinstance(entries, list):
            raise LockError("A package's dependencies are not a list.")
        for entry in entries:
            if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
                raise LockError("A dependency entry has no name.")
            name, version, source = entry["name"], entry.get("version"), entry.get("source")
            if not NAME.fullmatch(name):
                raise LockError("A dependency entry has an invalid name.")
            if version is not None and (
                not isinstance(version, str) or not VERSION.fullmatch(version)
            ):
                raise LockError("A dependency entry has an invalid version.")
            origin = None if source is None else source_key(source)
            found.add((normalized(name), version, origin))
    return found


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


def label(name: str, version: str | None) -> str:
    return name if version is None else f"{name}=={version}"


def requirements(text: str) -> list[str]:
    """Return one hashed ``name==version`` requirement per registry package.

    A uv lockfile always lists the project itself, so a file without exactly one project
    entry is refused rather than read as having nothing to audit. Every dependency that
    an entry names must have its own entry, with the version and source that it names, so a
    file cannot drop the packages it uses.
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
    listed: dict[str, list[tuple[object, str]]] = {}
    wanted: set[tuple[str, str | None, str | None]] = set()
    for package in packages:
        if not isinstance(package, dict):
            raise LockError("A lockfile package is not a table.")
        name, version, source = package.get("name"), package.get("version"), package.get("source")
        if not isinstance(name, str) or not NAME.fullmatch(name):
            raise LockError("A lockfile package has an invalid name.")
        wanted |= references(package)
        entries = listed.setdefault(normalized(name), [])
        if source is not None:
            entries.append((version, source_key(source)))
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
    missing = sorted(
        {
            label(name, version)
            for name, version, source in wanted
            if not any(
                version in (None, has) and source in (None, origin)
                for has, origin in listed.get(name, [])
            )
        }
    )
    if missing:
        raise LockError("A dependency has no package entry: " + ", ".join(missing))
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
