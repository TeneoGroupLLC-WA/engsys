"""Load non-executable deployment configuration and validate runner settings."""

from __future__ import annotations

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


def read_env(path: Path, *, example: bool = False) -> dict[str, str]:
    try:
        if not example and path.is_symlink() and path.lstat().st_uid != os.geteuid():
            raise EvidenceError("Configuration link must be owned by the current user.")
        target = path.resolve(strict=True)
        flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
        with os.fdopen(os.open(target, flags), encoding="utf-8") as stream:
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


def validate_runner(values: dict[str, str]) -> None:
    for key, pattern in REQUIRED.items():
        if not pattern.fullmatch(values.get(key, "")):
            raise EvidenceError(f"Missing or invalid {key}.")
    validate_label(values["ENGSYS_RUNNER_LABEL"])
    parallel = values.get("ENGSYS_MUTATION_SHARDS_PER_RUNNER", "1")
    shards = values.get("ENGSYS_MUTATION_SHARDS", parallel)
    for key, value in (
        ("ENGSYS_RUNNER_SLOTS", values.get("ENGSYS_RUNNER_SLOTS", "1")),
        ("ENGSYS_MUTATION_SHARDS_PER_RUNNER", parallel),
        ("ENGSYS_MUTATION_SHARDS", shards),
    ):
        if not re.fullmatch(r"[1-9][0-9]*", value):
            raise EvidenceError(f"Expected a positive integer for {key}.")
    if (len(shards), shards) < (len(parallel), parallel):
        raise EvidenceError("Mutation shard count must be at least the parallelism limit.")
