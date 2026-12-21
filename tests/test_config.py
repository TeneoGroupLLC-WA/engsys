import os
from pathlib import Path

import pytest

from engsys.config import parse_env, read_env, runner_target, validate_routing, validate_runner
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
        (
            "ENGSYS_MUTATION_SHARDS_PER_RUNNER",
            "bad",
            "positive integer for ENGSYS_MUTATION_SHARDS_PER_RUNNER",
        ),
        (
            "ENGSYS_MUTATION_MAX_PARALLEL_SHARDS",
            "0",
            "positive integer for ENGSYS_MUTATION_MAX_PARALLEL_SHARDS",
        ),
        (
            "ENGSYS_MUTATION_MAX_PARALLEL_SHARDS",
            "08",
            "positive integer for ENGSYS_MUTATION_MAX_PARALLEL_SHARDS",
        ),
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
    values = parse_env(VALID) | {"ENGSYS_MUTATION_SHARDS_PER_RUNNER": "4"}
    validate_runner(values)
    validate_runner(values | {"ENGSYS_MUTATION_SHARDS": "11"})
    for invalid in ("3", "1"):
        with pytest.raises(EvidenceError, match="at least the parallelism"):
            validate_runner(values | {"ENGSYS_MUTATION_SHARDS": invalid})


@pytest.mark.parametrize(("parallel", "maximum"), [("5", "6"), ("8", "8"), ("10", "10")])
def test_shard_ceiling_is_configurable(parallel, maximum):
    values = public_routing() | {
        "ENGSYS_MUTATION_SHARDS_PER_RUNNER": parallel,
        "ENGSYS_MUTATION_MAX_PARALLEL_SHARDS": maximum,
    }
    assert runner_target(values) == '{"group": "example-group", "labels": "engsys-build"}'
    with pytest.raises(EvidenceError, match="at least the parallelism"):
        runner_target(values | {"ENGSYS_MUTATION_SHARDS": str(int(parallel) - 1)})
    with pytest.raises(EvidenceError, match="exceeds ENGSYS_MUTATION_MAX_PARALLEL_SHARDS"):
        runner_target(values | {"ENGSYS_MUTATION_MAX_PARALLEL_SHARDS": str(int(parallel) - 1)})


def test_shard_ceiling_defaults_to_eight():
    values = public_routing() | {"ENGSYS_MUTATION_SHARDS_PER_RUNNER": "8"}
    assert runner_target(values) == '{"group": "example-group", "labels": "engsys-build"}'


def test_refuses_symlink_substitution_after_resolving_the_path(tmp_path, monkeypatch):
    expected = tmp_path / "config.env"
    expected.write_text(VALID)
    expected.chmod(0o600)
    alias = tmp_path / "substitution"
    alias.symlink_to(tmp_path, target_is_directory=True)
    resolve = Path.resolve

    def substituted(path, *args, **kwargs):
        if path == expected:
            return alias / expected.name
        return resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", substituted)
    with pytest.raises(EvidenceError, match="Could not read"):
        read_env(expected)


@pytest.mark.parametrize(
    ("routing", "message"),
    [
        ({"GITHUB_REF": "refs/heads/Main"}, "exact default branch"),
        ({"GITHUB_REF": "refs/tags/main"}, "exact default branch"),
        ({"ENGSYS_DEFAULT_BRANCH": ""}, "exact default branch"),
        ({"ENGSYS_RUNNER_LABEL": "engsys-"}, "dedicated runner label"),
        ({"ENGSYS_MUTATION_SHARDS_PER_RUNNER": "9"}, "exceeds ENGSYS_MUTATION_MAX_PARALLEL_SHARDS"),
        ({"ENGSYS_MUTATION_SHARDS": "3"}, "at least the parallelism"),
    ],
)
def test_deployed_values_are_checked_without_a_config_file(routing, message):
    valid = {
        "GITHUB_REF": "refs/heads/main",
        "ENGSYS_DEFAULT_BRANCH": "main",
        "ENGSYS_RUNNER_LABEL": "engsys-build",
        "ENGSYS_MUTATION_SHARDS_PER_RUNNER": "4",
        "ENGSYS_MUTATION_SHARDS": "4",
    }
    validate_routing(valid, deployed=True)
    with pytest.raises(EvidenceError, match=message):
        validate_routing(valid | routing, deployed=True)


def public_routing():
    return {
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_REF_PROTECTED": "true",
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_ACTOR": "Example",
        "GITHUB_TRIGGERING_ACTOR": "example-app[bot]",
        "ENGSYS_DEFAULT_BRANCH": "main",
        "ENGSYS_RUNNER_LABEL": "engsys-build",
        "ENGSYS_REPOSITORY_VISIBILITY": "public",
        "ENGSYS_GITHUB_RUNNER_GROUP": "example-group",
        "ENGSYS_RUNNER_OPERATORS": "example, EXAMPLE-APP[bot], ",
    }


def test_runner_target_preserves_legacy_private_label():
    values = public_routing() | {
        "ENGSYS_REPOSITORY_VISIBILITY": "private",
        "ENGSYS_GITHUB_RUNNER_GROUP": "",
        "ENGSYS_RUNNER_OPERATORS": "",
        "GITHUB_REF_PROTECTED": "",
        "GITHUB_EVENT_NAME": "",
    }
    assert runner_target(values) == '"engsys-build"'


@pytest.mark.parametrize("event", ["push", "workflow_dispatch"])
def test_public_runner_target_contains_group_and_label(event):
    values = public_routing() | {"GITHUB_EVENT_NAME": event}
    assert runner_target(values) == '{"group": "example-group", "labels": "engsys-build"}'


@pytest.mark.parametrize(
    ("key", "value", "error"),
    [
        ("ENGSYS_REPOSITORY_VISIBILITY", "", "public or private"),
        ("ENGSYS_REPOSITORY_VISIBILITY", "internal", "public or private"),
        ("ENGSYS_GITHUB_RUNNER_GROUP", "not a group", "RUNNER_GROUP"),
        ("ENGSYS_GITHUB_RUNNER_GROUP", "", "approved operator"),
        ("ENGSYS_RUNNER_OPERATORS", "", "approved operator"),
        ("GITHUB_REF", "refs/heads/topic", "exact default branch"),
        ("GITHUB_REF_PROTECTED", "false", "protected default branch"),
        ("GITHUB_EVENT_NAME", "pull_request", "push or manual dispatch"),
        ("GITHUB_EVENT_NAME", "pull_request_target", "push or manual dispatch"),
        ("GITHUB_ACTOR", "unlisted", "approved operator"),
        ("GITHUB_TRIGGERING_ACTOR", "unlisted", "approved operator"),
    ],
)
def test_runner_target_rejects_unenrolled_execution(key, value, error):
    with pytest.raises(EvidenceError, match=error):
        runner_target(public_routing() | {key: value})
