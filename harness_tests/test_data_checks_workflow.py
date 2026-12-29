"""Check that the data-only lane's workflow runs only from the default branch's copy."""

import re
from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"


def test_data_checks_run_only_on_pull_request_target():
    text = (WORKFLOWS / "data-checks.yml").read_text()
    triggers = text.split("\non:\n", 1)[1].split("\npermissions:", 1)[0]
    assert "pull_request_target:" in triggers
    assert re.findall(r"^  (\w+):", triggers, re.MULTILINE) == ["pull_request_target"]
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
            if uses.startswith("actions/checkout@") and step["with"].get("persist-credentials"):
                problems.append(f"{job} persists credentials")
    if data.get("permissions") != {}:
        problems.append("default permissions")
    return problems


def test_the_data_lane_keeps_its_contract():
    data = workflow()
    assert checks_problems(data) == []
    assert data["jobs"]["gate"]["needs"] == ["route", *CHECKS, "thresholds"]
    # PyYAML reads the bare key on as True.
    trigger = data[True]["pull_request_target"]
    assert trigger["branches"] == ["main"]
    assert trigger["types"] == ["opened", "synchronize", "reopened", "edited"]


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


def test_ci_data_job_installs_the_pinned_uv():
    data = yaml.safe_load((WORKFLOWS / "ci.yml").read_text())["jobs"]["data"]["steps"]
    assert not any(step.get("uses", "").startswith("astral-sh/setup-uv@") for step in data)
    assert any(step.get("name") == "Provide the pinned uv" for step in data)


def test_thresholds_compare_with_the_merge_base():
    steps = workflow()["jobs"]["thresholds"]["steps"]
    extract, check = steps[-2]["run"], steps[-1]["run"]
    assert '--extract-base "$BASE"' in extract
    assert steps[-2]["env"]["BASE"] == "${{ steps.fetch.outputs.merge-base }}"
    assert '--base "$RUNNER_TEMP/base-gates.toml"' in check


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


VARIANTS = [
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
