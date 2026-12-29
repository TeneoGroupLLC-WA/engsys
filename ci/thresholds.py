"""Fail a pull request that lowers or removes a gate threshold, unless a maintainer approved it.

It compares ``ci/gates.toml`` in the pull request with the default branch's copy. A
threshold counts only if the pull request changed it from the merge base, so a branch that
predates a raise on the default branch is not blocked. If a changed threshold is lower than
the default branch's or missing, it passes only when a maintainer listed in
``ENGSYS_THRESHOLD_APPROVERS`` has approved the pull request's current head. A maintainer
who approves after this check failed re-runs it to clear it.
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
TREE_ENTRY = re.compile(rb"100(644|755) blob ([0-9a-f]{40})\tci/gates\.toml\n?", re.ASCII)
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
    entry = git_output(git_dir, "ls-tree", "--full-tree", commit, "--", GATES)
    if not entry:
        return False
    match = TREE_ENTRY.fullmatch(entry)
    if match is None:
        raise ThresholdError(f"{GATES} at the merge base is not a regular file.")
    data = git_output(git_dir, "cat-file", "blob", match.group(2).decode("ascii"))
    if len(data) > MAX_GATES:
        raise ThresholdError(f"{GATES} at the merge base is larger than expected.")
    descriptor = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(data)
    return True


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
) -> int:
    baseline = thresholds(trusted)
    if baseline is None:
        raise ThresholdError(f"The trusted {trusted.name} is missing.")
    before = None if base is None else thresholds(base)
    names = lowered(baseline, thresholds(subject), before, compare_base=base is not None)
    if not names:
        print("Thresholds: none lowered.")
        return 0
    print(f"Thresholds lowered or removed: {', '.join(names)}.")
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
        environ = os.environ if environ is None else environ
        return check(args.trusted, args.subject, environ, base=args.base)
    except (ThresholdError, OSError, ValueError) as error:
        print(f"Threshold check failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
