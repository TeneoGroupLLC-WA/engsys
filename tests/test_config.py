import os

import pytest

from engsys.config import parse_env, read_env, validate_runner
from engsys.evidence import EvidenceError

VALID = (
    "ENGSYS_SSH_HOST=runner.example.invalid\n"
    "ENGSYS_SSH_USER=ci-operator\n"
    "ENGSYS_RUNNER_USER=ci-runner\n"
    "ENGSYS_RUNNER_GROUP=ci-runners\n"
    "ENGSYS_RUNNER_LABEL=engsys-example-ci\n"
    "ENGSYS_GITHUB_REPOSITORY=example-org/example-repo\n"
)


def test_normal_assignments_and_comments():
    assert parse_env("\n# placeholder\n ENGSYS_X=value \nENGSYS_EMPTY=\n") == {
        "ENGSYS_X": "value",
        "ENGSYS_EMPTY": "",
    }


@pytest.mark.parametrize(
    "line",
    ["ENGSYS_X", "OTHERS=x", "ENGSYS_X=$(id)", "export ENGSYS_X=x", "ENGSYS_X=foo;bar"],
)
def test_reject_syntax_without_echoing_values(line):
    with pytest.raises(EvidenceError, match=r"^Invalid configuration assignment on line 2\.$"):
        parse_env(f"# comment\n{line}")


def test_reject_duplicate_assignment():
    with pytest.raises(EvidenceError, match="Duplicate configuration key ENGSYS_X"):
        parse_env("ENGSYS_X=a\nENGSYS_X=b")


def test_owner_only_config_and_safe_link(tmp_path):
    path = tmp_path / "deployment.env"
    path.write_text(VALID)
    path.chmod(0o600)
    link = tmp_path / ".env"
    link.symlink_to(path.name)
    assert read_env(link) == parse_env(VALID)
    path.chmod(0o640)
    with pytest.raises(EvidenceError, match="owner-only"):
        read_env(link)
    assert read_env(path, example=True) == parse_env(VALID)


def test_refuse_foreign_link_or_target(tmp_path, monkeypatch):
    path = tmp_path / "deployment.env"
    path.write_text(VALID)
    path.chmod(0o600)
    link = tmp_path / ".env"
    link.symlink_to(path.name)
    monkeypatch.setattr(os, "geteuid", lambda: path.stat().st_uid + 1)
    with pytest.raises(EvidenceError, match="link must be owned"):
        read_env(link)
    with pytest.raises(EvidenceError, match="owned by its reader"):
        read_env(path)


def test_bad_path_and_special_file(tmp_path):
    with pytest.raises(EvidenceError, match="Could not read"):
        read_env(tmp_path / "missing")
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    with pytest.raises(EvidenceError, match="regular file"):
        read_env(fifo)


@pytest.mark.parametrize(
    ("key", "value", "message"),
    [
        ("ENGSYS_RUNNER_LABEL", "engsys-unconfigured", "dedicated runner label"),
        ("ENGSYS_RUNNER_LABEL", "Linux", "dedicated runner label"),
        *[
            ("ENGSYS_RUNNER_LABEL", label, "dedicated runner label")
            for label in ("x64", "x86", "arm", "ARM64", "macos", "windows", "engsys-", "elsewhere")
        ],
        ("ENGSYS_MUTATION_SHARDS", "0", "positive integer"),
        ("ENGSYS_RUNNER_LABEL", "self-hosted", "dedicated runner label"),
        ("ENGSYS_RUNNER_SLOTS", "0", "positive integer for ENGSYS_RUNNER_SLOTS"),
        ("ENGSYS_MUTATION_SHARDS_PER_RUNNER", "bad", "positive integer"),
        ("ENGSYS_GITHUB_REPOSITORY", "no-owner", "invalid ENGSYS_GITHUB_REPOSITORY"),
        ("ENGSYS_SSH_USER", "--bad", "invalid ENGSYS_SSH_USER"),
        ("ENGSYS_SSH_HOST", "https://site", "invalid ENGSYS_SSH_HOST"),
    ],
)
def test_validate_invalid_runner_config(key, value, message):
    with pytest.raises(EvidenceError, match=message):
        validate_runner(parse_env(VALID) | {key: value})


def test_validate_runner_config_accepts_documented_fields():
    validate_runner(parse_env(VALID) | {"ENGSYS_RUNNER_SLOTS": "2"})


def test_shard_count_must_cover_parallelism():
    values = parse_env(VALID) | {"ENGSYS_MUTATION_SHARDS_PER_RUNNER": "10"}
    validate_runner(values)
    validate_runner(values | {"ENGSYS_MUTATION_SHARDS": "11"})
    for invalid in ("9", "1"):
        with pytest.raises(EvidenceError, match="at least the parallelism"):
            validate_runner(values | {"ENGSYS_MUTATION_SHARDS": invalid})
