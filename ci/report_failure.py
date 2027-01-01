"""Keep one open issue for each type of failed check on the default branch.

It reads GitHub's records of one finished run of ci.yml: the run and its jobs. For each
type of failure, a failed job opens an issue or adds to the open one, and a run that passes
those jobs closes it. The rules are under "When something fails" in docs/pipeline.md. It
runs no code from the run that it reports, and puts no log text in an issue.
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

API = "https://api.github.com"
AUTHOR = "github-actions[bot]"
PAGE = 100
BAD = frozenset({"failure", "timed_out", "cancelled", "startup_failure"})
MERGE = re.compile(r"Merge pull request #(\d+) ", re.ASCII)
LAST_FAILED = re.compile(r"<!-- engsys-run:(\d+) -->", re.ASCII)
SHARD = "Mutation tests"

Send = Callable[[str, str, object], Any]


@dataclass(frozen=True)
class Kind:
    """One type of failure: its jobs, the events that check it and its issue's label."""

    name: str
    title: str
    jobs: tuple[str, ...]
    events: tuple[str, ...]
    label: str


KINDS = (
    Kind(
        "tests",
        "main: build or tests fail",
        (
            "Choose runners",
            "Type check (mypy)",
            "Example configuration check",
            "Unit tests",
            "Coverage threshold",
        ),
        ("push", "schedule", "workflow_dispatch"),
        "priority: critical",
    ),
    Kind(
        "mutation",
        "main: the mutation score check fails",
        ("Mutation test plan", "Mutation score threshold"),
        # A push to main runs no mutation.
        ("schedule", "workflow_dispatch"),
        "severity: high",
    ),
)


def pages(send: Send, path: str, key: str | None = None) -> list[dict[str, Any]]:
    """Return every item of a list, which GitHub may wrap in an object under ``key``."""
    items: list[dict[str, Any]] = []
    page = 1
    while True:
        joint = "&" if "?" in path else "?"
        reply = send("GET", f"{path}{joint}per_page={PAGE}&page={page}", None)
        batch = reply[key] if key else reply
        items.extend(batch)
        if len(batch) < PAGE:
            return items
        page += 1


def outcome(kind: Kind, run: dict[str, Any], jobs: list[dict[str, Any]]) -> tuple[str, list[str]]:
    """Return "fail", "pass" or "unknown" for one type, with the names of the failed jobs."""
    if run["event"] not in kind.events:
        return "unknown", []
    # A run that never started has no jobs to name.
    if kind.name == "tests" and run["conclusion"] == "startup_failure":
        return "fail", ["the run did not start"]
    mine = [
        job
        for job in jobs
        if job["name"] in kind.jobs or (kind.name == "mutation" and job["name"].startswith(SHARD))
    ]
    failed = sorted(job["name"] for job in mine if job["conclusion"] in BAD)
    if failed:
        return "fail", failed
    passed = {job["name"] for job in mine if job["conclusion"] == "success"}
    return ("pass" if passed.issuperset(kind.jobs) else "unknown"), []


def since_last_pass(send: Send, repository: str, run: dict[str, Any]) -> list[str]:
    """Say which run of this event last passed, and what merged after it."""
    query = urllib.parse.urlencode(
        {"branch": run["head_branch"], "event": run["event"], "status": "success", "per_page": 1}
    )
    try:
        runs = send("GET", f"/repos/{repository}/actions/workflows/ci.yml/runs?{query}", None)[
            "workflow_runs"
        ]
        if not runs:
            return ["Last run that passed: none found."]
        last = runs[0]
        compared = send(
            "GET", f"/repos/{repository}/compare/{last['head_sha']}...{run['head_sha']}", None
        )
        merged = [
            f"#{match[1]}"
            for commit in compared["commits"]
            if (match := MERGE.match(commit["commit"]["message"]))
        ]
        lines = [f"Last run that passed: {last['html_url']} at {last['head_sha']}."]
        lines.append(f"Pull requests merged since then: {', '.join(merged) or 'none found'}.")
        if compared["total_commits"] > len(compared["commits"]):
            lines.append("That list is incomplete: there are too many commits to read.")
        return lines
    except (OSError, ValueError, KeyError, TypeError):
        # The failure is still reported when its history cannot be read.
        return ["The last run that passed could not be read."]


def open_issues(send: Send, repository: str, kind: Kind) -> list[dict[str, Any]]:
    """Return the open issues that this workflow made for one type, never another account's."""
    query = urllib.parse.urlencode({"state": "open", "creator": AUTHOR})
    marker = f"<!-- engsys-failure:{kind.name} -->"
    return [
        issue
        for issue in pages(send, f"/repos/{repository}/issues?{query}")
        if "pull_request" not in issue
        and issue["user"]["login"] == AUTHOR
        and marker in (issue["body"] or "")
    ]


def last_failed(issue: dict[str, Any]) -> int | None:
    match = LAST_FAILED.search(issue["body"])
    return int(match[1]) if match else None


def report(send: Send, repository: str, run_id: str) -> list[str]:
    """Open, update or close the issues for one finished run, and say what was done."""
    run = send("GET", f"/repos/{repository}/actions/runs/{run_id}", None)
    jobs = pages(
        send,
        f"/repos/{repository}/actions/runs/{run_id}/attempts/{run['run_attempt']}/jobs",
        "jobs",
    )
    done = []
    for kind in KINDS:
        result, failed = outcome(kind, run, jobs)
        if result == "unknown":
            continue
        issues = open_issues(send, repository, kind)
        number = run["run_number"]
        if result == "pass":
            for issue in issues:
                recorded = last_failed(issue)
                # An older run, or its rerun, says nothing about a newer failure.
                if recorded is None or number < recorded:
                    continue
                path = f"/repos/{repository}/issues/{issue['number']}"
                note = f"It passes again at {run['head_sha']}: {run['html_url']}"
                send("POST", f"{path}/comments", {"body": note})
                send("PATCH", path, {"state": "closed", "state_reason": "completed"})
                done.append(f"closed #{issue['number']}")
            continue
        lines = [
            f"Commit: {run['head_sha']}",
            f"Run: {run['html_url']}",
            f"Failed: {', '.join(failed)}",
            *since_last_pass(send, repository, run),
        ]
        latest = max([number, *(last_failed(issue) or 0 for issue in issues[:1])])
        body = "\n".join(
            [f"<!-- engsys-failure:{kind.name} -->", f"<!-- engsys-run:{latest} -->", *lines]
        )
        if not issues:
            created = send(
                "POST",
                f"/repos/{repository}/issues",
                {"title": kind.title, "body": body, "labels": [kind.label]},
            )
            done.append(f"opened #{created['number']}")
            continue
        path = f"/repos/{repository}/issues/{issues[0]['number']}"
        # The newer run's number goes in first, so a failed comment cannot lose it.
        send("PATCH", path, {"body": body})
        send("POST", f"{path}/comments", {"body": "\n".join(["It failed again.", *lines])})
        done.append(f"updated #{issues[0]['number']}")
    return done


def github(token: str) -> Send:
    def send(method: str, path: str, payload: object) -> object:
        request = urllib.request.Request(
            f"{API}{path}",
            data=None if payload is None else json.dumps(payload).encode(),
            method=method,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        with urllib.request.urlopen(request, timeout=30) as response:  # nosec B310
            return json.load(response)

    return send


def main() -> int:
    try:
        send = github(os.environ["GITHUB_TOKEN"])
        done = report(send, os.environ["GITHUB_REPOSITORY"], os.environ["ENGSYS_RUN_ID"])
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"The run could not be reported: {type(error).__name__}.", file=sys.stderr)
        return 1
    print("Issues: " + (", ".join(done) or "no change"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
