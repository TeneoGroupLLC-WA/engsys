import json
from dataclasses import asdict
from pathlib import Path

import pytest

from engsys.evidence import (
    MUTATION_STATES,
    EvidenceError,
    Identity,
    Score,
    count,
    coverage_counts,
    coverage_result,
    mutation_result,
    object_data,
    read_json,
    write_json,
)


def test_identity_from_environment(monkeypatch):
    keys = ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "GITHUB_SHA", "ENGSYS_CHECK_MATRIX")
    for key in keys:
        monkeypatch.delenv(key, raising=False)
    assert Identity.current() == Identity("local", "1", "worktree", "default")
    for key, value in zip(keys, ("run", "2", "revision", "python"), strict=True):
        monkeypatch.setenv(key, value)
    assert Identity.current() == Identity("run", "2", "revision", "python")


@pytest.mark.parametrize(
    ("matched", "total", "threshold", "result"),
    [(9, 10, 90, (True, "90.00% (9/10)")), (89999, 100000, 90, (False, "90.00% (89999/100000)"))],
)
def test_score_uses_exact_counts(matched, total, threshold, result):
    assert Score(matched, total).evaluate(threshold) == result


@pytest.mark.parametrize(("matched", "total"), [(2, 1), (-1, 1), (0, 0)])
def test_inconsistent_score_fails(matched, total):
    with pytest.raises(EvidenceError, match="inconsistent"):
        Score(matched, total).evaluate(90)


@pytest.mark.parametrize("value", [[], {1: 2}, None])
def test_object_requires_string_keys(value):
    with pytest.raises(EvidenceError, match="text keys"):
        object_data(value)


@pytest.mark.parametrize("value", [True, -1, 2.0, "2", None])
def test_count_requires_nonnegative_integer(value):
    with pytest.raises(EvidenceError, match="Invalid count for sample"):
        count({"sample": value}, "sample")
    assert count({"sample": 0}, "sample") == 0


def test_atomic_json_replaces_existing_and_leaves_no_temporary_file(tmp_path: Path):
    path = tmp_path / "sub" / "report.json"
    write_json(path, {"old": 1})
    write_json(path, {"new": 2})
    assert read_json(path) == {"new": 2}
    assert list(path.parent.iterdir()) == [path]


def test_atomic_json_cleans_up_on_error_and_keeps_old_report(tmp_path: Path):
    path = tmp_path / "report.json"
    write_json(path, {"old": 1})
    with pytest.raises(TypeError):
        write_json(path, object())
    assert read_json(path) == {"old": 1}
    assert list(tmp_path.iterdir()) == [path]


def test_json_handles_missing_malformed_and_bad_encoding(tmp_path: Path):
    path = tmp_path / "report.json"
    with pytest.raises(EvidenceError, match="Could not read"):
        read_json(path)
    for raw in (b"{no-json", b"\xff"):
        path.write_bytes(raw)
        with pytest.raises(EvidenceError, match="Could not read"):
            read_json(path)


def test_coverage_reads_counts_and_refuses_evidence_from_another_run(tmp_path: Path):
    path = tmp_path / "coverage.json"
    identity = Identity("run", "1", "revision", "default")
    counts = coverage_counts({"totals": {"covered_lines": 8, "num_statements": 10}})
    assert counts == Score(8, 10)
    report = {
        "schema": "engsys-coverage/1",
        "identity": asdict(identity),
        "covered": 8,
        "total": 10,
    }
    path.write_text(json.dumps(report))
    assert coverage_result(path, identity) == counts
    with pytest.raises(EvidenceError, match="different check run"):
        coverage_result(path, Identity("run", "2", "revision", "default"))
    write_json(path, report | {"schema": "unrecognized"})
    with pytest.raises(EvidenceError, match="different check run"):
        coverage_result(path, identity)


MUTATION_ID = Identity("run", "1", "revision", "default")


def results(**counts):
    report = dict.fromkeys(MUTATION_STATES, 0) | counts
    return report | {
        "schema": "engsys-mutation/1",
        "identity": asdict(MUTATION_ID),
        "revision": MUTATION_ID.revision,
        "scope": "full",
        "base": None,
        "check_was_interrupted_by_user": 0,
        "total": sum(report.values()),
        "skipped": 0,
    }


def test_mutation_credits_only_kills_and_validates_total_and_completion():
    report = results(killed=17, timeout=2, no_tests=1)
    expected = (MUTATION_ID, "full", None)
    assert mutation_result(report, *expected).evaluate(85) == (True, "85.00% (17/20)")
    with pytest.raises(EvidenceError, match="interrupted"):
        mutation_result(report | {"check_was_interrupted_by_user": 1}, *expected)
    with pytest.raises(EvidenceError, match="account for all"):
        mutation_result(report | {"total": 25}, *expected)
    with pytest.raises(EvidenceError, match="account for all"):
        mutation_result(results(killed=1) | {"total": 100, "skipped": 99}, *expected)
    with pytest.raises(EvidenceError, match="nothing to score"):
        mutation_result(results(), *expected).evaluate(85)


@pytest.mark.parametrize(
    "changes",
    [
        {"schema": "engsys-mutation/2"},
        {"identity": asdict(Identity("run", "2", "revision", "default"))},
        {"identity": asdict(Identity("run", "1", "other", "default"))},
        {"identity": asdict(Identity("other", "1", "revision", "default"))},
        {"revision": "other"},
        {"scope": "files"},
        {"base": "another base"},
    ],
)
def test_mutation_rejects_different_evidence(changes):
    with pytest.raises(EvidenceError, match="different check run, revision, or scope"):
        mutation_result(results(killed=20) | changes, MUTATION_ID, "full", None)
    missing = results(killed=20)
    del missing["base"]
    with pytest.raises(EvidenceError, match="different check run"):
        mutation_result(missing, MUTATION_ID, "full", None)
