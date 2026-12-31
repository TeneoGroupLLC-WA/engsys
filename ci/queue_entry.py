"""Name the pull request that a merge queue run tests, and check the queue commit.

A merge queue tests each queued pull request as a ``merge_group`` run of a queue commit.
That run has no pull request in its event, so the Protected changes check cannot read one.
This script finds the pull request from the queue branch's name and checks, with GitHub's
API, that the pull request is open and targets the default branch, and that the queue
commit is a merge whose second parent is the pull request's current head. The queue must
use merge commits. It prints ``pull=`` and ``head=`` lines for ``$GITHUB_OUTPUT``, so the
check can then judge that head and its approvals exactly as on the pull request.

It uses only the standard library and runs with ``python3 -I`` from the default branch.
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.request
from collections.abc import Callable, Mapping

REPOSITORY = re.compile(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}", re.ASCII)
SHA = re.compile(r"[0-9a-f]{40}", re.ASCII)
QUEUE_REF = re.compile(r"refs/heads/gh-readonly-queue/(.+)/pr-([1-9][0-9]{0,9})-([0-9a-f]{40})")
API = "https://api.github.com"
Fetch = Callable[[str], object]


class QueueError(Exception):
    """The queue run does not name one open pull request whose head it merges."""


def github(token: str) -> Fetch:
    def fetch(path: str) -> object:
        request = urllib.request.Request(
            f"{API}{path}",
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        with urllib.request.urlopen(request, timeout=30) as response:  # nosec B310
            return json.load(response)

    return fetch


def field(data: object, *keys: str) -> str:
    """Return a nested string field, or raise if any level is missing."""
    for key in keys:
        if not isinstance(data, dict):
            raise QueueError(f"GitHub returned no {'.'.join(keys)}.")
        data = data.get(key)
    if not isinstance(data, str):
        raise QueueError(f"GitHub returned no {'.'.join(keys)}.")
    return data


def entry(environ: Mapping[str, str], fetch: Fetch) -> tuple[int, str]:
    """Return the queued pull request's number and the head commit that the queue merges."""
    repository = environ.get("GITHUB_REPOSITORY", "")
    default = environ.get("ENGSYS_DEFAULT_BRANCH", "")
    queue_sha = environ.get("ENGSYS_QUEUE_SHA", "")
    if not REPOSITORY.fullmatch(repository) or not default or not SHA.fullmatch(queue_sha):
        raise QueueError("Missing or invalid repository, default branch or queue commit.")
    match = QUEUE_REF.fullmatch(environ.get("ENGSYS_QUEUE_REF", ""))
    if match is None or match.group(1) != default:
        raise QueueError("The queue branch is not a merge queue branch of the default branch.")
    pull = int(match.group(2))
    request = fetch(f"/repos/{repository}/pulls/{pull}")
    if field(request, "state") != "open":
        raise QueueError(f"Pull request #{pull} is not open.")
    if field(request, "base", "ref") != default:
        raise QueueError(f"Pull request #{pull} does not target the default branch.")
    head = field(request, "head", "sha")
    commit = fetch(f"/repos/{repository}/commits/{queue_sha}")
    parents = commit.get("parents") if isinstance(commit, dict) else None
    if not isinstance(parents, list) or len(parents) != 2:
        raise QueueError("The queue commit is not a merge commit. Use merge commits in the queue.")
    if field(parents[1], "sha") != head:
        raise QueueError(f"The queue commit does not merge the current head of #{pull}.")
    return pull, head


def main(environ: Mapping[str, str] | None = None, fetch: Fetch | None = None) -> int:
    environ = os.environ if environ is None else environ
    try:
        if fetch is None:
            token = environ.get("GITHUB_TOKEN", "")
            if not token:
                raise QueueError("GITHUB_TOKEN is required to read the pull request.")
            fetch = github(token)
        pull, head = entry(environ, fetch)
    except (QueueError, OSError, ValueError) as error:
        print(f"Queue check failed: {error}", file=sys.stderr)
        return 1
    print(f"pull={pull}")
    print(f"head={head}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
