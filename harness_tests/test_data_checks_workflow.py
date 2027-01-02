"""Check that the data-only lane's workflow runs only from the default branch's copy."""

import re
from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"


def test_file_checks_run_for_every_event_and_never_on_pull_request():
    """GitHub runs the default branch's copy on pull_request_target, so a pull request
    cannot change its own file checks. pull_request would run the pull request's copy."""
    text = (WORKFLOWS / "data-checks.yml").read_text()
    triggers = text.split("\non:\n", 1)[1].split("\npermissions:", 1)[0]
    assert re.findall(r"^  (\w+):", triggers, re.MULTILINE) == [
        "pull_request_target",
        "push",
        "schedule",
        "workflow_dispatch",
    ]
    assert "secrets." not in text and "environment:" not in text
    assert "ref: ${{ github.workflow_sha }}" in text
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
SECRETS = re.compile(r"\bsecrets\b", re.IGNORECASE)


def workflow(text: str | None = None) -> dict:
    return yaml.safe_load(text if text is not None else (WORKFLOWS / "data-checks.yml").read_text())


def reads_secrets(node: object, condition: bool = False) -> bool:
    """Whether any expression names the secrets context. An if is one even without braces,
    and context names ignore case."""
    if isinstance(node, dict):
        return any(reads_secrets(value, key == "if") for key, value in node.items())
    if isinstance(node, list):
        return any(reads_secrets(item) for item in node)
    text = str(node)
    return (condition or "${{" in text) and SECRETS.search(text) is not None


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
        if job == "thresholds":
            allowed["pull-requests"] = "read"
        permissions = body.get("permissions")
        if not isinstance(permissions, dict) or not permissions.items() <= allowed.items():
            problems.append(f"{job} permissions")
        for step in body.get("steps", []):
            uses = step.get("uses", "")
            if uses.startswith("actions/checkout@") and step["with"].get("ref") != (
                "${{ github.workflow_sha }}"
            ):
                problems.append(f"{job} checkout ref")
            if uses.startswith("actions/checkout@") and (
                step["with"].get("persist-credentials") is not False
            ):
                problems.append(f"{job} persists credentials")
    # A skipped step leaves its job green, so the step that decides it has no condition.
    for job, script in [(job, "data_lane.py") for job in CHECKS] + [("gate", "gate.py")]:
        command = f"python3 -I trusted/ci/{script} "
        found = [s for s in jobs.get(job, {}).get("steps", []) if command in s.get("run", "")]
        if not found or any("if" in step for step in found):
            problems.append(f"{job} can skip {script}")
    if reads_secrets(data):
        problems.append("reads secrets")
    if data.get("permissions") != {}:
        problems.append("default permissions")
    return problems


def test_the_data_lane_keeps_its_contract():
    data = workflow()
    assert checks_problems(data) == []
    assert data["jobs"]["gate"]["needs"] == ["route", *CHECKS, "thresholds"]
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
    assert '"refs/heads/" + os.environ["DEFAULT"]' in steps[0]["run"]
    assert steps[2]["env"]["ENGSYS_ALLOWED_EVENTS"] == (
        "pull_request_target,push,schedule,workflow_dispatch"
    )


def test_each_event_reads_its_own_files():
    """A pull request fetches its head as data; another event writes its own commit."""
    steps = {step.get("name"): step for step in workflow()["jobs"]["lint"]["steps"]}
    fetch = steps["Fetch the pull request as data"]
    assert fetch["if"] == "${{ github.event_name == 'pull_request_target' }}"
    local = steps["Write the commit's files as data"]
    assert local["if"] == "${{ github.event_name != 'pull_request_target' }}"
    assert local["env"]["HEAD"] == "${{ github.workflow_sha }}"
    assert "--local --git-dir trusted/.git" in local["run"]
    suppressions = steps["List new suppressions for the reviewer"]
    assert "github.event_name == 'pull_request_target'" in suppressions["if"]
    check = steps["Run the check"]["run"]
    assert '[ "$EVENT" = pull_request_target ]' in check
    assert '--range "$BASE..$HEAD"' in check and "--git-dir trusted/.git --range=--all" in check
    trusted = steps["Check out the default branch into trusted/"]["with"]
    assert trusted["fetch-depth"] == (
        "${{ github.event_name != 'pull_request_target' && env.CHECK == 'secret-scan'"
        " && '0' || '1' }}"
    )


def test_only_a_pull_request_into_the_default_branch_checks_thresholds():
    jobs = workflow()["jobs"]
    assert jobs["thresholds"]["if"] == (
        "${{ github.event_name == 'pull_request_target'"
        " && github.event.pull_request.base.ref == github.event.repository.default_branch }}"
    )
    gate = jobs["gate"]["steps"][1]["run"]
    assert 'if [ "$EVENT" != pull_request_target ] || [ "$BASE" != "$DEFAULT" ]; then' in gate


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
    assert step["env"]["ENGSYS_HEAD_SHA"] == "${{ github.event.pull_request.head.sha }}"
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


def run_step(jobs, job, script):
    return next(step for step in jobs[job]["steps"] if script in step.get("run", ""))


def skipped_check_step(jobs):
    run_step(jobs, "lint", "data_lane.py")["if"] = False


def skipped_gate_script(jobs):
    run_step(jobs, "gate", "gate.py")["if"] = "${{ false }}"


def default_credentials(jobs):
    del jobs["thresholds"]["steps"][0]["with"]["persist-credentials"]


def whole_secrets_context(jobs):
    jobs["route"]["env"] = {"ALL": "${{ toJSON(secrets) }}"}


def one_secret(jobs):
    jobs["route"]["env"] = {"ONE": "${{ SECRETS['A'] }}"}


def secret_in_a_condition(jobs):
    jobs["gate"]["if"] = "always() && secrets.A"


VARIANTS = [
    fixed_runner,
    gate_checkout_on_main,
    write_permission,
    own_steps,
    a_matrix,
    dropped_check,
    wrong_check,
    persisted_credentials,
    skipped_check_step,
    skipped_gate_script,
    default_credentials,
    whole_secrets_context,
    one_secret,
    secret_in_a_condition,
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
