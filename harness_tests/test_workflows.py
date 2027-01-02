"""Check the workflows engsys's lanes add: pinned actions, no default permissions, no
expressions inside scripts, gates that need every job, and no duplicate check names."""

import importlib.util
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
WORKFLOW_NAMES = ["ci.yml", "data-checks.yml", "canary.yml", "report.yml"]
GATES = [
    ("ci.yml", "Tests and quality gate", {"plan", "mutation", "score"}),
    ("data-checks.yml", "File checks gate", {"thresholds"}),
]
# The check name of each gate on a release, which only a pull request into prod can post.
RELEASE_GATES = {
    "Tests and quality gate": "Release tests gate",
    "File checks gate": "Release file checks gate",
}

MATRICES = {
    ("ci.yml", "code"): ["Type check (mypy)", "Example configuration check"],
}


def gate_script():
    spec = importlib.util.spec_from_file_location("gate", ROOT / "ci" / "gate.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def job_text(name: str, job: str) -> str:
    text = "\n" + (WORKFLOWS / name).read_text().split("\njobs:\n", 1)[1]
    return re.split(r"\n  (?=\w+:\n)", text.split(f"\n  {job}:\n", 1)[1], maxsplit=1)[0]


USES = re.compile(r"uses:\s*([^\s#]+)")
PINNED = re.compile(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}")
BLOCK_RUN = re.compile(r"^(\s*)(?:- )?run: [|>]-?\s*$")


def workflow_lines(name: str) -> list[str]:
    return (WORKFLOWS / name).read_text().splitlines()


@pytest.mark.parametrize("name", WORKFLOW_NAMES)
def test_workflows_pin_actions_and_drop_default_permissions(name):
    lines = workflow_lines(name)
    for line in lines:
        for action in USES.findall(line):
            assert PINNED.fullmatch(action), action
    assert "permissions: {}" in lines


@pytest.mark.parametrize("name", WORKFLOW_NAMES)
def test_workflows_never_expand_expressions_inside_scripts(name):
    indent = None
    for line in workflow_lines(name):
        if indent is not None:
            if line.strip() and len(line) - len(line.lstrip()) <= indent:
                indent = None
            else:
                assert "${{" not in line, line
                continue
        block = BLOCK_RUN.match(line)
        if block:
            indent = len(block.group(1))
        elif line.strip().startswith(("run:", "- run:")):
            assert "${{" not in line, line


def jobs_and_needs(name: str, gate: str) -> tuple[list[str], list[str]]:
    text = (WORKFLOWS / name).read_text()
    jobs = re.findall(r"^  ([\w-]+):\n", text.split("\njobs:\n", 1)[1], re.MULTILINE)
    needs = re.search(rf"  {gate}:\n(?:.*\n)*?    needs: \[(.*)\]", text)
    assert needs is not None
    return jobs, needs.group(1).split(", ")


@pytest.mark.parametrize(
    ("name", "check", "may_skip"),
    GATES,
)
def test_gates_need_every_job_and_use_the_gate_script(name, check, may_skip):
    jobs, needs = jobs_and_needs(name, "gate")
    assert sorted(needs) == sorted(job for job in jobs if job != "gate")
    text = (WORKFLOWS / name).read_text()
    gate = text.split("\n  gate:\n", 1)[1]
    assert yaml.safe_load(text)["jobs"]["gate"]["name"] == (
        f"${{{{ github.base_ref == 'prod' && '{RELEASE_GATES[check]}' || '{check}' }}}}"
    )
    assert "if: ${{ always() }}" in gate
    assert "python3 -I trusted/ci/gate.py" in gate and "expected" not in gate
    assert set(re.findall(r"--may-skip (\w+)", gate)) == may_skip
    assert set(needs) == gate_script().REQUIRED[check]
    # The key the workflow passes may be an older name, which the default branch knows.
    key = re.search(r'--name "([^"]+)"', gate).group(1)
    assert gate_script().REQUIRED[key] == gate_script().REQUIRED[check]


@pytest.mark.parametrize(("key", "names"), sorted(MATRICES.items()))
def test_check_matrices_keep_every_mandatory_check(key, names):
    name, job = key
    assert re.findall(r"- \{ name: ([^,]+), check:", job_text(name, job)) == names


def test_ci_keeps_rerun_evidence_and_fails_pipelines():
    text = (WORKFLOWS / "ci.yml").read_text()
    assert "defaults:\n  run:\n    shell: bash\n" in text
    assert text.count("overwrite: true") == 2
    planned = "${{ needs.plan.outputs.attempt }}"
    assert f"name: mutation-job-{planned}-${{{{ matrix.job }}}}" in text
    assert text.count(f"name: mutation-plan-{planned}") == 2
    assert f"pattern: mutation-job-{planned}-*" in text
    route = job_text("ci.yml", "route")
    assert "github.event.pull_request.base.sha" in route
    # A release into prod trusts main's tip, never prod's older copy of the trusted code.
    trusted = "(github.base_ref == 'prod' && github.event.repository.default_branch)"
    assert route.index(trusted) < route.index("github.event.pull_request.base.sha")
    # A release's run is named after the prod commit that it merged with, and the release
    # check compares that name with prod's current commit.
    name = yaml.safe_load(text)["run-name"]
    assert (
        "format('Release test of #{0} against prod {1}', "
        "github.event.pull_request.number, github.event.pull_request.base.sha)"
    ) in name
    assert name.startswith("${{ github.base_ref == 'prod'") and name.endswith("|| ' ' }}")


MAIN_EVENTS = ("push:", "schedule:", "workflow_dispatch:")


def test_no_two_workflows_on_main_share_a_job_name():
    """Rulesets require checks by name, so one commit must not carry two with the same name."""
    seen: dict[str, str] = {}
    for path in sorted(WORKFLOWS.glob("*.yml")):
        text = path.read_text()
        # The triggers run to the next top-level key, whatever blank lines they hold.
        triggers = re.split(r"\n(?=[^\s#])", text.split("\non:\n", 1)[1], maxsplit=1)[0]
        if not any(event in triggers for event in MAIN_EVENTS) or path.name == "canary.yml":
            continue
        body = text.split("\njobs:\n", 1)[1]
        names = re.findall(r"^    name: (.+)$", body, re.MULTILINE)
        names += re.findall(r"- \{ name: ([^,]+),", body)
        for job in names:
            if "${{" in job:
                continue
            assert job not in seen, f"{job} in {seen.get(job)} and {path.name}"
            seen[job] = path.name


def test_duplicate_guard_reads_triggers_past_blank_lines(tmp_path, monkeypatch):
    for name in ("first.yml", "second.yml"):
        events = "  pull_request:\n\n  push:\n    branches: [main]\n"
        jobs = "  unit:\n    name: Unit tests\n"
        (tmp_path / name).write_text(f"name: x\non:\n{events}\njobs:\n{jobs}")
    monkeypatch.setattr(sys.modules[__name__], "WORKFLOWS", tmp_path)
    with pytest.raises(AssertionError, match="Unit tests"):
        test_no_two_workflows_on_main_share_a_job_name()


def jobs(name: str) -> dict:
    """A workflow's jobs as parsed YAML, so comments never satisfy a test."""
    return yaml.safe_load((WORKFLOWS / name).read_text())["jobs"]


def step(job: dict, step_id: str) -> dict:
    return next(item for item in job["steps"] if item.get("id") == step_id)


def test_coverage_reports_even_when_a_unit_test_fails():
    found = jobs("ci.yml")
    unit, coverage = found["unit"], found["coverage"]
    assert step(unit, "upload")["if"] == "${{ !cancelled() }}"
    assert coverage["if"] == "${{ !cancelled() && needs.route.result == 'success' }}"
    # Never skipped for a missing report: it fails instead.
    first = coverage["steps"][0]
    assert first["if"] == "${{ needs.unit.outputs.coverage-id == '' }}"
    assert 'raise SystemExit("Unit tests produced no coverage report.")' in first["run"]
    assert all("coverage-id != ''" not in str(item.get("if", "")) for item in coverage["steps"])


def test_mutation_waits_for_unit_tests_and_coverage():
    """A run that fails its tests or its coverage threshold cannot pass, so its mutation
    parts would only hold VMs that other jobs need. Skipped parts still fail the gate,
    which skips mutation only when the plan has no jobs."""
    found = jobs("ci.yml")
    assert found["mutation"]["needs"] == ["route", "plan", "unit", "coverage"]
    # No status function, so GitHub adds success(): any failed need skips the parts.
    assert found["mutation"]["if"] == "${{ needs.plan.outputs.jobs != '[]' }}"
    # Parts skipped for a failed need are not scored, so the run reports one failure.
    assert found["score"]["if"] == (
        "${{ always() && needs.plan.result == 'success' && (needs.plan.outputs.jobs == '[]'"
        " || needs.mutation.result != 'skipped') }}"
    )
    starter = yaml.safe_load((ROOT / "docs/examples/ci/tests-and-quality.yml").read_text())
    mutation = starter["jobs"]["mutation"]
    assert mutation["needs"] == ["route", "unit", "coverage"]
    assert "if" not in mutation
    assert starter["jobs"]["score"]["if"] == (
        "${{ !cancelled() && needs.route.result == 'success'"
        " && needs.mutation.result != 'skipped' }}"
    )


def test_ci_runs_on_pull_requests_main_a_schedule_and_dispatch():
    """A pull request into prod is a release, and its run is the release's full check."""
    on = yaml.safe_load((WORKFLOWS / "ci.yml").read_text())[True]
    assert on == {
        "pull_request": {"branches": ["main", "prod"]},
        "push": {"branches": ["main"]},
        "schedule": [{"cron": "7 8 * * 1"}],
        "workflow_dispatch": None,
    }


def test_no_old_workflow_remains():
    assert not (WORKFLOWS / "pilot-ci.yml").exists()
    assert not (WORKFLOWS / "pr-quality.yml").exists()


def test_ci_concurrency_keeps_push_runs_apart_from_other_events():
    concurrency = yaml.safe_load((WORKFLOWS / "ci.yml").read_text())["concurrency"]
    assert concurrency == {
        "group": "ci-${{ github.event.pull_request.number"
        " || format('{0}-{1}', github.event_name, github.ref) }}",
        "cancel-in-progress": "${{ github.event_name == 'pull_request' }}",
    }


def test_ci_skips_mutation_only_on_a_push():
    found = jobs("ci.yml")
    assert "data" not in found
    gate = found["gate"]["steps"][1]
    assert gate["env"]["EVENT"] == "${{ github.event_name }}"
    assert 'set -- --name "Tests and quality gate"\n' in gate["run"]
    assert "--may-skip data" not in gate["run"]
    assert (
        'if [ "$EVENT" = push ]; then set -- "$@" --may-skip plan --may-skip score; fi\n'
        in gate["run"]
    )
    assert found["plan"]["if"] == "${{ github.event_name != 'push' }}"
    assert found["plan"]["name"] == (
        "${{ github.base_ref == 'prod' && 'Full mutation test plan' || 'Mutation test plan' }}"
    )
    plan = job_text("ci.yml", "plan")
    assert "SCOPE: ${{ github.base_ref == 'prod' && 'full' || 'auto' }}" in plan
    assert '--scope "$SCOPE"' in plan


def refusal(event: str, ref: str, default: str = "main") -> int:
    """Run the refusal step's script as the workflow would, and return its exit status."""
    script = jobs("ci.yml")["route"]["steps"][0]["run"]
    env = {"PATH": os.environ["PATH"], "EVENT": event, "REF": ref, "DEFAULT": default}
    return subprocess.run(["bash", "-c", script], env=env, capture_output=True).returncode


def test_ci_refuses_a_run_from_another_branch_before_any_checkout():
    route = jobs("ci.yml")["route"]
    first = route["steps"][0]
    assert first["name"] == "Refuse a run from another branch"
    assert "if" not in first
    assert "uses" not in first
    assert first["env"] == {
        "EVENT": "${{ github.event_name }}",
        "REF": "${{ github.ref }}",
        "DEFAULT": "${{ github.event.repository.default_branch }}",
    }
    for event in ("workflow_dispatch", "push", "schedule"):
        for ref in ("refs/heads/feature", "refs/heads/Main", "refs/tags/main", ""):
            assert refusal(event, ref) == 1, (event, ref)
        assert refusal(event, "refs/heads/main") == 0, event
    assert refusal("workflow_dispatch", "refs/heads/release/v2", "release/v2") == 0
    assert refusal("workflow_dispatch", "refs/heads/main", "release/v2") == 1
    assert refusal("pull_request", "refs/pull/1/merge") == 0
    # No step overrides the implicit success() condition, so a refusal stops the job.
    assert all("if" not in item for item in route["steps"])


def test_no_ci_job_or_step_continues_on_error():
    """A refused or failed step must fail its job, so nothing runs on missing outputs."""
    for name, job in jobs("ci.yml").items():
        assert "continue-on-error" not in job, name
        for item in job.get("steps", []):
            assert "continue-on-error" not in item, (name, item.get("name"))


def test_hosted_jobs_use_the_pinned_default_branch_commit():
    text = (WORKFLOWS / "ci.yml").read_text()
    assert "|| github.event.repository.default_branch }}" in job_text("ci.yml", "route")
    # The gate falls back to the default branch only when Route failed, which fails it.
    assert text.count("|| github.event.repository.default_branch }}") == 2
    assert "ref: ${{ needs.route.outputs.trusted-sha }}" in text
    for job in ("coverage", "plan", "score"):
        body = text.split(f"\n  {job}:\n", 1)[1].split("\n\n  ", 1)[0]
        assert re.search(r"needs: (\[route\b|route$)", body, re.MULTILINE), job


def test_ci_reads_the_scoring_settings_from_the_default_branch():
    # The coverage check, the plan and the score read the default branch, never the subject.
    ci = jobs("ci.yml")
    for name in ("coverage", "plan", "score"):
        runs = "\n".join(step.get("run", "") for step in ci[name]["steps"])
        assert re.findall(r"--trusted\s+(\S+)", runs) == ["../trusted"]
    pinned = {"ref": "${{ needs.route.outputs.trusted-sha }}", "path": "trusted"}
    for name in ("coverage", "plan", "score"):
        checkouts = [step.get("with", {}) for step in ci[name]["steps"]]
        assert any(pinned.items() <= options.items() for options in checkouts)


def test_promotion_verifier_expects_every_ci_yml_job():
    """Every job name in ci.yml, matrix entries included, is expected, except mutation parts.

    It lives here, not in tests/, because the mutation run copies only the paths that
    pyproject.toml lists, and .github is not one of them.
    """
    spec = importlib.util.spec_from_file_location(
        "verify_promotion", ROOT / "ci" / "verify_promotion.py"
    )
    verifier = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(verifier)
    text = (WORKFLOWS / "ci.yml").read_text()
    names = set(re.findall(r"^    name: (.+)$", text, re.MULTILINE))
    names |= set(re.findall(r"- \{ name: ([^,]+), check:", text))
    # The plan and gate jobs' names say whether the run was a release; the verifier expects
    # the release's names.
    names |= {"Full mutation test plan", RELEASE_GATES["Tests and quality gate"]}
    assert {name for name in names if "${{" not in name} == verifier.EXPECTED


def route_script():
    spec = importlib.util.spec_from_file_location("route", ROOT / "ci" / "route.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("pool", ["host", "vm"])
def test_the_canary_targets_the_named_pool(pool):
    """The monitor may dispatch the canary in any repository; the route ignores visibility."""
    route = yaml.safe_load((WORKFLOWS / "canary.yml").read_text())["jobs"]["route"]
    step = next(step for step in route["steps"] if step.get("id") == "route")
    chosen = re.search(
        r"inputs\.pool == 'host' && steps\.route\.outputs\.([\w-]+) \|\| "
        r"steps\.route\.outputs\.([\w-]+)",
        route["outputs"]["runner"],
    )
    assert chosen is not None
    env = {key: value for key, value in step["env"].items() if "${{" not in str(value)}
    env.update(
        {
            "ENGSYS_OWNER_TYPE": "Organization",
            "ENGSYS_DEFAULT_BRANCH": "main",
            "GITHUB_EVENT_NAME": "workflow_dispatch",
            "GITHUB_REF": "refs/heads/main",
            "GITHUB_REF_PROTECTED": "true",
            "GITHUB_REPOSITORY": "example-org/example",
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
    )
    routed = route_script().route(env)
    runner = routed[chosen.group(1) if pool == "host" else chosen.group(2)]
    assert runner == f'{{"group": "{pool}-group", "labels": "engsys-{pool}"}}'


def test_reports_run_one_at_a_time_and_none_is_dropped():
    found = yaml.safe_load((WORKFLOWS / "report.yml").read_text())
    assert found["concurrency"] == {
        "group": "report-failed-runs",
        "cancel-in-progress": False,
        "queue": "max",
    }
    assert "concurrency" not in found["jobs"]["report"]


def test_the_report_refuses_other_runs_and_runs_only_mains_script():
    found = yaml.safe_load((WORKFLOWS / "report.yml").read_text())
    assert found[True] == {
        "workflow_run": {
            "workflows": ["Tests and quality"],
            "branches": ["main"],
            "types": ["completed"],
        }
    }
    job = found["jobs"]["report"]
    assert " ".join(job["if"].split()) == (
        "${{ (github.event.workflow_run.event == 'push'"
        " || github.event.workflow_run.event == 'schedule'"
        " || github.event.workflow_run.event == 'workflow_dispatch')"
        " && github.event.workflow_run.head_branch == github.event.repository.default_branch"
        " && github.event.workflow_run.head_repository.full_name == github.repository }}"
    )
    checkout, script = job["steps"]
    assert checkout["with"] == {
        "ref": "${{ github.workflow_sha }}",
        "path": "trusted",
        "persist-credentials": False,
        "sparse-checkout": "ci/report_failure.py",
        "sparse-checkout-cone-mode": False,
    }
    assert script["run"] == "python3 -I trusted/ci/report_failure.py"


def test_promotion_verifier_expects_every_file_check_job():
    spec = importlib.util.spec_from_file_location(
        "verify_promotion", ROOT / "ci" / "verify_promotion.py"
    )
    verifier = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(verifier)
    names = {job["name"] for key, job in jobs("data-checks.yml").items() if key != "gate"}
    names |= {RELEASE_GATES["File checks gate"]}
    assert names == verifier.FILE_CHECK_JOBS
