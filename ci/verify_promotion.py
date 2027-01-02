"""Verify a promotion pull request and post the check that the deployment branch requires.

A promotion pull request merges the default branch into the deployment branch. This script
runs from the default branch's copy, which GitHub uses for pull_request_target even
when the pull request targets the deployment branch. It runs on a GitHub-hosted runner
and never runs anything from the pull request. It uses only the standard library.

``verify`` reads GitHub with the job's token (actions and contents read). The candidate
passes only if all of these hold:

- the pull request's head is a branch of this repository named after the default branch;
- its head commit is the default branch's current tip;
- the open release pull request is the one that the runs below name, and the deployment
  branch's current commit is the one that they merged with;
- the latest ``pull_request`` run of ``ci.yml`` and the latest ``pull_request_target`` run
  of ``data-checks.yml`` for that exact commit, from this repository's default branch,
  each finished with success on its latest attempt. They are the release pull request's
  own runs: every job of both lanes, full mutation included. No earlier run, such as the
  default branch's push runs, counts;
- every job of each attempt succeeded, the expected jobs are all present, and only a
  mutation job may be skipped.

It writes the result as JSON. It never fails silently: any error becomes a failing result.

The workflow also runs it on ``workflow_run``, when a rerun of either pull request run
starts and when such a run finishes, with that run's commit as the head.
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
FILE_CHECKS = ".github/workflows/data-checks.yml"
API = "https://api.github.com"
PAGE = 100
SHA = re.compile(r"[0-9a-f]{40}", re.ASCII)
REPOSITORY = re.compile(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}", re.ASCII)
BRANCH = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./-]{0,254}", re.ASCII)
# The jobs of a release's run of ci.yml that must all succeed. Its gate checks the run's jobs
# too, but a gate's name can be imitated, so the verifier checks each job itself.
EXPECTED = frozenset(
    {
        "Choose runners",
        "Type check (mypy)",
        "Example configuration check",
        "Unit tests",
        "Coverage threshold",
        "Full mutation test plan",
        "Mutation score threshold",
        "Release tests gate",
    }
)
# The jobs of a release's run of data-checks.yml, the file checks, that must all succeed.
FILE_CHECK_JOBS = frozenset(
    {
        "Choose file check runners",
        "Lint (Ruff)",
        "Format (Ruff)",
        "Security lint (Bandit)",
        "Dependency vulnerabilities (pip-audit)",
        "Secret scan (Gitleaks)",
        "Protected changes",
        "Release file checks gate",
    }
)
# A mutation job is skipped when the plan has no mutants. Mutation score still runs.
MAY_SKIP = re.compile(r"Mutation tests( \(.*\))?")
# Protected changes runs only on a pull request into the default branch, so a release
# skips it, and Release file checks gate allows that skip.
FILE_CHECKS_MAY_SKIP = re.compile(r"Protected changes")
# Each lane's workflow, the event of a release's run of it, its expected jobs, and the jobs
# that may be skipped.
LANES = (
    (WORKFLOW, "pull_request", EXPECTED, MAY_SKIP),
    (FILE_CHECKS, "pull_request_target", FILE_CHECK_JOBS, FILE_CHECKS_MAY_SKIP),
)
Fetch = Callable[[str, Mapping[str, str]], object]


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


def released(fetch: Fetch, repository: str, head: str, default: str, target: str) -> int | None:
    """The number of the open pull request from this repository's default branch into the
    deployment branch with this commit as its head. GitHub allows only one."""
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
            return number(pull, "number")
    return None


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


def latest_run(
    fetch: Fetch,
    repository: str,
    head: str,
    default: str,
    workflow: str = WORKFLOW,
    event: str = "pull_request",
) -> dict[str, object]:
    name = workflow.rsplit("/", 1)[-1]
    runs = pages(
        fetch,
        f"/repos/{repository}/actions/workflows/{name}/runs",
        "workflow_runs",
        {"event": event, "branch": default, "head_sha": head},
    )
    matching = [
        run
        for run in runs
        if run.get("head_sha") == head
        and run.get("event") == event
        and run.get("head_branch") == default
        # A fork's branch may also be named after the default branch.
        and isinstance(source := run.get("head_repository"), dict)
        and str(source.get("full_name", "")).lower() == repository.lower()
        # The workflow runs endpoint may give the path with a ref suffix, such as "@main".
        and str(run.get("path", "")).split("@", 1)[0] == workflow
    ]
    if not matching:
        raise VerifyError(
            f"No pull request run of {name} from {default} for {head[:12]}. The release "
            "pull request starts one when it opens or its head changes."
        )
    return max(matching, key=lambda run: (str(run.get("created_at", "")), number(run, "id")))


def number(item: Mapping[str, object], key: str) -> int:
    value = item.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise VerifyError(f"GitHub returned an unexpected {key}.")
    return value


def job_problems(
    jobs: Sequence[Mapping[str, object]],
    expected: frozenset[str] = EXPECTED,
    may_skip: re.Pattern[str] = MAY_SKIP,
) -> list[str]:
    """What keeps an attempt's jobs from proving the commit, in a stable order."""
    problems = []
    seen = set()
    for job in jobs:
        name, conclusion = str(job.get("name") or ""), str(job.get("conclusion") or "")
        seen.add(name)
        if conclusion == "success" or (conclusion == "skipped" and may_skip.fullmatch(name)):
            continue
        problems.append(f"{name or '(unnamed)'}: {conclusion or 'unfinished'}")
    problems.extend(f"{name}: missing" for name in sorted(expected - seen))
    return problems


def verify(fetch: Fetch, environ: Mapping[str, str]) -> dict[str, object]:
    repository, head, default = candidate(environ)
    branch = mapping(fetch(f"/repos/{repository}/branches/{default}", {}), "branch")
    tip = mapping(branch.get("commit"), "branch").get("sha")
    if tip != head:
        raise VerifyError(f"{head[:12]} is not the tip of {default}. Promote the current tip.")
    target = environ.get("ENGSYS_DEPLOYMENT_BRANCH", "")
    if not BRANCH.fullmatch(target):
        raise VerifyError("Missing or invalid ENGSYS_DEPLOYMENT_BRANCH.")
    pull = released(fetch, repository, head, default, target)
    if pull is None:
        return {
            "conclusion": "skipped",
            "head_sha": head,
            "title": "No release names this commit",
            "summary": f"No open pull request from {default} into {target} has "
            f"{head[:12]} as its head, so no success is posted.",
        }
    # A run tests the merge with the deployment branch as it was when the run started. Its
    # name gives the release pull request and that commit, so a closed release's run, or a
    # run from before the deployment branch moved, never counts.
    deployed = mapping(fetch(f"/repos/{repository}/branches/{target}", {}), "branch")
    commit = mapping(deployed.get("commit"), "branch").get("sha")
    if not isinstance(commit, str) or not SHA.fullmatch(commit):
        raise VerifyError(f"GitHub returned an unexpected commit for {target}.")
    verified = []
    for workflow, event, expected, may_skip in LANES:
        name = workflow.rsplit("/", 1)[-1]
        run = latest_run(fetch, repository, head, default, workflow, event)
        run_id, attempt = number(run, "id"), number(run, "run_attempt")
        if run.get("display_title") != f"Release test of #{pull} against {target} {commit}":
            raise VerifyError(
                f"{name} run {run_id} is not pull request #{pull}'s test of a merge with "
                f"{target}'s current commit. Push to {default}, or close and reopen the "
                "release pull request, to start a new run."
            )
        if run.get("status") != "completed" or run.get("conclusion") != "success":
            raise VerifyError(
                f"{name} run {run_id} is {run.get('status')}, "
                f"{run.get('conclusion') or 'no result'}."
            )
        jobs = pages(
            fetch,
            f"/repos/{repository}/actions/runs/{run_id}/attempts/{attempt}/jobs",
            "jobs",
            {},
        )
        problems = job_problems(jobs, expected, may_skip)
        if problems:
            raise VerifyError(f"{name} run {run_id} attempt {attempt}: " + "; ".join(problems))
        verified.append(f"{name} run {run_id}, attempt {attempt}: {len(jobs)} jobs")
    return {
        "conclusion": "success",
        "head_sha": head,
        "title": f"{default} at {head[:12]} passed both lanes",
        "summary": "Verified the release's " + "; ".join(verified) + ".",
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
) -> int:
    parser = argparse.ArgumentParser(prog="verify_promotion")
    parser.add_argument("action", choices=["verify", "post"])
    parser.add_argument("--result", type=Path, required=True, help="the result JSON file")
    args = parser.parse_args(argv)
    environ = os.environ if environ is None else environ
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
