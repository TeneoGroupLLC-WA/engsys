from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from ci import route

SCRIPT = Path(__file__).resolve().parents[1] / "ci" / "route.py"
HOST = json.dumps({"group": "host-group", "labels": "engsys-host"})
VM = json.dumps({"group": "vm-group", "labels": "engsys-vm"})
HOSTED = json.dumps("ubuntu-26.04")


def settings(**changes: str | None) -> dict[str, str]:
    values = {
        "ENGSYS_ALLOWED_EVENTS": "pull_request, push, schedule, workflow_dispatch",
        "GITHUB_EVENT_NAME": "pull_request",
        "GITHUB_REF": "refs/pull/7/merge",
        "GITHUB_REF_PROTECTED": "false",
        "GITHUB_REPOSITORY": "example-org/example",
        "ENGSYS_HEAD_REPOSITORY": "example-org/example",
        "ENGSYS_DEFAULT_BRANCH": "main",
        "ENGSYS_REPOSITORY_VISIBILITY": "public",
        "ENGSYS_OWNER_TYPE": "Organization",
        "ENGSYS_RUNNER_LABEL": "engsys-host",
        "ENGSYS_GITHUB_RUNNER_GROUP": "host-group",
        "ENGSYS_VM_LABEL": "engsys-vm",
        "ENGSYS_VM_RUNNER_GROUP": "vm-group",
        "ENGSYS_HOSTED_LABEL": "ubuntu-26.04",
        "ENGSYS_MUTATION_SHARDS_PER_JOB": "4",
        "ENGSYS_HOSTED_MUTATION_SHARDS_PER_JOB": "2",
        "ENGSYS_MUTATION_MAX_JOBS": "3",
        "ENGSYS_MUTATION_MIN_MUTANTS_PER_SHARD": "150",
    }
    for key, value in changes.items():
        if value is None:
            values.pop(key, None)
        else:
            values[key] = value
    return values


def reviewed(**changes: str | None) -> dict[str, str]:
    base = {
        "GITHUB_EVENT_NAME": "push",
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_REF_PROTECTED": "true",
    }
    base.update({key: value for key, value in changes.items() if value is not None})
    result = settings(**base)
    for key, value in changes.items():
        if value is None:
            result.pop(key, None)
    return result


def failure(values: dict[str, str]) -> str:
    with pytest.raises(route.RouteError) as caught:
        route.route(values)
    return str(caught.value)


def test_pull_request_runs_code_on_the_vm_pool() -> None:
    assert route.route(settings()) == {
        "data-runner": VM,
        "code-runner": VM,
        "privileged-runner": VM,
        "pull-request-source": "same-repository",
        "shards-per-job": "4",
        "max-jobs": "3",
        "min-mutants-per-shard": "150",
    }


def test_pull_request_target_reads_data_on_the_host_pool() -> None:
    values = settings(
        ENGSYS_ALLOWED_EVENTS="pull_request_target",
        GITHUB_EVENT_NAME="pull_request_target",
        GITHUB_REF="refs/heads/main",
        GITHUB_REF_PROTECTED="true",
        ENGSYS_VM_LABEL=None,
        ENGSYS_VM_RUNNER_GROUP=None,
    )
    assert route.route(values) == {
        "data-runner": HOST,
        "pull-request-source": "same-repository",
        "shards-per-job": "4",
        "max-jobs": "3",
        "min-mutants-per-shard": "150",
    }


@pytest.mark.parametrize("head", ["someone/example", "example-org/example2", "", None])
@pytest.mark.parametrize("event", ["pull_request", "pull_request_target"])
def test_an_outsiders_pull_request_runs_everything_github_hosted(
    head: str | None, event: str
) -> None:
    values = settings(
        ENGSYS_ALLOWED_EVENTS=event, GITHUB_EVENT_NAME=event, ENGSYS_HEAD_REPOSITORY=head
    )
    outputs = route.route(values)
    assert outputs["data-runner"] == HOSTED
    assert outputs["pull-request-source"] == "fork"
    assert outputs["shards-per-job"] == "2"
    if event == "pull_request":
        assert outputs["code-runner"] == HOSTED
        assert outputs["privileged-runner"] == HOSTED
    else:
        assert "code-runner" not in outputs


@pytest.mark.parametrize("event", ["pull_request", "pull_request_target"])
def test_our_own_pull_request_uses_our_runners(event: str) -> None:
    values = settings(
        ENGSYS_ALLOWED_EVENTS=event,
        GITHUB_EVENT_NAME=event,
        ENGSYS_HEAD_REPOSITORY="Example-Org/Example",
    )
    outputs = route.route(values)
    assert outputs["data-runner"] == (VM if event == "pull_request" else HOST)
    assert outputs["shards-per-job"] == "4"


@pytest.mark.parametrize("visibility", ["private", "internal"])
@pytest.mark.parametrize("event", ["pull_request", "pull_request_target"])
def test_a_private_forks_pull_request_never_uses_our_runners(visibility: str, event: str) -> None:
    values = settings(
        ENGSYS_ALLOWED_EVENTS=event,
        GITHUB_EVENT_NAME=event,
        ENGSYS_HEAD_REPOSITORY="someone/example",
        ENGSYS_REPOSITORY_VISIBILITY=visibility,
    )
    outputs = route.route(values)
    assert outputs["data-runner"] == HOSTED
    if event == "pull_request":
        assert outputs["code-runner"] == HOSTED
    # Without a hosted label it refuses, rather than use the persistent host pool.
    values["ENGSYS_HOSTED_LABEL"] = ""
    assert failure(values) == "A fork's pull request needs ENGSYS_HOSTED_LABEL."


@pytest.mark.parametrize("visibility", ["private", "internal"])
@pytest.mark.parametrize("event", ["pull_request", "pull_request_target"])
def test_a_private_repositorys_own_pull_request_needs_no_hosted_label(
    visibility: str, event: str
) -> None:
    values = settings(
        ENGSYS_ALLOWED_EVENTS=event,
        GITHUB_EVENT_NAME=event,
        ENGSYS_REPOSITORY_VISIBILITY=visibility,
        ENGSYS_HOSTED_LABEL=None,
    )
    assert route.route(values)["data-runner"] == HOST


@pytest.mark.parametrize("event", ["push", "schedule", "workflow_dispatch"])
def test_a_missing_head_repository_does_not_matter_off_pull_requests(event: str) -> None:
    values = reviewed(GITHUB_EVENT_NAME=event, ENGSYS_HEAD_REPOSITORY="someone/example")
    assert route.route(values)["code-runner"] == VM


@pytest.mark.parametrize("event", ["push", "schedule", "workflow_dispatch"])
def test_public_default_branch_reads_on_the_host_and_executes_on_a_vm(event: str) -> None:
    outputs = route.route(reviewed(GITHUB_EVENT_NAME=event))
    assert outputs["data-runner"] == HOST
    assert outputs["code-runner"] == VM
    assert outputs["privileged-runner"] == VM


def test_public_default_branch_needs_the_vm_pool() -> None:
    values = reviewed(ENGSYS_VM_LABEL=None, ENGSYS_VM_RUNNER_GROUP=None)
    assert failure(values) == "This run needs ENGSYS_VM_LABEL and ENGSYS_VM_RUNNER_GROUP."


@pytest.mark.parametrize(
    ("key", "value"),
    [("ENGSYS_VM_LABEL", None), ("ENGSYS_VM_RUNNER_GROUP", None)],
)
def test_half_a_vm_pool_fails(key: str, value: None) -> None:
    assert "ENGSYS_VM" in failure(reviewed(**{key: value}))


@pytest.mark.parametrize(
    "changes",
    [
        {"GITHUB_REF": "refs/heads/feature"},
        {"GITHUB_REF_PROTECTED": "false"},
        {"GITHUB_REF": "refs/heads/main/x"},
    ],
)
def test_data_checks_off_the_default_branch_run_on_the_vm_pool(
    changes: dict[str, str | None],
) -> None:
    values = reviewed()
    for key, value in changes.items():
        if value is None:
            values.pop(key)
        else:
            values[key] = value
    outputs = route.route(values)
    assert outputs["code-runner"] == VM
    assert outputs["data-runner"] == VM


def test_pull_request_on_the_default_branch_ref_is_not_reviewed() -> None:
    values = settings(GITHUB_REF="refs/heads/main", GITHUB_REF_PROTECTED="true")
    assert route.route(values)["code-runner"] == VM


@pytest.mark.parametrize("visibility", ["public", "private", "internal"])
@pytest.mark.parametrize("name", ["ENGSYS_FALLBACK", "ENGSYS_FALLBACK_FORCE"])
@pytest.mark.parametrize(
    "values",
    [
        settings(),
        reviewed(),
        settings(
            ENGSYS_ALLOWED_EVENTS="pull_request_target",
            GITHUB_EVENT_NAME="pull_request_target",
        ),
    ],
)
def test_fallback_routes_everything_to_github_hosted(
    visibility: str, name: str, values: dict[str, str]
) -> None:
    outputs = route.route({**values, "ENGSYS_REPOSITORY_VISIBILITY": visibility, name: "true"})
    assert outputs["data-runner"] == HOSTED
    if values["GITHUB_EVENT_NAME"] != "pull_request_target":
        assert outputs["code-runner"] == HOSTED
        assert outputs["privileged-runner"] == HOSTED
    assert outputs["shards-per-job"] == "2"


@pytest.mark.parametrize("visibility", ["private", "internal"])
@pytest.mark.parametrize("name", ["ENGSYS_FALLBACK", "ENGSYS_FALLBACK_FORCE"])
@pytest.mark.parametrize("label", [None, ""])
def test_a_private_fallback_needs_the_hosted_label(
    visibility: str, name: str, label: str | None
) -> None:
    # Without the label the run would wait for the down pool; it fails instead.
    values = settings(ENGSYS_REPOSITORY_VISIBILITY=visibility, ENGSYS_HOSTED_LABEL=label)
    assert route.route(values)["code-runner"] == HOST
    message = failure({**values, name: "true"})
    assert message == "ENGSYS_HOSTED_LABEL must name a pinned x86-64 Ubuntu image."


def test_user_owned_repositories_use_github_hosted() -> None:
    values = settings(
        ENGSYS_OWNER_TYPE="User",
        ENGSYS_REPOSITORY_VISIBILITY="private",
        ENGSYS_VM_LABEL=None,
        ENGSYS_VM_RUNNER_GROUP=None,
        ENGSYS_RUNNER_LABEL=None,
        ENGSYS_GITHUB_RUNNER_GROUP=None,
    )
    outputs = route.route(values)
    assert outputs["code-runner"] == HOSTED
    assert outputs["shards-per-job"] == "2"


@pytest.mark.parametrize("value", ["", None])
def test_absent_fallback_means_no_fallback(value: str | None) -> None:
    values = settings(ENGSYS_FALLBACK=value, ENGSYS_FALLBACK_FORCE=value)
    assert route.route(values)["code-runner"] == VM


@pytest.mark.parametrize("name", ["ENGSYS_FALLBACK", "ENGSYS_FALLBACK_FORCE"])
@pytest.mark.parametrize("value", ["false", "TRUE", "1", " true"])
def test_other_fallback_values_fail(name: str, value: str) -> None:
    assert failure(settings(**{name: value})) == f"{name} must be absent or true."


def test_fallback_values_are_checked_in_private_repositories() -> None:
    values = settings(ENGSYS_REPOSITORY_VISIBILITY="private", ENGSYS_FALLBACK="yes")
    assert "ENGSYS_FALLBACK" in failure(values)


@pytest.mark.parametrize("event", ["", "pull_request_target", "issue_comment"])
def test_events_outside_the_workflow_fail(event: str) -> None:
    message = failure(settings(GITHUB_EVENT_NAME=event))
    assert message == f"Event {event or '(none)'} is not allowed for this workflow."


@pytest.mark.parametrize("events", ["", " , ", "push,Push", "push;schedule"])
def test_allowed_events_must_be_listed(events: str) -> None:
    message = failure(settings(ENGSYS_ALLOWED_EVENTS=events))
    assert message == "ENGSYS_ALLOWED_EVENTS must list the workflow's events."


def test_missing_allowed_events_fail() -> None:
    assert "ENGSYS_ALLOWED_EVENTS" in failure(settings(ENGSYS_ALLOWED_EVENTS=None))


@pytest.mark.parametrize("visibility", ["", "Public", "secret"])
def test_visibility_must_be_known(visibility: str) -> None:
    message = failure(settings(ENGSYS_REPOSITORY_VISIBILITY=visibility))
    assert message == "Missing or invalid ENGSYS_REPOSITORY_VISIBILITY."


@pytest.mark.parametrize("owner", ["", "organization", "Bot"])
def test_owner_type_must_be_known(owner: str) -> None:
    assert failure(settings(ENGSYS_OWNER_TYPE=owner)) == "Missing or invalid ENGSYS_OWNER_TYPE."


@pytest.mark.parametrize("branch", ["", "-main", "main branch", "b" * 256])
def test_default_branch_must_be_valid(branch: str) -> None:
    message = failure(settings(ENGSYS_DEFAULT_BRANCH=branch))
    assert message == "Missing or invalid ENGSYS_DEFAULT_BRANCH."


def test_long_default_branch_names_are_accepted() -> None:
    branch = "b" * 255
    values = reviewed(ENGSYS_DEFAULT_BRANCH=branch, GITHUB_REF=f"refs/heads/{branch}")
    assert route.route(values)["data-runner"] == HOST
    assert route.route(reviewed(ENGSYS_DEFAULT_BRANCH="rel/2.0_x-y"))["data-runner"] == VM


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("ENGSYS_VM_LABEL", ""),
        ("ENGSYS_VM_LABEL", "-vm"),
        ("ENGSYS_VM_LABEL", "vm label"),
        ("ENGSYS_VM_LABEL", "v" * 101),
        ("ENGSYS_VM_RUNNER_GROUP", ""),
        ("ENGSYS_VM_RUNNER_GROUP", "group.name"),
        ("ENGSYS_VM_RUNNER_GROUP", "g" * 64),
    ],
)
def test_vm_settings_are_validated(key: str, value: str) -> None:
    assert failure(settings(**{key: value})) == f"Missing or invalid {key}."


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("ENGSYS_RUNNER_LABEL", ""),
        ("ENGSYS_RUNNER_LABEL", "_host"),
        ("ENGSYS_GITHUB_RUNNER_GROUP", ""),
        ("ENGSYS_GITHUB_RUNNER_GROUP", "-group"),
    ],
)
def test_host_settings_are_validated(key: str, value: str) -> None:
    assert failure(reviewed(**{key: value})) == f"Missing or invalid {key}."


def test_longest_names_are_accepted() -> None:
    label = "v" * 100
    group = "g" * 63
    outputs = route.route(settings(ENGSYS_VM_LABEL=label, ENGSYS_VM_RUNNER_GROUP=group))
    assert json.loads(outputs["code-runner"]) == {"group": group, "labels": label}
    assert route.route(settings(ENGSYS_VM_LABEL="a.b_c-1"))["code-runner"] == json.dumps(
        {"group": "vm-group", "labels": "a.b_c-1"}
    )


@pytest.mark.parametrize(
    "label",
    [
        "",
        "ubuntu-latest",
        "self-hosted",
        "engsys-host",
        "ubuntu-26.04 ",
        "ubuntu-26.04\nx=1",
        "macos-latest-xlarge",
        "ubuntu-2604",
        "windows-11",
        "ubuntu-24.04-arm",
        "windows-2025",
        "windows-11-arm",
        "macos-15",
        "macos-15-intel",
        "macos-15-large",
        "macos-15-xlarge",
    ],
)
def test_hosted_label_must_be_a_pinned_image(label: str) -> None:
    message = failure(settings(ENGSYS_HOSTED_LABEL=label))
    assert message == "ENGSYS_HOSTED_LABEL must name a pinned x86-64 Ubuntu image."


@pytest.mark.parametrize(
    "label",
    ["ubuntu-24.04", "ubuntu-26.04"],
)
def test_pinned_hosted_images_are_accepted(label: str) -> None:
    outputs = route.route(settings(ENGSYS_FALLBACK="true", ENGSYS_HOSTED_LABEL=label))
    assert outputs["code-runner"] == json.dumps(label)


@pytest.mark.parametrize(
    "name",
    [
        "ENGSYS_MUTATION_SHARDS_PER_JOB",
        "ENGSYS_MUTATION_MAX_JOBS",
        "ENGSYS_MUTATION_MIN_MUTANTS_PER_SHARD",
    ],
)
@pytest.mark.parametrize("value", ["", "0", "-1", "01", "1.5", "1" * 19, " 1", None])
def test_mutation_settings_must_be_positive(name: str, value: str | None) -> None:
    assert failure(settings(**{name: value})) == f"{name} must be a positive whole number."


@pytest.mark.parametrize("value", ["0", ""])
def test_hosted_shards_are_validated_during_fallback(value: str) -> None:
    values = settings(ENGSYS_FALLBACK="true", ENGSYS_HOSTED_MUTATION_SHARDS_PER_JOB=value)
    assert "ENGSYS_HOSTED_MUTATION_SHARDS_PER_JOB" in failure(values)


@pytest.mark.parametrize("value", ["0", None])
def test_hosted_shards_are_checked_without_fallback(value: str | None) -> None:
    values = settings(ENGSYS_HOSTED_MUTATION_SHARDS_PER_JOB=value)
    assert "ENGSYS_HOSTED_MUTATION_SHARDS_PER_JOB" in failure(values)


def test_max_jobs_stays_within_the_matrix_limit() -> None:
    assert route.route(settings(ENGSYS_MUTATION_MAX_JOBS="256"))["max-jobs"] == "256"
    message = failure(settings(ENGSYS_MUTATION_MAX_JOBS="257"))
    assert message == "ENGSYS_MUTATION_MAX_JOBS must be at most 256."


def test_large_counts_are_accepted() -> None:
    big = "9" * 18
    outputs = route.route(settings(ENGSYS_MUTATION_MIN_MUTANTS_PER_SHARD=big))
    assert outputs["min-mutants-per-shard"] == big


def test_main_prints_outputs(capsys: pytest.CaptureFixture[str]) -> None:
    assert route.main(settings()) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == f"data-runner={VM}"
    assert lines[-1] == "min-mutants-per-shard=150"
    assert len(lines) == 7


def test_main_reports_failure(capsys: pytest.CaptureFixture[str]) -> None:
    assert route.main(settings(ENGSYS_OWNER_TYPE="")) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "Routing failed: Missing or invalid ENGSYS_OWNER_TYPE.\n"


def test_main_reads_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in list(os.environ):
        monkeypatch.delenv(key)
    for key, value in settings().items():
        monkeypatch.setenv(key, value)
    assert route.main() == 0


def test_script_runs_isolated_without_the_project() -> None:
    result = subprocess.run(
        [sys.executable, "-I", str(SCRIPT)],
        env=settings(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[1] == f"code-runner={VM}"


@pytest.mark.parametrize("event", ["pull_request", "pull_request_target"])
@pytest.mark.parametrize(
    ("head", "source"),
    [
        ("example-org/example", "same-repository"),
        ("Example-Org/Example", "same-repository"),
        ("someone/example", "fork"),
        ("example-org/example2", "fork"),
        ("", "fork"),
        (None, "fork"),
    ],
)
def test_pull_request_source(event: str, head: str | None, source: str) -> None:
    values = settings(
        ENGSYS_ALLOWED_EVENTS=event, GITHUB_EVENT_NAME=event, ENGSYS_HEAD_REPOSITORY=head
    )
    assert route.route(values)["pull-request-source"] == source


def test_pull_request_source_survives_fallback() -> None:
    values = settings(ENGSYS_FALLBACK="true", ENGSYS_HEAD_REPOSITORY="someone/example")
    assert route.route(values)["pull-request-source"] == "fork"


@pytest.mark.parametrize("event", ["push", "schedule", "workflow_dispatch"])
def test_other_events_have_no_pull_request_source(event: str) -> None:
    values = reviewed(GITHUB_EVENT_NAME=event, GITHUB_REPOSITORY=None)
    assert "pull-request-source" not in route.route(values)


@pytest.mark.parametrize(
    "repository",
    [None, "", "example", "/example", "example-org/", "a/b/c", "a b/c", "o/" + "r" * 101],
)
def test_pull_request_needs_the_repository(repository: str | None) -> None:
    message = failure(settings(GITHUB_REPOSITORY=repository))
    assert message == "Missing or invalid GITHUB_REPOSITORY."


def test_long_repository_names_are_accepted() -> None:
    name = "o" * 100 + "/" + "r" * 100
    values = settings(GITHUB_REPOSITORY=name, ENGSYS_HEAD_REPOSITORY=name)
    assert route.route(values)["pull-request-source"] == "same-repository"
    assert failure(settings(GITHUB_REPOSITORY="o" * 101 + "/r")).startswith("Missing")


@pytest.mark.parametrize(
    ("values", "keys"),
    [
        (settings(), {"data-runner", "code-runner", "privileged-runner", "pull-request-source"}),
        (
            settings(
                ENGSYS_ALLOWED_EVENTS="pull_request_target",
                GITHUB_EVENT_NAME="pull_request_target",
            ),
            {"data-runner", "pull-request-source"},
        ),
        (reviewed(), {"data-runner", "code-runner", "privileged-runner"}),
        (
            reviewed(ENGSYS_REPOSITORY_VISIBILITY="private"),
            {"data-runner", "code-runner", "privileged-runner"},
        ),
        (
            reviewed(
                ENGSYS_REPOSITORY_VISIBILITY="private",
                ENGSYS_VM_LABEL=None,
                ENGSYS_VM_RUNNER_GROUP=None,
            ),
            {"data-runner", "code-runner"},
        ),
        (
            settings(ENGSYS_FALLBACK="true"),
            {"data-runner", "code-runner", "privileged-runner", "pull-request-source"},
        ),
        (
            settings(
                ENGSYS_FALLBACK="true",
                ENGSYS_ALLOWED_EVENTS="pull_request_target",
                GITHUB_EVENT_NAME="pull_request_target",
            ),
            {"data-runner", "pull-request-source"},
        ),
        (reviewed(ENGSYS_FALLBACK="true"), {"data-runner", "code-runner", "privileged-runner"}),
    ],
)
def test_each_route_publishes_exactly_its_outputs(values: dict[str, str], keys: set[str]) -> None:
    common = {"shards-per-job", "max-jobs", "min-mutants-per-shard"}
    assert set(route.route(values)) == keys | common


@pytest.mark.parametrize(
    ("label", "group"),
    [("engsys-host", "vm-group"), ("engsys-vm", "host-group")],
)
def test_pools_must_not_overlap(label: str, group: str) -> None:
    message = failure(settings(ENGSYS_VM_LABEL=label, ENGSYS_VM_RUNNER_GROUP=group))
    assert message == "The host pool and the VM pool must not share a label or group."


def test_an_organization_repository_needs_a_pool() -> None:
    values = settings(
        ENGSYS_VM_LABEL=None,
        ENGSYS_VM_RUNNER_GROUP=None,
        ENGSYS_RUNNER_LABEL=None,
        ENGSYS_GITHUB_RUNNER_GROUP=None,
    )
    assert failure(values) == "An organization repository needs the host pool or the VM pool."


def test_a_pull_request_needs_the_vm_pool() -> None:
    values = settings(ENGSYS_VM_LABEL=None, ENGSYS_VM_RUNNER_GROUP=None)
    assert failure(values) == "This run needs ENGSYS_VM_LABEL and ENGSYS_VM_RUNNER_GROUP."


def test_reviewed_runs_and_data_runs_need_the_host_pool() -> None:
    message = "This run needs ENGSYS_RUNNER_LABEL and ENGSYS_GITHUB_RUNNER_GROUP."
    no_host = {"ENGSYS_RUNNER_LABEL": None, "ENGSYS_GITHUB_RUNNER_GROUP": None}
    assert failure(reviewed(**no_host)) == message
    target = settings(
        ENGSYS_ALLOWED_EVENTS="pull_request_target",
        GITHUB_EVENT_NAME="pull_request_target",
        **no_host,
    )
    assert failure(target) == message


def test_a_vm_only_organization_runs_pull_requests() -> None:
    values = settings(ENGSYS_RUNNER_LABEL=None, ENGSYS_GITHUB_RUNNER_GROUP=None)
    assert route.route(values)["code-runner"] == VM


@pytest.mark.parametrize("visibility", ["private", "internal"])
def test_hosted_label_is_optional_for_private_repositories(visibility: str) -> None:
    values = settings(ENGSYS_REPOSITORY_VISIBILITY=visibility, ENGSYS_HOSTED_LABEL=None)
    assert route.route(values)["code-runner"] == HOST
    values = settings(ENGSYS_REPOSITORY_VISIBILITY=visibility, ENGSYS_HOSTED_LABEL="bad")
    assert "ENGSYS_HOSTED_LABEL" in failure(values)


def test_public_repositories_need_the_hosted_label() -> None:
    assert "ENGSYS_HOSTED_LABEL" in failure(settings(ENGSYS_HOSTED_LABEL=None))


@pytest.mark.parametrize("label", ["engsys-vm\n", "engsys\tvm", "engsys-vm\r"])
def test_control_characters_in_labels_fail(label: str) -> None:
    assert failure(settings(ENGSYS_VM_LABEL=label)) == "Missing or invalid ENGSYS_VM_LABEL."


@pytest.mark.parametrize(
    "branch",
    ["release+stable", "release/2.0", "a_b-c.d", "_x"],
)
def test_valid_branch_names_are_accepted(branch: str) -> None:
    values = reviewed(ENGSYS_DEFAULT_BRANCH=branch, GITHUB_REF=f"refs/heads/{branch}")
    assert route.route(values)["data-runner"] == HOST


@pytest.mark.parametrize(
    "branch",
    [
        "release..stable",
        "a//b",
        "a/",
        "a.",
        "a.lock",
        "a/.hidden",
        ".hidden",
        "/a",
        "a b",
        "k\u212a",
    ],
)
def test_invalid_branch_names_fail(branch: str) -> None:
    assert (
        failure(settings(ENGSYS_DEFAULT_BRANCH=branch))
        == "Missing or invalid ENGSYS_DEFAULT_BRANCH."
    )


@pytest.mark.parametrize("protected", [None, "", "yes", "True"])
def test_reviewed_events_need_a_protection_flag(protected: str | None) -> None:
    values = reviewed(GITHUB_REF_PROTECTED=protected)
    if protected is None:
        values.pop("GITHUB_REF_PROTECTED", None)
    assert failure(values) == "GITHUB_REF_PROTECTED must be true or false."


@pytest.mark.parametrize("ref", [None, "", "main", "heads/main"])
def test_reviewed_events_need_a_ref(ref: str | None) -> None:
    values = reviewed(GITHUB_REF=ref)
    if ref is None:
        values.pop("GITHUB_REF", None)
    assert failure(values) == "Missing or invalid GITHUB_REF."


def test_pull_requests_do_not_need_the_protection_flag() -> None:
    values = settings(GITHUB_REF_PROTECTED=None, GITHUB_REF=None)
    assert route.route(values)["code-runner"] == VM


@pytest.mark.parametrize("head", ["example-org/k\u212aite", "a/b/c", "fork", " x/y"])
def test_malformed_head_repositories_fail(head: str) -> None:
    values = settings(GITHUB_REPOSITORY="example-org/kite", ENGSYS_HEAD_REPOSITORY=head)
    assert failure(values) == "Invalid ENGSYS_HEAD_REPOSITORY."


@pytest.mark.parametrize("visibility", ["private", "internal"])
@pytest.mark.parametrize(
    "values",
    [
        settings(),
        reviewed(),
        settings(
            ENGSYS_ALLOWED_EVENTS="pull_request_target",
            GITHUB_EVENT_NAME="pull_request_target",
        ),
        reviewed(GITHUB_REF="refs/heads/feature"),
    ],
)
def test_private_repositories_execute_on_the_host_pool(
    visibility: str, values: dict[str, str]
) -> None:
    outputs = route.route({**values, "ENGSYS_REPOSITORY_VISIBILITY": visibility})
    assert outputs["data-runner"] == HOST
    if values["GITHUB_EVENT_NAME"] != "pull_request_target":
        assert outputs["code-runner"] == HOST
        assert outputs["privileged-runner"] == VM


def test_private_repositories_without_a_vm_pool_have_no_privileged_runner() -> None:
    values = settings(
        ENGSYS_REPOSITORY_VISIBILITY="private", ENGSYS_VM_LABEL=None, ENGSYS_VM_RUNNER_GROUP=None
    )
    outputs = route.route(values)
    assert outputs["code-runner"] == HOST
    assert "privileged-runner" not in outputs


def test_private_repositories_need_the_host_pool() -> None:
    values = settings(
        ENGSYS_REPOSITORY_VISIBILITY="private",
        ENGSYS_RUNNER_LABEL=None,
        ENGSYS_GITHUB_RUNNER_GROUP=None,
    )
    assert failure(values) == "This run needs ENGSYS_RUNNER_LABEL and ENGSYS_GITHUB_RUNNER_GROUP."


@pytest.mark.parametrize(
    "ref",
    ["refs/heads/feature", "refs/heads/Main", "refs/heads/main/x", "refs/tags/main", "", None],
)
def test_a_manual_run_must_start_from_the_default_branch(ref: str | None) -> None:
    values = reviewed(GITHUB_EVENT_NAME="workflow_dispatch")
    if ref is None:
        values.pop("GITHUB_REF")
    else:
        values["GITHUB_REF"] = ref
    assert failure(values) == "Start a manual run from the default branch."


def test_a_manual_run_follows_the_configured_default_branch() -> None:
    values = reviewed(
        GITHUB_EVENT_NAME="workflow_dispatch",
        ENGSYS_DEFAULT_BRANCH="release/v2",
        GITHUB_REF="refs/heads/release/v2",
    )
    assert route.route(values)["data-runner"] == HOST
    values["GITHUB_REF"] = "refs/heads/main"
    assert failure(values) == "Start a manual run from the default branch."


@pytest.mark.parametrize("event", ["push", "schedule"])
def test_other_events_off_the_default_branch_are_not_refused(event: str) -> None:
    values = reviewed(GITHUB_EVENT_NAME=event, GITHUB_REF="refs/heads/feature")
    assert route.route(values)["data-runner"] == VM
