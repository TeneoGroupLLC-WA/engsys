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

LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}")
GROUP = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,62}")
BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./-]{0,254}")
EVENT = re.compile(r"[a-z_]+")
COUNT = re.compile(r"[1-9][0-9]{0,5}")
REVIEWED_EVENTS = frozenset({"push", "schedule", "workflow_dispatch"})
PULL_REQUEST_EVENTS = frozenset({"pull_request", "pull_request_target"})
REPOSITORY = re.compile(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}")
MATRIX_LIMIT = 256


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


def self_hosted(values: Mapping[str, str], label_name: str, group_name: str) -> str:
    label = values.get(label_name, "")
    group = values.get(group_name, "")
    if not LABEL.fullmatch(label):
        raise RouteError(f"Missing or invalid {label_name}.")
    if not GROUP.fullmatch(group):
        raise RouteError(f"Missing or invalid {group_name}.")
    return json.dumps({"group": group, "labels": label})


def hosted(values: Mapping[str, str]) -> str:
    label = values.get("ENGSYS_HOSTED_LABEL", "")
    if not LABEL.fullmatch(label) or label.endswith("-latest"):
        raise RouteError("ENGSYS_HOSTED_LABEL must name an exact GitHub-hosted image.")
    return json.dumps(label)


def allowed_events(values: Mapping[str, str]) -> frozenset[str]:
    events = frozenset(item.strip() for item in values.get("ENGSYS_ALLOWED_EVENTS", "").split(","))
    events -= {""}
    if not events or not all(EVENT.fullmatch(event) for event in events):
        raise RouteError("ENGSYS_ALLOWED_EVENTS must list the workflow's events.")
    return events


def reviewed(values: Mapping[str, str], event: str) -> bool:
    branch = values.get("ENGSYS_DEFAULT_BRANCH", "")
    if not BRANCH.fullmatch(branch):
        raise RouteError("Missing or invalid ENGSYS_DEFAULT_BRANCH.")
    return (
        event in REVIEWED_EVENTS
        and values.get("GITHUB_REF") == f"refs/heads/{branch}"
        and values.get("GITHUB_REF_PROTECTED") == "true"
    )


def pull_request_source(values: Mapping[str, str]) -> str:
    """Say whether a pull request comes from this repository or a fork.

    A deleted fork leaves no head repository, so a missing one counts as a fork.
    """
    repository = values.get("GITHUB_REPOSITORY", "")
    if not REPOSITORY.fullmatch(repository):
        raise RouteError("Missing or invalid GITHUB_REPOSITORY.")
    head = values.get("ENGSYS_HEAD_REPOSITORY", "")
    if head.lower() == repository.lower():
        return "same-repository"
    return "fork"


def route(values: Mapping[str, str]) -> dict[str, str]:
    """Return the outputs for one run, or raise RouteError."""
    event = values.get("GITHUB_EVENT_NAME", "")
    if event not in allowed_events(values):
        raise RouteError(f"Event {event or '(none)'} is not allowed for this workflow.")
    visibility = values.get("ENGSYS_REPOSITORY_VISIBILITY", "")
    if visibility not in {"public", "private", "internal"}:
        raise RouteError("Missing or invalid ENGSYS_REPOSITORY_VISIBILITY.")
    owner = values.get("ENGSYS_OWNER_TYPE", "")
    if owner not in {"Organization", "User"}:
        raise RouteError("Missing or invalid ENGSYS_OWNER_TYPE.")
    fallback = flag(values, "ENGSYS_FALLBACK")
    forced = flag(values, "ENGSYS_FALLBACK_FORCE")
    is_reviewed = reviewed(values, event)

    outputs: dict[str, str] = {}
    if owner == "User" or (visibility == "public" and (fallback or forced)):
        runner = hosted(values)
        outputs["data-runner"] = runner
        outputs["code-runner"] = runner
        outputs["vm-runner"] = runner
        shards = count(values, "ENGSYS_HOSTED_MUTATION_SHARDS_PER_JOB")
    elif event == "pull_request_target":
        outputs["data-runner"] = self_hosted(
            values, "ENGSYS_RUNNER_LABEL", "ENGSYS_GITHUB_RUNNER_GROUP"
        )
        shards = count(values, "ENGSYS_MUTATION_SHARDS_PER_JOB")
    elif is_reviewed:
        host = self_hosted(values, "ENGSYS_RUNNER_LABEL", "ENGSYS_GITHUB_RUNNER_GROUP")
        outputs["data-runner"] = host
        outputs["code-runner"] = host
        # A repository that uses no VM pool leaves both VM settings unset.
        if values.get("ENGSYS_VM_LABEL") or values.get("ENGSYS_VM_RUNNER_GROUP"):
            outputs["vm-runner"] = self_hosted(values, "ENGSYS_VM_LABEL", "ENGSYS_VM_RUNNER_GROUP")
        shards = count(values, "ENGSYS_MUTATION_SHARDS_PER_JOB")
    else:
        vm = self_hosted(values, "ENGSYS_VM_LABEL", "ENGSYS_VM_RUNNER_GROUP")
        outputs["data-runner"] = vm
        outputs["code-runner"] = vm
        outputs["vm-runner"] = vm
        shards = count(values, "ENGSYS_MUTATION_SHARDS_PER_JOB")

    if event in PULL_REQUEST_EVENTS:
        outputs["pull-request-source"] = pull_request_source(values)
    outputs["shards-per-job"] = str(shards)
    outputs["max-jobs"] = str(count(values, "ENGSYS_MUTATION_MAX_JOBS", limit=MATRIX_LIMIT))
    outputs["min-mutants-per-shard"] = str(count(values, "ENGSYS_MUTATION_MIN_MUTANTS_PER_SHARD"))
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
