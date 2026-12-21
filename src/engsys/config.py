"""Load non-executable deployment configuration and validate runner settings."""

from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path

from .evidence import EvidenceError

NAME = re.compile(r"ENGSYS_[A-Z0-9_]+")
VALUE = re.compile(r"[A-Za-z0-9_./:@%+, -]*")
ACCOUNT = re.compile(r"[a-z_][a-z0-9_-]*")
REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
HOST = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:-]*")
LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
GITHUB_GROUP = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,62}")
PILOT_LABEL = re.compile(r"engsys-[a-z0-9][a-z0-9_-]*", re.IGNORECASE)
REQUIRED = {
    "ENGSYS_SSH_HOST": HOST,
    "ENGSYS_SSH_USER": ACCOUNT,
    "ENGSYS_RUNNER_USER": ACCOUNT,
    "ENGSYS_RUNNER_GROUP": ACCOUNT,
    "ENGSYS_RUNNER_LABEL": LABEL,
    "ENGSYS_GITHUB_REPOSITORY": REPOSITORY,
}


def parse_env(text: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        if not separator or not NAME.fullmatch(key) or not VALUE.fullmatch(value):
            raise EvidenceError(f"Invalid configuration assignment on line {number}.")
        if key in result:
            raise EvidenceError(f"Duplicate configuration key {key}.")
        result[key] = value
    return result


def open_config_file(path: Path) -> int:
    flags = os.O_RDONLY | os.O_NOFOLLOW
    directory = os.open(path.anchor, flags | os.O_DIRECTORY)
    try:
        for part in path.parts[1:-1]:
            child = os.open(part, flags | os.O_DIRECTORY, dir_fd=directory)
            os.close(directory)
            directory = child
        return os.open(path.name, flags | os.O_NONBLOCK, dir_fd=directory)
    finally:
        os.close(directory)


def read_env(path: Path, *, example: bool = False) -> dict[str, str]:
    try:
        info = path.lstat()
        if not example and stat.S_ISLNK(info.st_mode) and info.st_uid != os.geteuid():
            raise EvidenceError("Configuration link must be owned by the current user.")
        target = path.resolve(strict=True)
        with os.fdopen(open_config_file(target), encoding="utf-8") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise EvidenceError("Configuration must be a regular file.")
            if not example and (info.st_uid != os.geteuid() or info.st_mode & 0o077):
                raise EvidenceError("Configuration must be owner-only and owned by its reader.")
            return parse_env(stream.read())
    except (OSError, UnicodeError, RuntimeError) as error:
        raise EvidenceError("Could not read configuration.") from error


def validate_label(label: str) -> None:
    if not PILOT_LABEL.fullmatch(label) or label.lower() == "engsys-unconfigured":
        raise EvidenceError("Use a dedicated runner label beginning with engsys-.")


def github_runner_group(values: dict[str, str]) -> str:
    group = values.get("ENGSYS_GITHUB_RUNNER_GROUP", "")
    if group and not GITHUB_GROUP.fullmatch(group):
        raise EvidenceError("Invalid ENGSYS_GITHUB_RUNNER_GROUP.")
    return group


def runner_target(values: dict[str, str]) -> str:
    validate_routing(values, deployed=True)
    group = github_runner_group(values)
    visibility = values.get("ENGSYS_REPOSITORY_VISIBILITY")
    if visibility == "public":
        operators = {
            item.strip().lower() for item in values.get("ENGSYS_RUNNER_OPERATORS", "").split(",")
        } - {""}
        if (
            not group
            or values.get("GITHUB_EVENT_NAME") not in {"push", "workflow_dispatch"}
            or values.get("GITHUB_REF_PROTECTED") != "true"
            or values.get("GITHUB_ACTOR", "").lower() not in operators
            or values.get("GITHUB_TRIGGERING_ACTOR", "").lower() not in operators
        ):
            raise EvidenceError(
                "Public runner access requires an approved operator, a protected default "
                "branch, a push or manual dispatch, and an assigned runner group."
            )
    elif visibility != "private":
        raise EvidenceError("Expected a public or private repository.")
    label = values["ENGSYS_RUNNER_LABEL"]
    return json.dumps({"group": group, "labels": label} if group else label)


def validate_runner(values: dict[str, str]) -> None:
    for key, pattern in REQUIRED.items():
        if not pattern.fullmatch(values.get(key, "")):
            raise EvidenceError(f"Missing or invalid {key}.")
    if not re.fullmatch(r"[1-9][0-9]*", values.get("ENGSYS_RUNNER_SLOTS", "1")):
        raise EvidenceError("Expected a positive integer for ENGSYS_RUNNER_SLOTS.")
    github_runner_group(values)
    validate_routing(values)


def validate_routing(values: dict[str, str], *, deployed: bool = False) -> None:
    if deployed:
        branch = values.get("ENGSYS_DEFAULT_BRANCH")
        if not branch or values.get("GITHUB_REF") != f"refs/heads/{branch}":
            raise EvidenceError("Pilot CI must run from the exact default branch.")
    validate_label(values.get("ENGSYS_RUNNER_LABEL", ""))
    parallel = values.get("ENGSYS_MUTATION_SHARDS_PER_RUNNER", "1")
    shards = values.get("ENGSYS_MUTATION_SHARDS", parallel)
    maximum = values.get("ENGSYS_MUTATION_MAX_PARALLEL_SHARDS", "8")
    for name, value in (
        ("ENGSYS_MUTATION_SHARDS_PER_RUNNER", parallel),
        ("ENGSYS_MUTATION_SHARDS", shards),
        ("ENGSYS_MUTATION_MAX_PARALLEL_SHARDS", maximum),
    ):
        if not re.fullmatch(r"[1-9][0-9]*", value):
            raise EvidenceError(f"Expected a positive integer for {name}.")
    # Positive decimal strings sort numerically by length, then by digits.
    if (len(parallel), parallel) > (len(maximum), maximum):
        raise EvidenceError(
            "ENGSYS_MUTATION_SHARDS_PER_RUNNER exceeds ENGSYS_MUTATION_MAX_PARALLEL_SHARDS."
        )
    if (len(shards), shards) < (len(parallel), parallel):
        raise EvidenceError("Mutation shard count must be at least the parallelism limit.")
