"""Fetch a pull request's files as inert data for the data-only lane.

Run it from the default branch's checkout: ``python3 -I trusted/ci/fetch_subject.py``.
It fetches the pull request's head and the base branch into a fresh bare repository,
with the system and global Git configuration ignored, then writes the head's regular
files into a directory straight from Git objects: no checkout, so no filters, text
conversion, LFS, hooks, symbolic links or submodules. It prints ``merge-base=<sha>``
for ``$GITHUB_OUTPUT``. With ``--queue-ref`` it fetches a merge queue commit from its queue
branch in place of a pull request's head. With ``--local`` it only writes a commit's files
from an existing repository, for the default branch's own data checks.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import stat
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePosixPath

SHA = re.compile(r"[0-9a-f]{40}", re.ASCII)
REPOSITORY = re.compile(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}", re.ASCII)
BRANCH = re.compile(r"[A-Za-z0-9._/-]{1,255}", re.ASCII)
QUEUE_REF = re.compile(r"refs/heads/gh-readonly-queue/[A-Za-z0-9._/-]{1,255}", re.ASCII)
REGULAR = {b"100644", b"100755"}
MAX_FILES = 100_000
MAX_BYTES = 512 * 1024 * 1024


class FetchError(Exception):
    """The pull request cannot be read safely."""


def git_environment(base: Mapping[str, str]) -> dict[str, str]:
    """An environment in which no system, global or inherited Git setting applies."""
    keep = {name: base[name] for name in ("PATH", "TMPDIR", "LANG") if name in base}
    return keep | {
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ATTR_NOSYSTEM": "1",
        "HOME": os.devnull,
    }


def run_git(args: Sequence[str], env: Mapping[str, str], command: str) -> bytes:
    try:
        return subprocess.run(("git", *args), env=dict(env), check=True, capture_output=True).stdout
    except subprocess.CalledProcessError as error:
        raise FetchError(f"git {command} failed.") from error


def git(repository: Path, *args: str, env: Mapping[str, str]) -> bytes:
    return run_git(("--git-dir", str(repository), *args), env, args[0])


def fetch(
    repository: Path, remote: str, source: str, head: str, base_branch: str, env: Mapping[str, str]
) -> str:
    """Fetch the head from ``source`` and the base into a new bare repository.

    Return their merge base. ``source`` is the remote ref that holds the head: a pull
    request's ``refs/pull/N/head`` or a merge queue branch.
    """
    if not SHA.fullmatch(head) or not BRANCH.fullmatch(base_branch):
        raise FetchError("Invalid head commit or base branch.")
    if repository.exists():
        raise FetchError("The subject repository must not exist yet.")
    run_git(("init", "--quiet", "--bare", str(repository)), env, "init")
    git(
        repository,
        "fetch",
        "--quiet",
        "--no-tags",
        "--no-recurse-submodules",
        "--no-write-fetch-head",
        remote,
        f"+{source}:refs/subject/head",
        f"+refs/heads/{base_branch}:refs/subject/base",
        env=env,
    )
    fetched = git(repository, "rev-parse", "--verify", "refs/subject/head^{commit}", env=env)
    if fetched.decode("ascii").strip() != head:
        raise FetchError("The head moved: it is no longer the commit to check.")
    base = git(repository, "merge-base", head, "refs/subject/base", env=env)
    return base.decode("ascii").strip()


def safe_path(name: bytes) -> PurePosixPath:
    text = name.decode("utf-8", "surrogateescape")
    parts = text.split("/")
    if (
        any(part in {"", ".", ".."} or part.lower() == ".git" for part in parts)
        or "\\" in text
        or "\0" in text
    ):
        raise FetchError(f"Refusing an unsafe path in the pull request: {text!r}.")
    return PurePosixPath(text)


def entries(
    repository: Path, head: str, env: Mapping[str, str], limit: int = MAX_BYTES
) -> list[tuple[bytes, str]]:
    """Return (path, blob) for every file of the head commit, refusing anything else.

    It refuses the commit before any blob is read if the files' total size exceeds limit.
    """
    listing = git(repository, "ls-tree", "-r", "-z", "-l", "--full-tree", head, env=env)
    files: list[tuple[bytes, str]] = []
    total = 0
    for entry in listing.split(b"\0"):
        if not entry:
            continue
        metadata, name = entry.split(b"\t", 1)
        mode, kind, blob, size = metadata.split()
        if mode == b"120000":
            raise FetchError("The pull request contains a symbolic link.")
        if mode == b"160000":
            raise FetchError("The pull request contains a submodule.")
        if kind != b"blob" or mode not in REGULAR:
            raise FetchError("The pull request contains an entry that is not a regular file.")
        total += int(size)
        files.append((name, blob.decode("ascii")))
    if len(files) > MAX_FILES:
        raise FetchError(f"The pull request has more than {MAX_FILES} files.")
    if total > limit:
        raise FetchError(f"The pull request's files exceed {limit} bytes.")
    return files


def materialize(
    repository: Path, head: str, destination: Path, env: Mapping[str, str], limit: int = MAX_BYTES
) -> int:
    """Write the head's files into an empty destination and return how many were written.

    On any failure it removes the destination, so nothing partial is left to scan.
    """
    if destination.exists():
        raise FetchError("The subject directory must not exist yet.")
    files = entries(repository, head, env, limit)
    destination.mkdir(parents=True)
    root = destination.resolve()
    try:
        write_files(repository, files, root, env, limit)
        check_tree(root)
    except BaseException:
        shutil.rmtree(root, ignore_errors=True)
        raise
    return len(files)


def write_files(
    repository: Path,
    files: list[tuple[bytes, str]],
    root: Path,
    env: Mapping[str, str],
    limit: int,
) -> None:
    written = 0
    for name, blob in files:
        target = root.joinpath(*safe_path(name).parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.parent.resolve() != target.parent or not target.parent.is_relative_to(root):
            raise FetchError("A pull request path leaves the subject directory.")
        data = git(repository, "cat-file", "blob", blob, env=env)
        written += len(data)
        if written > limit:
            raise FetchError(f"The pull request's files exceed {limit} bytes.")
        descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)


def check_tree(root: Path) -> None:
    """Fail if anything under root is not a regular file or a directory."""
    for directory, names, files in os.walk(root, followlinks=False):
        for name in [*names, *files]:
            mode = os.lstat(os.path.join(directory, name)).st_mode
            if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
                raise FetchError("The subject directory contains a link or special file.")


def arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="fetch_subject")
    parser.add_argument("--repository", help="owner/name of the base repository")
    parser.add_argument("--pull", type=int)
    parser.add_argument("--queue-ref", help="a merge queue branch, in place of --pull")
    parser.add_argument("--head", required=True)
    parser.add_argument("--base-branch")
    parser.add_argument(
        "--local", action="store_true", help="write the head from an existing repository"
    )
    parser.add_argument("--git-dir", type=Path, required=True)
    parser.add_argument("--destination", type=Path, required=True)
    parser.add_argument("--remote", help=argparse.SUPPRESS)
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None, environ: Mapping[str, str] | None = None) -> int:
    args = arguments(argv)
    env = git_environment(os.environ if environ is None else environ)
    try:
        if args.local:
            if not SHA.fullmatch(args.head):
                raise FetchError("Invalid head commit.")
            count = materialize(args.git_dir, args.head, args.destination, env)
            print(f"Wrote {count} files.", file=sys.stderr)
            return 0
        if not REPOSITORY.fullmatch(args.repository or "") or (args.pull is None) == (
            args.queue_ref is None
        ):
            raise FetchError("Give --repository and one of --pull or --queue-ref, or --local.")
        if args.queue_ref is not None:
            if not QUEUE_REF.fullmatch(args.queue_ref) or ".." in args.queue_ref:
                raise FetchError("Invalid merge queue branch.")
            source = args.queue_ref
        elif args.pull < 1:
            raise FetchError("Invalid pull request number.")
        else:
            source = f"refs/pull/{args.pull}/head"
        remote = args.remote or f"https://github.com/{args.repository}.git"
        base = fetch(args.git_dir, remote, source, args.head, args.base_branch or "", env)
        count = materialize(args.git_dir, args.head, args.destination, env)
    except (FetchError, OSError) as error:
        print(f"Fetch failed: {error}", file=sys.stderr)
        return 1
    print(f"Fetched {count} files.", file=sys.stderr)
    print(f"merge-base={base}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
