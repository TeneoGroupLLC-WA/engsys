"""Copy one engsys commit into a folder of another repository, and update that copy.

Run it from the repository's root. It fetches one commit, copies the files that the commit's
``src/engsys/sync-files.toml`` lists, and records the commit and each file's SHA-256 in the
folder's ``manifest.json``. It checks everything before it changes anything: a file that was
edited in the folder, or a folder that it did not create, stops it unless ``--force`` is given.

The script is one of the files that it copies, so a repository reruns its own copy. It uses
only the standard library and Git, and imports nothing from engsys, so that one file is enough.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

SOURCE = "https://github.com/TeneoGroupLLC-WA/engsys.git"
FILE_LIST = "src/engsys/sync-files.toml"
MANIFEST = "manifest.json"
SHA256 = re.compile(r"[0-9a-f]{64}", re.ASCII)


class SyncError(Exception):
    """The copy cannot be made or updated safely."""


def safe(name: object) -> str:
    """Return a relative path that stays below its start and outside any Git folder."""
    if isinstance(name, str) and name and not set(name) & set("\\:\0"):
        path = PurePosixPath(name)
        parts = [part.lower() for part in path.parts]
        if parts and str(path) == name and not {"/", "//", "..", ".git"} & set(parts):
            return name
    raise SyncError(f"{name!r} is not a plain path below the folder.")


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def git(repository: Path, *args: str) -> bytes:
    command = ("git", f"--git-dir={repository}", *args)
    environment = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    try:
        return subprocess.run(command, check=True, capture_output=True, env=environment).stdout
    except subprocess.CalledProcessError as error:
        detail = error.stderr.decode("utf-8", "replace").strip()
        raise SyncError(f"git {args[0]} failed: {detail}") from error


def read_file(repository: Path, commit: str, name: str) -> bytes:
    """Return a regular file's bytes from the commit. A link or a folder is refused."""
    entry = git(repository, "ls-tree", "-z", commit, "--", name).decode("utf-8", "replace")
    mode, _, rest = entry.partition(" ")
    if mode not in ("100644", "100755"):
        raise SyncError(f"engsys {commit} has no regular file {name}.")
    return git(repository, "cat-file", "blob", rest.split()[1])


def fetch(source: str, ref: str) -> tuple[str, dict[str, bytes]]:
    """Return the commit that a branch, tag or full SHA names, and its listed files."""
    with TemporaryDirectory() as temporary:
        repository = Path(temporary) / "engsys.git"
        git(repository, "init", "--quiet", "--bare")
        git(repository, "fetch", "--quiet", "--depth=1", "--", source, ref)
        commit = git(repository, "rev-parse", "--verify", "FETCH_HEAD^{commit}").decode().strip()
        try:
            listed = tomllib.loads(read_file(repository, commit, FILE_LIST).decode("utf-8"))
        except (UnicodeError, tomllib.TOMLDecodeError) as error:
            raise SyncError(f"engsys {commit} has an unreadable {FILE_LIST}.") from error
        names = listed.get("files")
        if not isinstance(names, list) or not names:
            raise SyncError(f"engsys {commit} lists no files in {FILE_LIST}.")
        files = {safe(name): read_file(repository, commit, safe(name)) for name in names}
    if MANIFEST in files:
        raise SyncError(f"{FILE_LIST} may not list {MANIFEST}.")
    return commit, files


def locate(root: Path, folder: str, name: str) -> Path:
    """Return the path of a copied file, and refuse one that a link could move elsewhere."""
    path = root
    parts = PurePosixPath(folder, name).parts
    for index, part in enumerate(parts, 1):
        path /= part
        if path.is_symlink():
            raise SyncError(f"{path.relative_to(root)} is a symbolic link.")
        if path.exists() and path.is_dir() != (index < len(parts)):
            raise SyncError(f"{path.relative_to(root)} is in the way of {folder}/{name}.")
    return path


def read_manifest(path: Path) -> dict[str, str] | None:
    """Return each copied file's recorded SHA-256, or None when there is no manifest."""
    if not path.exists():
        return None
    try:
        files = json.loads(path.read_text(encoding="utf-8"))["files"]
        recorded = {safe(name): value for name, value in files.items()}
        valid = all(SHA256.fullmatch(value) for value in recorded.values())
    except (ValueError, KeyError, TypeError, AttributeError, SyncError) as error:
        raise SyncError(f"{path} is damaged. Restore it from Git.") from error
    if not valid or MANIFEST in recorded:
        raise SyncError(f"{path} is damaged. Restore it from Git.")
    return recorded


def remove(home: Path, path: Path) -> None:
    """Delete a file, and each folder below home that this leaves empty."""
    path.unlink(missing_ok=True)
    for parent in path.parents:
        if parent == home or not parent.is_dir() or any(parent.iterdir()):
            return
        parent.rmdir()


def sync(root: Path, folder: str, source: str, ref: str, force: bool = False) -> str:
    """Make the folder match the commit, and return a one-line summary."""
    home = root / safe(folder)
    manifest = locate(root, folder, MANIFEST)
    recorded = read_manifest(manifest)
    if recorded is None and home.exists() and any(home.iterdir()) and not force:
        raise SyncError(f"{folder} has files but no {MANIFEST}. Use --force to copy into it.")
    owned = recorded or {}
    commit, files = fetch(source, ref)
    paths = {name: locate(root, folder, name) for name in sorted({*owned, *files})}
    wanted = {name: digest(data) for name, data in files.items()}
    current = {name: digest(path.read_bytes()) for name, path in paths.items() if path.exists()}
    edited = [
        name for name, value in current.items() if value not in (owned.get(name), wanted.get(name))
    ]
    if edited and not force:
        raise SyncError(
            f"These files in {folder} are not as engsys left them: {', '.join(edited)}. "
            "Use --force to replace or remove them."
        )
    obsolete = [name for name in paths if name not in files]
    changed = [name for name in files if current.get(name) != wanted[name]]
    for name in obsolete:
        remove(home, paths[name])
    for name in changed:
        paths[name].parent.mkdir(parents=True, exist_ok=True)
        paths[name].write_bytes(files[name])
    # The manifest goes last, so that it never names a commit that is only partly copied.
    text = json.dumps({"commit": commit, "files": wanted}, indent=2, sort_keys=True)
    manifest.write_bytes(f"{text}\n".encode())
    return f"{folder} is at engsys {commit}: {len(changed)} written, {len(obsolete)} removed."


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Copy engsys into this repository, or update it.")
    parser.add_argument("--ref", default="main", help="an engsys branch, tag or full commit SHA")
    parser.add_argument("--folder", default=".engsys", help="the folder, from the current one")
    parser.add_argument("--source", default=SOURCE, help="the engsys repository to fetch from")
    parser.add_argument("--force", action="store_true", help="replace files that were edited")
    options = parser.parse_args(argv)
    try:
        print(sync(Path.cwd(), options.folder, options.source, options.ref, options.force))
    except (SyncError, OSError) as error:
        print(f"sync: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
