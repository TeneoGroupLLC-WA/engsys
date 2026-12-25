"""Fail a pull request that lowers or removes a gate threshold, unless a maintainer approved it.

It compares ``ci/gates.toml`` in the pull request with the default branch's copy. If a
threshold is lower or missing, it passes only when a maintainer listed in
``ENGSYS_THRESHOLD_APPROVERS`` has approved the pull request's current head. A maintainer
who approves after this check failed re-runs it to clear it.
"""

from __future__ import annotations

import argparse
import json
import os
import re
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


def lowered(trusted: dict[str, int], subject: dict[str, int] | None) -> list[str]:
    """Return the names of thresholds the pull request lowers or removes."""
    if subject is None:
        return sorted(trusted)
    return sorted(key for key, value in trusted.items() if subject.get(key, 0) < value)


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
) -> int:
    baseline = thresholds(trusted)
    if baseline is None:
        raise ThresholdError(f"The trusted {trusted.name} is missing.")
    names = lowered(baseline, thresholds(subject))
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
    parser.add_argument("--trusted", type=Path, required=True, help="default branch gates.toml")
    parser.add_argument("--subject", type=Path, required=True, help="pull request gates.toml")
    args = parser.parse_args(argv)
    try:
        return check(args.trusted, args.subject, os.environ if environ is None else environ)
    except (ThresholdError, OSError, ValueError) as error:
        print(f"Threshold check failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
