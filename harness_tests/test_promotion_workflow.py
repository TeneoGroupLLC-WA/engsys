"""Check the release check's triggers, conditions and concurrency, in engsys's workflow and
in the starter. They live here, not in tests/, because the mutation workspace does not
copy workflow files."""

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
ENGSYS = ROOT / ".github/workflows/promotion.yml"
STARTER = ROOT / "docs/examples/ci/release-check.yml"
RUN = "github.event.workflow_run"


def load(path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def flat(text):
    return " ".join(text.split())


# engsys's release also needs the full mutation run, a manual run of ci.yml. The starter
# needs only the push run.
BOTH = 'contains(fromJSON(\'["push", "workflow_dispatch"]\'), github.event.workflow_run.event)'


def ci_run(workflow):
    """The clauses that admit only main's own push run of the named workflow, or for
    engsys's ci.yml its push or manual run."""
    event = BOTH if workflow == "ci.yml" else f"{RUN}.event == 'push'"
    return (
        f"{event} && ({RUN}.path == '.github/workflows/{workflow}' "
        f"|| startsWith({RUN}.path, '.github/workflows/{workflow}@'))"
    )


def group(prefix, workflow):
    return (
        f"{prefix}-${{{{ github.event_name == 'pull_request_target' "
        "&& github.event.pull_request.head.repo.full_name == github.repository "
        "&& github.event.pull_request.head.sha "
        f"|| github.event_name == 'workflow_run' && {ci_run(workflow)} "
        f"&& {RUN}.head_branch == github.event.repository.default_branch "
        f"&& {RUN}.head_repository.full_name == github.repository "
        "&& (github.event.action == 'completed' "
        f"|| github.event.action == 'in_progress' && {RUN}.run_attempt > 1) "
        f"&& {RUN}.head_sha "
        "|| github.run_id }}"
    )


def verify_condition(workflow):
    return (
        "github.event_name == 'pull_request_target' "
        "&& github.event.pull_request.head.repo.full_name == github.repository "
        f"|| github.event_name == 'workflow_run' && {ci_run(workflow)} "
        f"&& {RUN}.head_branch == github.event.repository.default_branch "
        f"&& {RUN}.head_repository.full_name == github.repository "
        "&& (github.event.action == 'completed' "
        f"|| github.event.action == 'in_progress' && {RUN}.run_attempt > 1)"
    )


TRIGGERS = {
    "pull_request_target": {
        "branches": ["prod"],
        "types": ["opened", "synchronize", "reopened", "edited"],
    },
    "workflow_run": {
        "workflows": ["Tests and quality"],
        "branches": ["main"],
        "types": ["in_progress", "completed"],
    },
}
REFUSE = (
    "${{ github.event_name == 'pull_request_target' "
    "&& github.event.pull_request.head.repo.full_name != github.repository }}"
)
EITHER_SHA = "${{ github.event.pull_request.head.sha || github.event.workflow_run.head_sha }}"


def test_engsys_rechecks_when_mains_ci_is_rerun_or_finishes():
    data = load(ENGSYS)
    assert data[True] == TRIGGERS
    assert data["concurrency"] == {
        "group": group("promotion", "ci.yml"),
        "cancel-in-progress": True,
    }
    assert flat(data["jobs"]["refuse-fork"]["if"]) == REFUSE
    job = data["jobs"]["verify"]
    assert flat(job["if"]) == (
        "${{ vars.ENGSYS_PROMOTION_VERIFIER == 'true' && (" + verify_condition("ci.yml") + ") }}"
    )
    assert job["environment"] == "promotion"
    assert job["permissions"] == {"actions": "read", "contents": "read", "pull-requests": "read"}
    checkout, verify, token, post = job["steps"]
    assert verify["env"]["ENGSYS_HEAD_SHA"] == EITHER_SHA
    assert verify["env"]["ENGSYS_HEAD_REF"] == (
        "${{ github.event.pull_request.head.ref || github.event.workflow_run.head_branch }}"
    )
    assert flat(verify["env"]["ENGSYS_HEAD_REPOSITORY"]) == (
        "${{ github.event.pull_request.head.repo.full_name "
        "|| github.event.workflow_run.head_repository.full_name }}"
    )
    assert verify["env"]["ENGSYS_DEPLOYMENT_BRANCH"] == "prod"
    assert "verify_promotion.py verify" in verify["run"]
    assert token["if"] == "${{ !cancelled() }}"
    assert token["with"]["permission-checks"] == "write"
    assert token["id"] == "token"
    assert token["with"]["app-id"] == "${{ vars.PROMOTION_APP_ID }}"
    assert token["with"]["private-key"] == "${{ secrets.PROMOTION_APP_KEY }}"
    assert post["if"] == "${{ !cancelled() }}"
    assert post["env"]["ENGSYS_PROMOTION_TOKEN"] == "${{ steps.token.outputs.token }}"
    assert post["env"]["ENGSYS_HEAD_SHA"] == EITHER_SHA
    assert "verify_promotion.py post" in post["run"]


def test_engsys_starts_the_full_run_for_a_release():
    job = load(ENGSYS)["jobs"]["start"]
    assert flat(job["if"]) == (
        "${{ vars.ENGSYS_PROMOTION_VERIFIER == 'true' "
        "&& github.event_name == 'pull_request_target' "
        "&& github.event.action != 'edited' "
        "&& github.event.pull_request.head.repo.full_name == github.repository }}"
    )
    assert job["environment"] == "promotion"
    assert job["permissions"] == {}
    checkout, token, start = job["steps"]
    assert checkout["with"]["ref"] == "${{ github.workflow_sha }}"
    assert checkout["with"]["sparse-checkout"] == "ci/verify_promotion.py"
    assert token["with"]["permission-actions"] == "write"
    assert token["with"]["permission-contents"] == "read"
    assert "permission-checks" not in token["with"]
    assert start["env"]["ENGSYS_PROMOTION_TOKEN"] == "${{ steps.token.outputs.token }}"
    assert start["env"]["ENGSYS_HEAD_SHA"] == "${{ github.event.pull_request.head.sha }}"
    assert start["env"]["ENGSYS_HEAD_REF"] == "${{ github.event.pull_request.head.ref }}"
    assert start["run"] == "python3 -I trusted/ci/verify_promotion.py dispatch"


def test_the_starter_rechecks_the_same_way():
    data = load(STARTER)
    assert data[True] == TRIGGERS
    assert data["concurrency"] == {
        "group": group("release-check", "tests-and-quality.yml"),
        "cancel-in-progress": True,
    }
    assert flat(data["jobs"]["refuse-fork"]["if"]) == REFUSE
    job = data["jobs"]["verify"]
    assert flat(job["if"]) == "${{ " + verify_condition("tests-and-quality.yml") + " }}"
    assert job["permissions"] == {"actions": "read", "contents": "read", "pull-requests": "read"}
    verify, token, post = job["steps"]
    assert (verify["id"], token["id"]) == ("verify", "app")
    assert verify["env"]["HEAD"] == EITHER_SHA
    assert verify["env"]["EVENT"] == "${{ github.event_name }}"
    assert 'result("skipped"' in verify["run"]
    assert 'if env["EVENT"] != "pull_request_target":' in verify["run"]
    assert token["if"] == "${{ !cancelled() && steps.verify.outputs.conclusion != 'skipped' }}"
    assert flat(post["if"]) == (
        "${{ !cancelled() && steps.app.outcome == 'success' "
        "&& steps.verify.outputs.conclusion != 'skipped' }}"
    )
    assert post["env"]["GH_TOKEN"] == "${{ steps.app.outputs.token }}"
    assert post["env"]["CONCLUSION"] == "${{ steps.verify.outputs.conclusion || 'failure' }}"
    assert post["env"]["HEAD"] == EITHER_SHA
    assert 'gh api "repos/$REPOSITORY/check-runs"' in post["run"]
