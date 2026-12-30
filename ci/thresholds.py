"""Fail a protected change that a maintainer has not approved: the Protected changes check.

A pull request makes a protected change when it lowers or removes a gate threshold, or
changes a protected path. For thresholds, it compares ``ci/gates.toml`` in the pull request
with the default branch's copy. A threshold counts only if the pull request changed it from
the merge base, so a branch that predates a raise on the default branch is not blocked.

The protected paths come from the default branch's ``ci/protected.toml``. A path counts if
the diff from the merge base adds, edits or deletes it, and a rename counts for its old and
its new path. The lockfile counts only when one of its packages changes. A missing, empty
or unreadable list fails the check.

A protected change passes only when a person listed in ``ENGSYS_THRESHOLD_APPROVERS`` has
approved the pull request's current head. A bot's review never counts. A maintainer who
approves after this check failed re-runs it to clear it.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tomllib
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})", re.ASCII)
REPOSITORY = re.compile(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}", re.ASCII)
SHA = re.compile(r"[0-9a-f]{40}", re.ASCII)
API = "https://api.github.com"
PAGE = 100
GATES = "ci/gates.toml"
MAX_GATES = 1024 * 1024
MAX_LOCK = 16 * 1024 * 1024
TREE_ENTRY = re.compile(rb"100(644|755) blob ([0-9a-f]{40})\t([^\x00]+)\x00", re.ASCII)
PART = re.compile(r"[A-Za-z0-9_.-]+", re.ASCII)
Fetch = Callable[[str, str], object]


class ThresholdError(Exception):
    """The thresholds cannot be compared or the approval cannot be checked."""


def thresholds(path: Path) -> dict[str, int] | None:
    """Return the file's thresholds, or None if the file does not exist.

    Each value must be a whole percentage from 1 to 100, the same rule the scoring
    commands apply, so this check never approves a setting they would reject.
    """
    if not path.exists():
        return None
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as error:
        raise ThresholdError(f"{path.name} is not valid TOML.") from error
    table = data.get("thresholds")
    if not isinstance(table, dict):
        raise ThresholdError(f"{path.name} has no [thresholds] table.")
    values: dict[str, int] = {}
    for key, value in table.items():
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 100:
            raise ThresholdError(f"Threshold {key} must be a whole percentage from 1 to 100.")
        values[key] = value
    return values


def lowered(
    trusted: dict[str, int],
    subject: dict[str, int] | None,
    base: dict[str, int] | None = None,
    *,
    compare_base: bool = False,
) -> list[str]:
    """Return the names of thresholds the pull request lowers or removes.

    With ``compare_base``, a threshold whose value the pull request left as it was at the
    merge base is not its change: merging keeps the default branch's value.
    """
    if subject is None:
        if compare_base and base is None:
            return []
        return sorted(trusted)
    names = [key for key, value in trusted.items() if subject.get(key, 0) < value]
    if compare_base:
        before = base or {}
        names = [key for key in names if subject.get(key) != before.get(key)]
    return sorted(names)


def git_environment() -> dict[str, str]:
    """An environment in which no system, global or inherited Git setting applies."""
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ATTR_NOSYSTEM": "1",
    }


def git_output(git_dir: Path, *args: str) -> bytes:
    try:
        result = subprocess.run(  # nosec B603 B607 - fixed git arguments, no shell
            ("git", "--git-dir", str(git_dir), *args),
            env=git_environment(),
            check=True,
            capture_output=True,
        )
    except (OSError, subprocess.CalledProcessError) as error:
        raise ThresholdError(f"git {args[0]} failed.") from error
    return result.stdout


def extract_base(git_dir: Path, commit: str, output: Path) -> bool:
    """Write the merge base's gates.toml to ``output``; False if the base has none."""
    if not SHA.fullmatch(commit):
        raise ThresholdError("The merge base must be a full commit SHA.")
    git_output(git_dir, "cat-file", "-e", f"{commit}^{{commit}}")
    data = blob(git_dir, commit, GATES, MAX_GATES)
    if data is None:
        return False
    descriptor = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(data)
    return True


def blob(git_dir: Path, commit: str, path: str, limit: int) -> bytes | None:
    """Return a regular file's bytes at ``commit``, or None if the commit has no such path."""
    entry = git_output(git_dir, "ls-tree", "-z", "--full-tree", commit, "--", path)
    if not entry:
        return None
    match = TREE_ENTRY.fullmatch(entry)
    if match is None or match.group(3) != path.encode():
        raise ThresholdError(f"{path} at {commit[:12]} is not a regular file.")
    data = git_output(git_dir, "cat-file", "blob", match.group(2).decode("ascii"))
    if len(data) > limit:
        raise ThresholdError(f"{path} at {commit[:12]} is larger than expected.")
    return data


def pattern(text: object) -> str:
    """Return a valid protected path pattern, or raise.

    A pattern is an exact path, a folder followed by ``/**``, or ``**/`` followed by a
    file name. Each part is plain: no other wildcard, no empty part, and no ``.`` or ``..``.
    """
    if not isinstance(text, str):
        raise ThresholdError("A protected path must be a string.")
    body = text
    if body.endswith("/**"):
        body = body[:-3]
    elif body.startswith("**/"):
        body = body[3:]
        if "/" in body:
            raise ThresholdError(f"Protected path {text!r} is not a supported pattern.")
    parts = body.split("/")
    if not all(PART.fullmatch(part) and part not in {".", ".."} for part in parts):
        raise ThresholdError(f"Protected path {text!r} is not a supported pattern.")
    return text


def protected_list(path: Path) -> tuple[list[str], str | None]:
    """Return the protected path patterns and the lockfile path, failing on a bad list."""
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise ThresholdError(f"The trusted {path.name} is missing.") from error
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as error:
        raise ThresholdError(f"{path.name} is not valid TOML.") from error
    table = data.get("protected")
    paths = table.get("paths") if isinstance(table, dict) else None
    if not isinstance(paths, list) or not paths:
        raise ThresholdError(f"{path.name} lists no protected paths.")
    patterns = [pattern(item) for item in paths]
    lock = data.get("lockfile", {})
    if not isinstance(lock, dict):
        raise ThresholdError(f"{path.name} has an invalid [lockfile] table.")
    lockfile = lock.get("path")
    if lockfile is not None:
        if "*" in pattern(lockfile):
            raise ThresholdError(f"{path.name} must name the lockfile by its exact path.")
    return patterns, lockfile


def matches(pattern: str, path: str) -> bool:
    if pattern.endswith("/**"):
        return path.startswith(pattern[:-2])
    if pattern.startswith("**/"):
        return path.rsplit("/", 1)[-1] == pattern[3:]
    return path == pattern


def changed_paths(git_dir: Path, base: str, head: str) -> list[str]:
    """Every path that the diff from ``base`` to ``head`` adds, edits or deletes.

    Rename detection is off, so a renamed file appears as its old and its new path.
    """
    if not SHA.fullmatch(base) or not SHA.fullmatch(head):
        raise ThresholdError("The merge base and head must be full commit SHAs.")
    output = git_output(
        git_dir, "diff", "--no-renames", "--no-ext-diff", "--name-only", "-z", base, head, "--"
    )
    return [name.decode("utf-8", "surrogateescape") for name in output.split(b"\0") if name]


def packages(data: bytes | None, name: str) -> set[str]:
    """The lockfile's package entries, each as canonical JSON, without the project itself."""
    if data is None:
        return set()
    try:
        lock = tomllib.loads(data.decode("utf-8"))
    except (UnicodeError, tomllib.TOMLDecodeError) as error:
        raise ThresholdError(f"{name} is not valid TOML.") from error
    entries = lock.get("package", [])
    if not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries):
        raise ThresholdError(f"{name} has an unexpected package list.")
    project = ({"editable": "."}, {"virtual": "."})
    return {
        json.dumps(entry, sort_keys=True, default=str)
        for entry in entries
        if entry.get("source") not in project
    }


def lock_changes(before: set[str], after: set[str]) -> list[str]:
    """The names of the packages whose entries differ between two lockfiles."""
    return sorted({json.loads(entry).get("name", "?") for entry in before ^ after})


def protected_changes(git_dir: Path, base: str, head: str, listing: Path) -> list[str]:
    """Return the protected changes between ``base`` and ``head``, with a line for each."""
    patterns, lockfile = protected_list(listing)
    paths = changed_paths(git_dir, base, head)
    print(f"Protected paths: {len(paths)} changed files checked against {len(patterns)} patterns.")
    found = [path for path in paths if any(matches(item, path) for item in patterns)]
    if lockfile is not None and lockfile in paths and lockfile not in found:
        before = packages(blob(git_dir, base, lockfile, MAX_LOCK), lockfile)
        after = packages(blob(git_dir, head, lockfile, MAX_LOCK), lockfile)
        names = lock_changes(before, after)
        if names:
            found.append(f"{lockfile} (packages: {', '.join(names)})")
        else:
            print(f"{lockfile}: no package changed.")
    return found


def approvers(text: str) -> set[str]:
    logins = {item.strip().lower() for item in text.split(",") if item.strip()}
    if not logins or not all(LOGIN.fullmatch(login) for login in logins):
        raise ThresholdError("ENGSYS_THRESHOLD_APPROVERS must list maintainer logins.")
    return logins


def github(token: str) -> Fetch:
    def fetch(path: str, query: str) -> object:
        request = urllib.request.Request(
            f"{API}{path}?{query}",
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        with urllib.request.urlopen(request, timeout=30) as response:  # nosec B310
            return json.load(response)

    return fetch


def approved(fetch: Fetch, repository: str, pull: int, head: str, allowed: set[str]) -> bool:
    """True if an allowed login's latest review approves the current head."""
    latest: dict[str, tuple[str, str]] = {}
    page = 1
    while True:
        reviews = fetch(f"/repos/{repository}/pulls/{pull}/reviews", f"per_page={PAGE}&page={page}")
        if not isinstance(reviews, list):
            raise ThresholdError("GitHub returned an unexpected review list.")
        for review in reviews:
            if not isinstance(review, dict) or not isinstance(review.get("user"), dict):
                raise ThresholdError("GitHub returned an unexpected review.")
            if review["user"].get("type") != "User":
                continue
            login = str(review["user"].get("login", "")).lower()
            state = str(review.get("state", ""))
            if state in {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}:
                latest[login] = (state, str(review.get("commit_id", "")))
        if len(reviews) < PAGE:
            break
        page += 1
    return any(latest.get(login) == ("APPROVED", head) for login in allowed)


def check(
    trusted: Path,
    subject: Path,
    environ: Mapping[str, str],
    fetch: Fetch | None = None,
    base: Path | None = None,
    protected: Sequence[str] = (),
) -> int:
    baseline = thresholds(trusted)
    if baseline is None:
        raise ThresholdError(f"The trusted {trusted.name} is missing.")
    before = None if base is None else thresholds(base)
    names = lowered(baseline, thresholds(subject), before, compare_base=base is not None)
    if names:
        print(f"Thresholds lowered or removed: {', '.join(names)}.")
    else:
        print("Thresholds: none lowered.")
    if protected:
        print(f"Protected changes: {', '.join(protected)}.")
    else:
        print("Protected paths: none changed.")
    if not names and not protected:
        return 0
    repository = environ.get("GITHUB_REPOSITORY", "")
    head = environ.get("ENGSYS_HEAD_SHA", "")
    pull = environ.get("ENGSYS_PULL_NUMBER", "")
    if not REPOSITORY.fullmatch(repository) or not SHA.fullmatch(head) or not pull.isdigit():
        raise ThresholdError("Missing or invalid pull request details.")
    allowed = approvers(environ.get("ENGSYS_THRESHOLD_APPROVERS", ""))
    if fetch is None:
        token = environ.get("GITHUB_TOKEN", "")
        if not token:
            raise ThresholdError("GITHUB_TOKEN is required to read the reviews.")
        fetch = github(token)
    if approved(fetch, repository, int(pull), head, allowed):
        print("A maintainer approved the current head: PASS.")
        return 0
    print("A maintainer must approve the current head, then re-run this check.")
    return 1


def main(argv: Sequence[str] | None = None, environ: Mapping[str, str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="thresholds")
    parser.add_argument("--protected", type=Path, help="default branch protected.toml")
    parser.add_argument("--merge-base", metavar="SHA", help="the pull request's merge base")
    parser.add_argument("--trusted", type=Path, help="default branch gates.toml")
    parser.add_argument("--subject", type=Path, help="pull request gates.toml")
    parser.add_argument("--base", type=Path, help="merge base gates.toml, absent if it had none")
    parser.add_argument("--extract-base", metavar="SHA", help="write the merge base's copy")
    parser.add_argument("--git-dir", type=Path, help="the fetched pull request's Git directory")
    parser.add_argument("--output", type=Path, help="where --extract-base writes the copy")
    args = parser.parse_args(argv)
    try:
        if args.extract_base is not None:
            if args.git_dir is None or args.output is None:
                parser.error("--extract-base needs --git-dir and --output")
            found = extract_base(args.git_dir, args.extract_base, args.output)
            print(f"Merge base {GATES}: {'found' if found else 'none'}.")
            return 0
        if args.trusted is None or args.subject is None:
            parser.error("--trusted and --subject are required")
        if args.protected is None or args.git_dir is None or args.merge_base is None:
            parser.error("--protected, --git-dir and --merge-base are required")
        environ = os.environ if environ is None else environ
        head = environ.get("ENGSYS_HEAD_SHA", "")
        changes = protected_changes(args.git_dir, args.merge_base, head, args.protected)
        return check(args.trusted, args.subject, environ, base=args.base, protected=changes)
    except (ThresholdError, OSError, ValueError) as error:
        print(f"Threshold check failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
