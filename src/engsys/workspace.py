"""Create a snapshot of source files without copying ignored local credentials."""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
import subprocess
from pathlib import Path

from .evidence import EvidenceError, Identity


def git(root: Path, *args: str) -> bytes:
    return subprocess.check_output(("git", "-C", str(root), *args), stderr=subprocess.PIPE)


def checkout_identity(root: Path) -> Identity:
    identity = Identity.current()
    if identity.revision != "worktree":
        return identity
    digest = hashlib.sha256()
    files = [
        *root.glob("src/**/*.py"),
        *root.glob("install/**/*.py"),
        *root.glob("ci/**/*.py"),
        *root.glob("ci/*.toml"),
        *root.glob("ci/*.ini"),
        *root.glob("tests/**/*.py"),
        *root.glob("harness_tests/**/*.py"),
    ]
    files.extend(
        root / name
        for name in ("pyproject.toml", "uv.lock", ".python-version", ".env.example", "conftest.py")
    )
    files.extend(settings_files(root))
    for path in sorted(set(files)):
        if path.is_symlink() or not path.resolve().is_relative_to(root):
            raise EvidenceError("Coverage inputs must stay inside the checkout.")
        if path.is_file():
            digest.update(os.fsencode(path.relative_to(root)))
            digest.update(b"\0" + hashlib.sha256(path.read_bytes()).digest())
    return Identity(identity.run, identity.attempt, digest.hexdigest(), identity.matrix)


def settings_files(root: Path) -> list[Path]:
    """List what a repository's own settings file names, when it has one."""
    # scope imports this module, so it is imported here.
    from .scope import SETTINGS_FILE, checkout_settings

    if not (root / SETTINGS_FILE).is_file():
        return []
    settings = checkout_settings(root)
    files = [
        path
        for folder in (*settings.source_folders, *settings.test_folders)
        for path in (root / folder).rglob("*.py")
    ]
    for name in settings.also_copy:
        copied = root / name
        files.append(copied)
        # Running the tests writes caches, which must not change the digest.
        files.extend(
            path
            for path in copied.rglob("*")
            if not {"__pycache__", ".pytest_cache"} & set(path.relative_to(root).parts)
        )
    return files


def snapshot(root: Path, destination: Path) -> None:
    paths = git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--full-name")
    for entry in sorted(set(paths.rstrip(b"\0").split(b"\0")) - {b""}):
        relative = Path(os.fsdecode(entry))
        source = root / relative
        if not source.resolve().is_relative_to(root):
            raise EvidenceError("A source path resolves outside the checkout.")
        if not source.exists() and not source.is_symlink():
            continue  # A tracked file has been deleted from the worktree.
        mode = source.lstat().st_mode
        if not stat.S_ISREG(mode):
            raise EvidenceError("Source snapshots require regular files.")
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        if mode & stat.S_IXUSR:
            target.chmod(0o700)


def snapshot_commit(root: Path, destination: Path, revision: str) -> None:
    manifest = git(root, "ls-tree", "-r", "-z", "--full-tree", revision)
    for entry in manifest.split(b"\0")[:-1]:
        metadata, filename = entry.split(b"\t", 1)
        mode, kind, blob = metadata.split()
        if kind != b"blob" or mode not in {b"100644", b"100755"}:
            raise EvidenceError("Source snapshots require regular files.")
        target = destination / os.fsdecode(filename)
        if not target.resolve().is_relative_to(destination.resolve()):
            raise EvidenceError("A source path resolves outside the checkout.")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(git(root, "cat-file", "blob", blob.decode("ascii")))
        if mode == b"100755":
            target.chmod(0o700)
