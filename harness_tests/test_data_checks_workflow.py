"""Check that the data-only lane's workflow runs only from the default branch's copy."""

import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"


def test_file_checks_run_for_every_event_and_never_on_pull_request():
    """GitHub runs the default branch's copy on pull_request_target, so a pull request
    cannot change its own file checks. pull_request would run the pull request's copy.
    A merge queue run loads the queue commit's copy, which a maintainer approved."""
    text = (WORKFLOWS / "data-checks.yml").read_text()
    triggers = text.split("\non:\n", 1)[1].split("\npermissions:", 1)[0]
    assert re.findall(r"^  (\w+):", triggers, re.MULTILINE) == [
        "pull_request_target",
        "push",
        "merge_group",
        "schedule",
        "workflow_dispatch",
    ]
    assert "secrets." not in text and "environment:" not in text
    assert "github.event.pull_request.head.sha }}" in text
    for line in text.splitlines():
        assert "head.ref" not in line and "pull_request.title" not in line


CHECKS = {
    "lint": "Lint (Ruff)",
    "format": "Format (Ruff)",
    "static-analysis": "Security lint (Bandit)",
    "dependency-audit": "Dependency vulnerabilities (pip-audit)",
    "secret-scan": "Secret scan (Gitleaks)",
}
DATA_RUNNER = "${{ fromJSON(needs.route.outputs.data-runner) }}"
# Route checks out the default branch: on a merge queue run its tip, never the queue commit,
# and otherwise the workflow's commit. Route pins that commit, and every later job uses it.
ROUTE_REF = (
    "${{ (github.event_name == 'merge_group' && github.event.repository.default_branch)"
    " || github.workflow_sha }}"
)
PINNED_REF = "${{ needs.route.outputs.trusted-sha }}"
GATE_REF = (
    "${{ needs.route.outputs.trusted-sha"
    " || (github.event_name == 'merge_group' && github.event.repository.default_branch)"
    " || github.workflow_sha }}"
)
REFS = {"route": ROUTE_REF, "gate": GATE_REF}
SECRETS = re.compile(r"\bsecrets\s*(\.|\[)")


def workflow(text: str | None = None) -> dict:
    return yaml.safe_load(text if text is not None else (WORKFLOWS / "data-checks.yml").read_text())


def checks_problems(data: dict) -> list[str]:
    """What breaks the data lane's contract in a parsed workflow, so variants can be tested."""
    problems = []
    jobs = data["jobs"]
    steps = None
    for job, name in CHECKS.items():
        body = jobs.get(job)
        if body is None:
            problems.append(f"{job} missing")
            continue
        if "strategy" in body:
            problems.append(f"{job} is a matrix")
        if body.get("name") != name or body.get("env") != {"CHECK": job}:
            problems.append(f"{job} name or check")
        if body.get("runs-on") != DATA_RUNNER or body.get("needs") != "route":
            problems.append(f"{job} runner")
        if steps is None:
            steps = body.get("steps")
        elif body.get("steps") != steps:
            problems.append(f"{job} steps differ")
    for job, body in jobs.items():
        allowed = {"contents": "read"}
        # Protected changes reads reviews, and Route's queue group check reads pull requests.
        if job in {"thresholds", "route"}:
            allowed["pull-requests"] = "read"
        permissions = body.get("permissions")
        if not isinstance(permissions, dict) or not permissions.items() <= allowed.items():
            problems.append(f"{job} permissions")
        for step in body.get("steps", []):
            uses = step.get("uses", "")
            if uses.startswith("actions/checkout@") and step["with"].get("ref") != REFS.get(
                job, PINNED_REF
            ):
                problems.append(f"{job} checkout ref")
            if uses.startswith("actions/checkout@") and step["with"].get("persist-credentials"):
                problems.append(f"{job} persists credentials")
    if data.get("permissions") != {}:
        problems.append("default permissions")
    return problems


def test_the_data_lane_keeps_its_contract():
    data = workflow()
    assert checks_problems(data) == []
    assert data["jobs"]["gate"]["needs"] == ["route", *CHECKS, "thresholds"]
    pin = data["jobs"]["route"]["steps"][2]
    assert pin["id"] == "pin" and "git -C trusted rev-parse --verify HEAD" in pin["run"]
    assert data["jobs"]["route"]["outputs"]["trusted-sha"] == (
        "${{ steps.pin.outputs.trusted-sha }}"
    )
    assert data[True]["merge_group"] == {"types": ["checks_requested"]}
    # PyYAML reads the bare key on as True.
    trigger = data[True]["pull_request_target"]
    assert trigger["branches"] == ["main", "prod"]
    assert trigger["types"] == ["opened", "synchronize", "reopened", "edited"]
    assert data[True]["push"] == {"branches": ["main"]}
    assert data[True]["schedule"] == [{"cron": "7 8 * * 1"}]
    assert data["concurrency"] == {
        "group": "data-checks-${{ github.event.pull_request.number"
        " || format('{0}-{1}', github.event_name, github.ref) }}",
        "cancel-in-progress": "${{ github.event_name == 'pull_request_target' }}",
    }


def test_file_checks_refuse_a_run_from_another_branch_before_any_checkout():
    steps = workflow()["jobs"]["route"]["steps"]
    assert steps[0]["name"] == "Refuse a run from another branch"
    assert 'os.environ["EVENT"] != "pull_request_target"' in steps[0]["run"]
    assert 'default = "refs/heads/" + os.environ["DEFAULT"]' in steps[0]["run"]
    # A merge queue run must be for the default branch, compared exactly.
    assert 'if os.environ["QUEUE_BASE"] != default:' in steps[0]["run"]
    assert steps[0]["env"]["QUEUE_BASE"] == "${{ github.event.merge_group.base_ref }}"
    group = steps[3]
    assert group["name"] == "Refuse a queue group that holds a fork's code"
    assert group["run"] == "python3 -I trusted/ci/queue_entry.py --group" and "if" not in group
    assert group["env"]["ENGSYS_QUEUE_SHA"] == "${{ github.event.merge_group.head_sha }}"
    assert steps[4]["env"]["ENGSYS_ALLOWED_EVENTS"] == (
        "merge_group,pull_request_target,push,schedule,workflow_dispatch"
    )


def refusal(event: str, ref: str, queue_base: str = "", default: str = "main") -> int:
    """Run the guard's script as the workflow would, and return its exit status."""
    script = workflow()["jobs"]["route"]["steps"][0]["run"]
    env = {"PATH": os.environ["PATH"], "EVENT": event, "REF": ref, "DEFAULT": default}
    env["QUEUE_BASE"] = queue_base
    return subprocess.run(["bash", "-c", script], env=env, capture_output=True).returncode


def test_the_guard_accepts_only_a_queue_run_for_the_default_branch():
    queue = "refs/heads/gh-readonly-queue/main/pr-7-" + "a" * 40
    assert refusal("merge_group", queue, "refs/heads/main") == 0
    for base in ("refs/heads/prod", "refs/heads/Main", "main", ""):
        assert refusal("merge_group", queue, base) == 1, base
    assert refusal("pull_request_target", "refs/heads/main") == 0
    for event in ("push", "schedule", "workflow_dispatch"):
        assert refusal(event, "refs/heads/main") == 0, event
        assert refusal(event, queue, "refs/heads/main") == 1, event


def test_each_event_reads_its_own_files():
    """A pull request fetches its head as data, and a merge queue run its queue commit;
    another event writes its own commit."""
    steps = {step.get("name"): step for step in workflow()["jobs"]["lint"]["steps"]}
    fetch = steps["Fetch the pull request or the queue commit as data"]
    assert fetch["if"] == (
        "${{ github.event_name == 'pull_request_target' || github.event_name == 'merge_group' }}"
    )
    assert '--queue-ref "$QUEUE_REF"' in fetch["run"] and '--pull "$PULL"' in fetch["run"]
    assert fetch["env"]["QUEUE_REF"] == "${{ github.event.merge_group.head_ref }}"
    assert fetch["env"]["HEAD"] == (
        "${{ github.event.pull_request.head.sha || github.event.merge_group.head_sha }}"
    )
    local = steps["Write the commit's files as data"]
    assert local["if"] == (
        "${{ github.event_name != 'pull_request_target' && github.event_name != 'merge_group' }}"
    )
    assert local["env"]["HEAD"] == "${{ github.workflow_sha }}"
    assert "--local --git-dir trusted/.git" in local["run"]
    suppressions = steps["List new suppressions for the reviewer"]
    assert "github.event_name == 'pull_request_target'" in suppressions["if"]
    # A queue run's secret scan reads the commits up to the queue commit.
    assert steps["Run the check"]["env"]["HEAD"] == (
        "${{ github.event.pull_request.head.sha || github.event.merge_group.head_sha }}"
    )
    check = steps["Run the check"]["run"]
    assert '{ [ "$EVENT" = pull_request_target ] || [ "$EVENT" = merge_group ]; }' in check
    assert '--range "$BASE..$HEAD"' in check and "--git-dir trusted/.git --range=--all" in check
    trusted = steps["Check out the default branch into trusted/"]["with"]
    assert trusted["fetch-depth"] == (
        "${{ github.event_name != 'pull_request_target' && github.event_name != 'merge_group'"
        " && env.CHECK == 'secret-scan' && '0' || '1' }}"
    )


def test_only_a_pull_request_into_the_default_branch_or_the_queue_checks_thresholds():
    jobs = workflow()["jobs"]
    assert jobs["thresholds"]["if"] == (
        "${{ github.event_name == 'merge_group' || (github.event_name == 'pull_request_target'"
        " && github.event.pull_request.base.ref == github.event.repository.default_branch) }}"
    )
    gate = jobs["gate"]["steps"][1]["run"]
    # A merge queue run never lets Protected changes skip.
    assert 'if [ "$EVENT" = merge_group ]; then\n  :\nelif [ "$EVENT" != pull_request_target ]' in (
        gate
    )
    assert '|| [ "$BASE" != "$DEFAULT" ]; then' in gate


def test_a_merge_queue_run_judges_the_queued_pull_request_s_current_head():
    steps = {step.get("name"): step for step in workflow()["jobs"]["thresholds"]["steps"]}
    queue = steps["Name the queued pull request and check that the queue commit merges its head"]
    assert queue["id"] == "queue"
    assert queue["if"] == "${{ github.event_name == 'merge_group' }}"
    assert queue["run"] == 'python3 -I trusted/ci/queue_entry.py >> "$GITHUB_OUTPUT"'
    assert queue["env"]["ENGSYS_QUEUE_REF"] == "${{ github.event.merge_group.head_ref }}"
    assert queue["env"]["ENGSYS_QUEUE_SHA"] == "${{ github.event.merge_group.head_sha }}"
    fetch = steps["Fetch the pull request as data"]
    assert "if" not in fetch
    assert fetch["env"]["PULL"] == (
        "${{ github.event.pull_request.number || steps.queue.outputs.pull }}"
    )
    assert fetch["env"]["HEAD"] == (
        "${{ github.event.pull_request.head.sha || steps.queue.outputs.head }}"
    )
    assert '--pull "$PULL"' in fetch["run"] and "--queue-ref" not in fetch["run"]


def test_no_job_reads_a_secret():
    text = (WORKFLOWS / "data-checks.yml").read_text()
    assert not SECRETS.search(text)
    assert SECRETS.search("x: ${{ secrets['A'] }}") and SECRETS.search("${{ secrets.A }}")


def test_each_check_installs_the_pinned_uv_never_setup_uv():
    """setup-uv runs a uv from the runner's tool cache, which a persistent listener keeps."""
    text = (WORKFLOWS / "data-checks.yml").read_text()
    assert "astral-sh/setup-uv@" not in text
    steps = workflow()["jobs"]["lint"]["steps"]
    names = [step.get("name", "") for step in steps]
    install = steps[names.index("Provide the pinned uv")]["run"]
    assert 'python3 -I trusted/ci/install_tool.py uv --bin "$RUNNER_TEMP/engsys-uv"' in install
    assert 'echo "$RUNNER_TEMP/engsys-uv" >> "$GITHUB_PATH"' in install
    assert names.index("Provide the pinned uv") < names.index(
        "Install the trusted tools from ci/checks/uv.lock"
    )


def test_ci_has_no_data_job():
    """The data checks run only in data-checks.yml, for every event."""
    assert "data" not in yaml.safe_load((WORKFLOWS / "ci.yml").read_text())["jobs"]


def test_thresholds_compare_with_the_merge_base():
    steps = workflow()["jobs"]["thresholds"]["steps"]
    extract, check = steps[-2]["run"], steps[-1]["run"]
    assert '--extract-base "$BASE"' in extract
    assert steps[-2]["env"]["BASE"] == "${{ steps.fetch.outputs.merge-base }}"
    assert '--base "$RUNNER_TEMP/base-gates.toml"' in check


def test_protected_changes_read_main_s_list_and_never_run_on_a_review():
    job = workflow()["jobs"]["thresholds"]
    assert job["name"] == "Protected changes"
    step = job["steps"][-1]
    # The list comes from main's checkout, and the diff from the merge base to the head.
    assert "--protected trusted/ci/protected.toml" in step["run"]
    assert '--git-dir "$RUNNER_TEMP/subject.git"' in step["run"]
    assert '--merge-base "$BASE"' in step["run"]
    assert step["env"]["BASE"] == "${{ steps.fetch.outputs.merge-base }}"
    assert step["env"]["ENGSYS_HEAD_SHA"] == (
        "${{ github.event.pull_request.head.sha || steps.queue.outputs.head }}"
    )
    assert step["env"]["ENGSYS_PULL_NUMBER"] == (
        "${{ github.event.pull_request.number || steps.queue.outputs.pull }}"
    )
    # A review event would run the pull request's own copy of a workflow, so none is used.
    events = workflow()[True]
    assert "pull_request_review" not in events and "pull_request" not in events


def fixed_runner(jobs):
    jobs["format"]["runs-on"] = "ubuntu-26.04"


def gate_checkout_on_main(jobs):
    jobs["gate"]["steps"][0]["with"]["ref"] = "main"


def write_permission(jobs):
    jobs["route"]["permissions"] = {"contents": "write"}


def own_steps(jobs):
    jobs["secret-scan"]["steps"] = [{"run": "true"}]


def a_matrix(jobs):
    jobs["lint"]["strategy"] = {"matrix": {"check": ["lint"]}}


def dropped_check(jobs):
    del jobs["dependency-audit"]


def wrong_check(jobs):
    jobs["format"]["env"] = {"CHECK": "lint"}


def persisted_credentials(jobs):
    jobs["thresholds"]["steps"][0]["with"]["persist-credentials"] = True


def checkout_of_the_queue_commit(jobs):
    jobs["lint"]["steps"][1]["with"]["ref"] = "${{ github.workflow_sha }}"


def gate_from_the_queue_commit(jobs):
    jobs["gate"]["steps"][0]["with"]["ref"] = "${{ github.workflow_sha }}"


VARIANTS = [
    checkout_of_the_queue_commit,
    gate_from_the_queue_commit,
    fixed_runner,
    gate_checkout_on_main,
    write_permission,
    own_steps,
    a_matrix,
    dropped_check,
    wrong_check,
    persisted_credentials,
]


@pytest.mark.parametrize("variant", VARIANTS, ids=lambda variant: variant.__name__)
def test_the_contract_test_catches_a_weakened_workflow(variant):
    data = workflow()
    variant(data["jobs"])
    assert checks_problems(data) != []


def test_the_contract_test_catches_default_permissions():
    data = workflow()
    data["permissions"] = {"contents": "read"}
    assert checks_problems(data) == ["default permissions"]


def test_a_release_run_of_file_checks_is_named_like_ci():
    # The release check accepts each lane's run only under the same release name.
    def name(path):
        return yaml.safe_load((WORKFLOWS / path).read_text())["run-name"]

    assert name("data-checks.yml") == name("ci.yml")
    assert "github.event.pull_request.number" in name("data-checks.yml")
