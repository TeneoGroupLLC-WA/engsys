"""Validate evidence produced by coverage.py and mutmut without rounding thresholds."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile


class EvidenceError(ValueError):
    """A check could not verify its input."""


@dataclass(frozen=True)
class Identity:
    run: str
    attempt: str
    revision: str
    matrix: str

    @classmethod
    def current(cls) -> Identity:
        return cls(
            run=os.getenv("GITHUB_RUN_ID", "local"),
            attempt=os.getenv("GITHUB_RUN_ATTEMPT", "1"),
            revision=os.getenv("GITHUB_SHA", "worktree"),
            matrix=os.getenv("ENGSYS_CHECK_MATRIX", "default"),
        )


@dataclass(frozen=True)
class Score:
    matched: int
    total: int

    def evaluate(self, minimum: int) -> tuple[bool, str]:
        if not 0 <= self.matched <= self.total or self.total == 0:
            raise EvidenceError("Counts are inconsistent or there is nothing to score.")
        passed = 100 * self.matched >= minimum * self.total
        return passed, f"{100 * self.matched / self.total:.2f}% ({self.matched}/{self.total})"


def object_data(value: object) -> dict[str, object]:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise EvidenceError("Expected a JSON object with text keys.")
    return dict(value)


def count(data: dict[str, object], key: str) -> int:
    value = data.get(key)
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise EvidenceError(f"Invalid count for {key}.")
    return value


def read_json(path: Path) -> dict[str, object]:
    try:
        return object_data(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise EvidenceError("Could not read JSON evidence.") from error


def write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            json.dump(value, stream)
            stream.close()
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def coverage_counts(report: dict[str, object]) -> Score:
    totals = object_data(report.get("totals"))
    return Score(count(totals, "covered_lines"), count(totals, "num_statements"))


def uncovered_lines(report: dict[str, object]) -> dict[str, int]:
    """Each measured file's count of statements no test ran, from a coverage.py report.

    These only feed the job summary, so a report without them still counts: none are given.
    """
    try:
        files = object_data(report.get("files"))
        return {
            name: count(object_data(object_data(data).get("summary")), "missing_lines")
            for name, data in files.items()
        }
    except EvidenceError:
        return {}


def coverage_evidence(path: Path, identity: Identity) -> tuple[Score, dict[str, int]]:
    """Read coverage evidence once: its score, and each file's uncovered count for the job
    summary.

    The counts are optional. Evidence without them, or whose counts do not add up to its
    totals, still scores, and gives none, so the summary never contradicts the score.
    """
    report = read_json(path)
    if report.get("schema") != "engsys-coverage/1" or report.get("identity") != asdict(identity):
        raise EvidenceError("Coverage evidence belongs to a different check run or revision.")
    score = Score(count(report, "covered"), count(report, "total"))
    try:
        found = object_data(report.get("uncovered", {}))
        files = {name: count(found, name) for name in found}
    except EvidenceError:
        files = {}
    if sum(files.values()) != score.total - score.matched:
        files = {}
    return score, files


def coverage_result(path: Path, identity: Identity) -> Score:
    return coverage_evidence(path, identity)[0]


MUTATION_STATES = ("killed", "survived", "no_tests", "timeout", "suspicious", "segfault")


def mutation_result(
    report: dict[str, object], identity: Identity, scope: str, base: str | None
) -> Score:
    if (
        report.get("schema") != "engsys-mutation/1"
        or report.get("identity") != asdict(identity)
        or report.get("revision") != identity.revision
        or report.get("scope") != scope
        or "base" not in report
        or report["base"] != base
    ):
        raise EvidenceError(
            "Mutation evidence belongs to a different check run, revision, or scope."
        )
    if count(report, "check_was_interrupted_by_user") != 0:
        raise EvidenceError("The mutation run was interrupted or did not report completion.")
    eligible = sum(count(report, key) for key in MUTATION_STATES)
    if count(report, "skipped") != 0 or count(report, "total") != eligible:
        raise EvidenceError("Mutation results do not account for all planned mutants.")
    return Score(count(report, "killed"), eligible)
