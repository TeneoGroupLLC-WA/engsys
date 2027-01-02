"""Check the workflows that ci.yml will call, so that the VM pool's runner group can be
limited to them (issue #125)."""

import re
from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
CALLED = {"code-checks.yml": ["code", "unit"], "code-mutation.yml": ["mutation"]}
# A fork's pull request goes to a hosted runner, whatever the caller passes.
RUNS_ON = (
    "${{ fromJSON(startsWith(github.event_name, 'pull_request') "
    "&& github.event.pull_request.head.repo.full_name != github.repository "
    "&& '\"ubuntu-24.04\"' || inputs.runner) }}"
)
# Where ci.yml reads an earlier job, a called workflow reads an input.
INPUTS = {
    "needs.plan.outputs.jobs": "inputs.jobs",
    "needs.plan.outputs.attempt": "inputs.plan-attempt",
    "needs.route.outputs.shards-per-job": "inputs.shards-per-job",
}


def load(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text())


def as_input(value):
    text = yaml.safe_dump(value)
    for old, new in INPUTS.items():
        text = text.replace(old, new)
    return yaml.safe_load(text)


@pytest.mark.parametrize("name", CALLED)
def test_only_a_caller_can_start_the_workflow(name):
    workflow = load(name)
    # PyYAML reads the key "on" as true.
    assert list(workflow[True]) == ["workflow_call"]
    assert workflow["permissions"] == {}
    assert list(workflow["jobs"]) == CALLED[name]


@pytest.mark.parametrize("name", CALLED)
def test_every_job_keeps_a_forks_pull_request_off_the_callers_runner(name):
    for job in load(name)["jobs"].values():
        assert job["runs-on"] == RUNS_ON
        assert job["permissions"] == {"contents": "read"}


@pytest.mark.parametrize("name", CALLED)
def test_actions_are_pinned_and_scripts_expand_no_expression(name):
    for job in load(name)["jobs"].values():
        for step in job["steps"]:
            if "uses" in step:
                assert re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", step["uses"])
            assert "${{" not in step.get("run", "")


# Until ci.yml calls these files, each job is a second copy of ci.yml's, and a change to
# one must reach the other.
@pytest.mark.parametrize(("name", "job"), [(n, j) for n, jobs in CALLED.items() for j in jobs])
def test_a_called_job_does_what_the_job_in_ci_does(name, job):
    ci, called = load("ci.yml"), load(name)
    original, copy = as_input(ci["jobs"][job]), dict(called["jobs"][job])
    for key in ("runs-on", "needs", "if"):
        original.pop(key, None)
    # A called job keeps no "needs" or "if" of its own: a skipped job doesn't fail the call.
    del copy["runs-on"]
    assert copy == original
    assert (called["env"], called["defaults"]) == (ci["env"], ci["defaults"])


def test_every_input_is_required_and_the_unit_evidence_is_passed_back():
    for name in CALLED:
        for setting in load(name)[True]["workflow_call"]["inputs"].values():
            assert setting == {"type": "string", "required": True}
    outputs = load("code-checks.yml")[True]["workflow_call"]["outputs"]
    assert outputs == {
        key: {"value": f"${{{{ jobs.unit.outputs.{key} }}}}"} for key in ("coverage-id", "attempt")
    }
