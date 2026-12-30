"""Verify a promotion pull request and post the check that the deployment branch requires.

A promotion pull request merges the default branch into the deployment branch. This script
runs from the default branch's copy, which GitHub uses for pull_request_target even
when the pull request targets the deployment branch. It runs on a GitHub-hosted runner
and never runs anything from the pull request. It uses only the standard library.

``verify`` reads GitHub with the job's token (actions and contents read). The candidate
passes only if all of these hold:

- the pull request's head is a branch of this repository named after the default branch;
- its head commit is the default branch's current tip;
- the latest ``push`` run of ``ci.yml`` on the default branch for that exact commit
  finished with success on its latest attempt, every job of that attempt succeeded, and
  the expected jobs are all present, except the mutation jobs, which a push skips;
- the latest ``workflow_dispatch`` run of ``ci.yml`` for that commit, the release's full
  mutation run, did the same with every expected job present and none skipped. It
  scores the whole package and compares it with the last release.

``dispatch`` starts that run for a release pull request whose head is the default
branch's tip, unless a run for the commit already exists. It uses the promotion App's
token, so the run's completion starts this workflow again.

It writes the result as JSON. It never fails silently: any error becomes a failing result.

The workflow also runs it on ``workflow_run``, when a rerun of the default branch's push
run of ``ci.yml`` starts and when such a run finishes, with that run's commit as the head.
It reads the latest attempt each time, so a rerun that is still running or that failed
turns an earlier success on the commit into a failure. On any event but
``pull_request_target``, a success counts only while an open pull request from the
default branch into the deployment branch has that commit as its head. Without one, the
result is ``skipped`` and nothing is posted, so a commit that no release names never gets
a success. A failure is always posted.

``post`` reads that result and posts it as the check run, with the promotion App's
short-lived token. A missing or unreadable result is posted as a failure.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

CHECK = "engsys / main CI verified"
WORKFLOW = ".github/workflows/ci.yml"
API = "https://api.github.com"
PAGE = 100
SHA = re.compile(r"[0-9a-f]{40}", re.ASCII)
REPOSITORY = re.compile(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}", re.ASCII)
BRANCH = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./-]{0,254}", re.ASCII)
# The jobs of a run of ci.yml that must all succeed. Its gate checks the run's jobs too,
# but a gate's name can be imitated, so the verifier checks each job itself.
EXPECTED = frozenset(
    {
        "Choose runners",
        "Lint (Ruff)",
        "Format (Ruff)",
        "Security lint (Bandit)",
        "Dependency vulnerabilities (pip-audit)",
        "Secret scan (Gitleaks)",
        "Type check (mypy)",
        "Example configuration check",
        "Unit tests",
        "Coverage threshold",
        "Mutation test plan",
        "Mutation score threshold",
        "Mutation regression",
        "Tests and quality gate",
    }
)
# A push to the default branch runs no mutation: the release's full run does it.
PUSH_SKIPS = re.compile(r"Mutation (test plan|tests( \(.*\))?|score threshold|regression)")
# The full run has mutants in every part and compares with the last release.
FULL_SKIPS = re.compile(r"(?!)")
Fetch = Callable[[str, Mapping[str, str]], object]
Send = Callable[[str, Mapping[str, object], str], None]


class VerifyError(Exception):
    """The candidate cannot be verified."""


def github(token: str) -> Fetch:
    def fetch(path: str, query: Mapping[str, str]) -> object:
        url = f"{API}{path}"
        if query:
            url += "?" + urllib.parse.urlencode(query)
        request = urllib.request.Request(
            url,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        with urllib.request.urlopen(request, timeout=30) as response:  # nosec B310
            return json.load(response)

    return fetch


def mapping(value: object, what: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise VerifyError(f"GitHub returned an unexpected {what}.")
    return value


def pages(fetch: Fetch, path: str, key: str, query: Mapping[str, str]) -> list[dict[str, object]]:
    """Every item of a paginated list."""
    items: list[dict[str, object]] = []
    page = 1
    while True:
        data = mapping(fetch(path, {**query, "per_page": str(PAGE), "page": str(page)}), key)
        batch = data.get(key)
        if not isinstance(batch, list):
            raise VerifyError(f"GitHub returned an unexpected {key} list.")
        items.extend(mapping(item, key) for item in batch)
        if len(batch) < PAGE:
            return items
        page += 1


def pulls(fetch: Fetch, path: str, query: Mapping[str, str]) -> list[dict[str, object]]:
    """Every pull request of a paginated list, which GitHub returns as a bare array."""
    items: list[dict[str, object]] = []
    page = 1
    while True:
        batch = fetch(path, {**query, "per_page": str(PAGE), "page": str(page)})
        if not isinstance(batch, list):
            raise VerifyError("GitHub returned an unexpected pull request list.")
        items.extend(mapping(item, "pull request") for item in batch)
        if len(batch) < PAGE:
            return items
        page += 1


def released(fetch: Fetch, repository: str, head: str, default: str, target: str) -> bool:
    """Whether an open pull request from this repository's default branch into the
    deployment branch has this commit as its head."""
    owner = repository.split("/", 1)[0]
    for pull in pulls(
        fetch,
        f"/repos/{repository}/pulls",
        {"state": "open", "base": target, "head": f"{owner}:{default}"},
    ):
        source = mapping(pull.get("head"), "pull request")
        base = mapping(pull.get("base"), "pull request")
        repo = mapping(source.get("repo"), "pull request")
        if (
            source.get("sha") == head
            and source.get("ref") == default
            and str(repo.get("full_name", "")).lower() == repository.lower()
            and base.get("ref") == target
        ):
            return True
    return False


def candidate(environ: Mapping[str, str]) -> tuple[str, str, str]:
    """Return (repository, head SHA, default branch) after checking the pull request's head."""
    repository = environ.get("GITHUB_REPOSITORY", "")
    head = environ.get("ENGSYS_HEAD_SHA", "")
    default = environ.get("ENGSYS_DEFAULT_BRANCH", "")
    if not REPOSITORY.fullmatch(repository):
        raise VerifyError("Missing or invalid GITHUB_REPOSITORY.")
    if not SHA.fullmatch(head):
        raise VerifyError("Missing or invalid ENGSYS_HEAD_SHA.")
    if not BRANCH.fullmatch(default):
        raise VerifyError("Missing or invalid ENGSYS_DEFAULT_BRANCH.")
    if environ.get("ENGSYS_HEAD_REPOSITORY", "").lower() != repository.lower():
        raise VerifyError("The pull request's head is not a branch of this repository.")
    if environ.get("ENGSYS_HEAD_REF", "") != default:
        raise VerifyError(f"The pull request's head branch is not {default}.")
    return repository, head, default


def runs_for(
    fetch: Fetch, repository: str, head: str, default: str, event: str
) -> list[dict[str, object]]:
    runs = pages(
        fetch,
        f"/repos/{repository}/actions/workflows/ci.yml/runs",
        "workflow_runs",
        {"event": event, "branch": default, "head_sha": head},
    )
    return [
        run
        for run in runs
        if run.get("head_sha") == head
        and run.get("event") == event
        and run.get("head_branch") == default
        # The workflow runs endpoint may give the path with a ref suffix, such as "@main".
        and str(run.get("path", "")).split("@", 1)[0] == WORKFLOW
    ]


def latest_run(
    fetch: Fetch, repository: str, head: str, default: str, event: str = "push"
) -> dict[str, object]:
    matching = runs_for(fetch, repository, head, default, event)
    if not matching:
        raise VerifyError(f"No {event} run of ci.yml on {default} for {head[:12]}.")
    return max(matching, key=lambda run: (str(run.get("created_at", "")), number(run, "id")))


def number(item: Mapping[str, object], key: str) -> int:
    value = item.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise VerifyError(f"GitHub returned an unexpected {key}.")
    return value


def job_problems(
    jobs: Sequence[Mapping[str, object]], skips: re.Pattern[str] = PUSH_SKIPS
) -> list[str]:
    """What keeps an attempt's jobs from proving the commit, in a stable order."""
    problems = []
    seen = set()
    for job in jobs:
        name, conclusion = str(job.get("name") or ""), str(job.get("conclusion") or "")
        seen.add(name)
        if conclusion == "success" or (conclusion == "skipped" and skips.fullmatch(name)):
            continue
        problems.append(f"{name or '(unnamed)'}: {conclusion or 'unfinished'}")
    problems.extend(
        f"{name}: missing" for name in sorted(EXPECTED - seen) if not skips.fullmatch(name)
    )
    return problems


def check_run_jobs(
    fetch: Fetch, repository: str, run: Mapping[str, object], skips: re.Pattern[str]
) -> tuple[int, int, int]:
    """Raise unless the run and every job of its latest attempt succeeded."""
    run_id, attempt = number(run, "id"), number(run, "run_attempt")
    if run.get("status") != "completed" or run.get("conclusion") != "success":
        raise VerifyError(
            f"ci.yml run {run_id} is {run.get('status')}, {run.get('conclusion') or 'no result'}."
        )
    jobs = pages(
        fetch,
        f"/repos/{repository}/actions/runs/{run_id}/attempts/{attempt}/jobs",
        "jobs",
        {},
    )
    problems = job_problems(jobs, skips)
    if problems:
        raise VerifyError(f"ci.yml run {run_id} attempt {attempt}: " + "; ".join(problems))
    return run_id, attempt, len(jobs)


def verify(fetch: Fetch, environ: Mapping[str, str]) -> dict[str, object]:
    repository, head, default = candidate(environ)
    branch = mapping(fetch(f"/repos/{repository}/branches/{default}", {}), "branch")
    tip = mapping(branch.get("commit"), "branch").get("sha")
    if tip != head:
        raise VerifyError(f"{head[:12]} is not the tip of {default}. Promote the current tip.")
    push = check_run_jobs(
        fetch, repository, latest_run(fetch, repository, head, default), PUSH_SKIPS
    )
    try:
        manual = latest_run(fetch, repository, head, default, "workflow_dispatch")
    except VerifyError as error:
        raise VerifyError(
            f"No full mutation run of ci.yml for {head[:12]} yet. The release pull request "
            "starts one when it opens or its head changes."
        ) from error
    full = check_run_jobs(fetch, repository, manual, FULL_SKIPS)
    if environ.get("GITHUB_EVENT_NAME", "") != "pull_request_target":
        target = environ.get("ENGSYS_DEPLOYMENT_BRANCH", "")
        if not BRANCH.fullmatch(target):
            raise VerifyError("Missing or invalid ENGSYS_DEPLOYMENT_BRANCH.")
        if not released(fetch, repository, head, default, target):
            return {
                "conclusion": "skipped",
                "head_sha": head,
                "title": "No release names this commit",
                "summary": f"No open pull request from {default} into {target} has "
                f"{head[:12]} as its head, so no success is posted.",
            }
    return {
        "conclusion": "success",
        "head_sha": head,
        "title": f"{default} at {head[:12]} passed ci.yml",
        "summary": f"Verified ci.yml push run {push[0]}, attempt {push[1]}: {push[2]} jobs, "
        f"and full mutation run {full[0]}, attempt {full[1]}: {full[2]} jobs.",
    }


def result_for(fetch: Fetch | None, environ: Mapping[str, str]) -> dict[str, object]:
    """The verification result; any error becomes a failure that says why."""
    head = environ.get("ENGSYS_HEAD_SHA", "")
    try:
        if fetch is None:
            token = environ.get("GITHUB_TOKEN", "")
            if not token:
                raise VerifyError("GITHUB_TOKEN is required to read the runs.")
            fetch = github(token)
        return verify(fetch, environ)
    except (VerifyError, OSError, ValueError) as error:
        return {
            "conclusion": "failure",
            "head_sha": head,
            "title": "The candidate is not verified",
            "summary": str(error),
        }


def check_run(result: object, head: str) -> dict[str, object]:
    """The check run to post. Anything but a well-formed success for this head fails."""
    ok = (
        isinstance(result, dict)
        and result.get("conclusion") == "success"
        and result.get("head_sha") == head
        and isinstance(result.get("title"), str)
        and isinstance(result.get("summary"), str)
    )
    if ok:
        assert isinstance(result, dict)
        title, summary, conclusion = result["title"], result["summary"], "success"
    elif isinstance(result, dict) and isinstance(result.get("summary"), str):
        title, summary, conclusion = "The candidate is not verified", result["summary"], "failure"
    else:
        title, summary = "The candidate is not verified", "Verification did not finish."
        conclusion = "failure"
    return {
        "name": CHECK,
        "head_sha": head,
        "status": "completed",
        "conclusion": conclusion,
        "output": {"title": str(title)[:200], "summary": str(summary)[:60000]},
    }


def start_full_run(fetch: Fetch, environ: Mapping[str, str], send: Send) -> str:
    """Start the release's full run of ci.yml, unless the head has one or is not the tip."""
    repository, head, default = candidate(environ)
    branch = mapping(fetch(f"/repos/{repository}/branches/{default}", {}), "branch")
    if mapping(branch.get("commit"), "branch").get("sha") != head:
        return f"{head[:12]} is not the tip of {default}, so no full run is started."
    if runs_for(fetch, repository, head, default, "workflow_dispatch"):
        return f"A full run of ci.yml for {head[:12]} exists already. Rerun it to retry."
    token = environ.get("ENGSYS_PROMOTION_TOKEN", "")
    if not token:
        raise VerifyError("ENGSYS_PROMOTION_TOKEN is required to start the full run.")
    send(f"/repos/{repository}/actions/workflows/ci.yml/dispatches", {"ref": default}, token)
    return f"Started the full run of ci.yml on {default} for {head[:12]}."


def send_request(path: str, body: Mapping[str, object], token: str) -> None:
    request = urllib.request.Request(
        f"{API}{path}",
        data=json.dumps(body).encode(),
        method="POST",
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    with urllib.request.urlopen(request, timeout=30):  # nosec B310
        pass


def post(body: Mapping[str, object], repository: str, token: str) -> None:
    request = urllib.request.Request(
        f"{API}/repos/{repository}/check-runs",
        data=json.dumps(body).encode(),
        method="POST",
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    with urllib.request.urlopen(request, timeout=30):  # nosec B310
        pass


def main(
    argv: Sequence[str] | None = None,
    environ: Mapping[str, str] | None = None,
    fetch: Fetch | None = None,
    send: Callable[[Mapping[str, object], str, str], None] = post,
    request: Send = send_request,
) -> int:
    parser = argparse.ArgumentParser(prog="verify_promotion")
    parser.add_argument("action", choices=["verify", "post", "dispatch"])
    parser.add_argument("--result", type=Path, help="the result JSON file")
    args = parser.parse_args(argv)
    environ = os.environ if environ is None else environ
    if args.action == "dispatch":
        try:
            if fetch is None:
                fetch = github(environ.get("ENGSYS_PROMOTION_TOKEN", ""))
            print(start_full_run(fetch, environ, request))
        except (VerifyError, OSError, ValueError) as error:
            print(f"Starting the full run failed: {error}", file=sys.stderr)
            return 1
        return 0
    if args.result is None:
        parser.error("--result is required")
    if args.action == "verify":
        verified = result_for(fetch, environ)
        args.result.write_text(json.dumps(verified), encoding="utf-8")
        print(f"{CHECK}: {verified['conclusion']}. {verified['summary']}")
        return 0
    head = environ.get("ENGSYS_HEAD_SHA", "")
    repository = environ.get("GITHUB_REPOSITORY", "")
    token = environ.get("ENGSYS_PROMOTION_TOKEN", "")
    if not SHA.fullmatch(head) or not REPOSITORY.fullmatch(repository) or not token:
        print("Cannot post: the head, repository or promotion token is missing.", file=sys.stderr)
        return 1
    try:
        stored: object = json.loads(args.result.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        stored = None
    if (
        isinstance(stored, dict)
        and stored.get("conclusion") == "skipped"
        and stored.get("head_sha") == head
    ):
        print(f"Not posting {CHECK}: {stored.get('summary')}")
        return 0
    body = check_run(stored, head)
    try:
        send(body, repository, token)
    except OSError as error:
        print(f"Posting {CHECK} failed: {error}", file=sys.stderr)
        return 1
    print(f"Posted {CHECK}: {body['conclusion']}.")
    return 0 if body["conclusion"] == "success" else 1


if __name__ == "__main__":
    raise SystemExit(main())
