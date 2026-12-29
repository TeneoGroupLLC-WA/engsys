"""Choose the runner for each lane of a workflow run.

This script is the routing guard of the CI/CD guidance. It uses only the
standard library, so a workflow can run it from the default branch's checkout
with ``python3 -I`` and without installing anything. It reads the event context
and Actions variables from the environment, and prints ``key=value`` lines for
``$GITHUB_OUTPUT``. Workflows pass event fields through ``env:``, never by
expanding them inside a shell step. Any missing or invalid setting that a
chosen route needs stops the run.
"""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Mapping

LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}", re.ASCII)
GROUP = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,62}", re.ASCII)
# A pinned x86-64 Ubuntu image, never a floating or self-hosted label. It stands in for
# the host and VM pools, which are Linux on x86-64, so their pinned tools run on it.
HOSTED = re.compile(r"ubuntu-[0-9]{2}\.[0-9]{2}", re.ASCII)
BRANCH = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./+-]{0,254}", re.ASCII)
EVENT = re.compile(r"[a-z_]+", re.ASCII)
COUNT = re.compile(r"[1-9][0-9]{0,17}", re.ASCII)
REPOSITORY = re.compile(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}", re.ASCII)
REVIEWED_EVENTS = frozenset({"push", "schedule", "workflow_dispatch"})
PULL_REQUEST_EVENTS = frozenset({"pull_request", "pull_request_target"})
MATRIX_LIMIT = 256
HOST = ("ENGSYS_RUNNER_LABEL", "ENGSYS_GITHUB_RUNNER_GROUP")
VM = ("ENGSYS_VM_LABEL", "ENGSYS_VM_RUNNER_GROUP")


class RouteError(Exception):
    """A setting the route needs is missing or invalid."""


def flag(values: Mapping[str, str], name: str) -> bool:
    value = values.get(name, "")
    if value == "":
        return False
    if value == "true":
        return True
    raise RouteError(f"{name} must be absent or true.")


def count(values: Mapping[str, str], name: str, *, limit: int | None = None) -> int:
    text = values.get(name, "")
    if not COUNT.fullmatch(text):
        raise RouteError(f"{name} must be a positive whole number.")
    number = int(text)
    if limit is not None and number > limit:
        raise RouteError(f"{name} must be at most {limit}.")
    return number


def pool(values: Mapping[str, str], names: tuple[str, str]) -> tuple[str, str] | None:
    """Return a pool's (label, group), or None if the repository does not use it."""
    label_name, group_name = names
    label = values.get(label_name, "")
    group = values.get(group_name, "")
    if not label and not group:
        return None
    if not LABEL.fullmatch(label):
        raise RouteError(f"Missing or invalid {label_name}.")
    if not GROUP.fullmatch(group):
        raise RouteError(f"Missing or invalid {group_name}.")
    return label, group


def selector(chosen: tuple[str, str] | None, names: tuple[str, str]) -> str:
    if chosen is None:
        raise RouteError(f"This run needs {names[0]} and {names[1]}.")
    label, group = chosen
    return json.dumps({"group": group, "labels": label})


def hosted(values: Mapping[str, str], *, required: bool) -> str | None:
    label = values.get("ENGSYS_HOSTED_LABEL", "")
    if not label and not required:
        return None
    if not HOSTED.fullmatch(label):
        raise RouteError("ENGSYS_HOSTED_LABEL must name a pinned x86-64 Ubuntu image.")
    return json.dumps(label)


def allowed_events(values: Mapping[str, str]) -> frozenset[str]:
    events = frozenset(item.strip() for item in values.get("ENGSYS_ALLOWED_EVENTS", "").split(","))
    events -= {""}
    if not events or not all(EVENT.fullmatch(event) for event in events):
        raise RouteError("ENGSYS_ALLOWED_EVENTS must list the workflow's events.")
    return events


def default_branch(values: Mapping[str, str]) -> str:
    branch = values.get("ENGSYS_DEFAULT_BRANCH", "")
    parts = branch.split("/")
    if (
        not BRANCH.fullmatch(branch)
        or ".." in branch
        or branch.endswith((".", ".lock"))
        or any(not part or part.startswith(".") for part in parts)
    ):
        raise RouteError("Missing or invalid ENGSYS_DEFAULT_BRANCH.")
    return branch


def reviewed(values: Mapping[str, str], event: str) -> bool:
    branch = default_branch(values)
    if event not in REVIEWED_EVENTS:
        return False
    protected = values.get("GITHUB_REF_PROTECTED", "")
    if protected not in {"true", "false"}:
        raise RouteError("GITHUB_REF_PROTECTED must be true or false.")
    if not values.get("GITHUB_REF", "").startswith("refs/"):
        raise RouteError("Missing or invalid GITHUB_REF.")
    return values["GITHUB_REF"] == f"refs/heads/{branch}" and protected == "true"


def pull_request_source(values: Mapping[str, str]) -> str:
    """Say whether a pull request comes from this repository or a fork.

    A deleted fork leaves no head repository, so a missing one counts as a fork.
    """
    repository = values.get("GITHUB_REPOSITORY", "")
    if not REPOSITORY.fullmatch(repository):
        raise RouteError("Missing or invalid GITHUB_REPOSITORY.")
    head = values.get("ENGSYS_HEAD_REPOSITORY", "")
    if head and not REPOSITORY.fullmatch(head):
        raise RouteError("Invalid ENGSYS_HEAD_REPOSITORY.")
    if head.lower() == repository.lower():
        return "same-repository"
    return "fork"


def route(values: Mapping[str, str]) -> dict[str, str]:
    """Return the outputs for one run, or raise RouteError."""
    event = values.get("GITHUB_EVENT_NAME", "")
    if event not in allowed_events(values):
        raise RouteError(f"Event {event or '(none)'} is not allowed for this workflow.")
    # A manual run from another branch would pin the default branch's moving tip, so a
    # rerun could judge the same commit with other code. The comparison is exact.
    if event == "workflow_dispatch" and values.get("GITHUB_REF", "") != (
        f"refs/heads/{default_branch(values)}"
    ):
        raise RouteError("Start a manual run from the default branch.")
    visibility = values.get("ENGSYS_REPOSITORY_VISIBILITY", "")
    if visibility not in {"public", "private", "internal"}:
        raise RouteError("Missing or invalid ENGSYS_REPOSITORY_VISIBILITY.")
    owner = values.get("ENGSYS_OWNER_TYPE", "")
    if owner not in {"Organization", "User"}:
        raise RouteError("Missing or invalid ENGSYS_OWNER_TYPE.")
    fallback = flag(values, "ENGSYS_FALLBACK")
    forced = flag(values, "ENGSYS_FALLBACK_FORCE")
    is_reviewed = reviewed(values, event)
    # Validate every setting on every run, so a bad value shows before it is needed.
    shards = count(values, "ENGSYS_MUTATION_SHARDS_PER_JOB")
    hosted_shards = count(values, "ENGSYS_HOSTED_MUTATION_SHARDS_PER_JOB")
    max_jobs = count(values, "ENGSYS_MUTATION_MAX_JOBS", limit=MATRIX_LIMIT)
    min_mutants = count(values, "ENGSYS_MUTATION_MIN_MUTANTS_PER_SHARD")
    # A fallback sends every job to GitHub-hosted runners, whatever the visibility, so it
    # needs the hosted label. Without it the run fails rather than wait for a down pool.
    github = hosted(
        values, required=owner == "User" or visibility == "public" or fallback or forced
    )
    host = pool(values, HOST)
    vm = pool(values, VM)
    if host and vm and (host[0] == vm[0] or host[1] == vm[1]):
        raise RouteError("The host pool and the VM pool must not share a label or group.")
    if owner == "Organization" and host is None and vm is None:
        raise RouteError("An organization repository needs the host pool or the VM pool.")

    # An outsider's pull request runs every job on GitHub-hosted runners, so a flood of
    # pull requests cannot take the host or VM pools' capacity. A pull request from a
    # branch of the repository needs write access, so it is ours.
    outsider = event in PULL_REQUEST_EVENTS and pull_request_source(values) == "fork"
    if outsider and github is None:
        # A private repository's persistent listeners must never run a fork's jobs, and
        # fork workflows should be off there. Refuse rather than use the host pool.
        raise RouteError("A fork's pull request needs ENGSYS_HOSTED_LABEL.")
    outputs: dict[str, str] = {}
    if github is not None and (owner == "User" or outsider or fallback or forced):
        outputs["data-runner"] = github
        if event != "pull_request_target":
            outputs["code-runner"] = github
            outputs["privileged-runner"] = github
        shards = hosted_shards
    elif event == "pull_request_target":
        outputs["data-runner"] = selector(host, HOST)
    elif visibility != "public":
        # Only trusted writers can open a pull request here, so code executes on the
        # host pool. Jobs that need root-like privileges still use a VM.
        outputs["data-runner"] = selector(host, HOST)
        outputs["code-runner"] = outputs["data-runner"]
        if vm is not None:
            outputs["privileged-runner"] = selector(vm, VM)
    else:
        # A public repository executes code only on a VM, on every event. Its data
        # checks read files on the host pool when they run from the default branch.
        code = selector(vm, VM)
        outputs["data-runner"] = selector(host, HOST) if is_reviewed else code
        outputs["code-runner"] = code
        outputs["privileged-runner"] = code

    if event in PULL_REQUEST_EVENTS:
        outputs["pull-request-source"] = pull_request_source(values)
    outputs["shards-per-job"] = str(shards)
    outputs["max-jobs"] = str(max_jobs)
    outputs["min-mutants-per-shard"] = str(min_mutants)
    return outputs


def main(values: Mapping[str, str] | None = None) -> int:
    try:
        outputs = route(os.environ if values is None else values)
    except RouteError as error:
        print(f"Routing failed: {error}", file=sys.stderr)
        return 1
    for key, value in outputs.items():
        print(f"{key}={value}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
