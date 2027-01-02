"""A failed run on main opens one issue for its type, and a later pass closes it."""

import io
import json
import urllib.error

import pytest

from ci import report_failure as report

REPO = "example/project"
BASE = f"/repos/{REPO}"
TESTS = (
    "Choose runners",
    "Type check (mypy)",
    "Example configuration check",
    "Unit tests",
    "Coverage threshold",
)
MUTATION = ("Mutation test plan", "Mutation tests (part 0)", "Mutation score threshold")


def jobs(**changed):
    names = {name: "success" for name in (*TESTS, *MUTATION)}
    names.update({key.replace("_", " "): value for key, value in changed.items()})
    return [{"name": name, "conclusion": value} for name, value in names.items()]


def run(**changed):
    return {
        "event": "push",
        "conclusion": "failure",
        "head_branch": "main",
        "head_sha": "b" * 40,
        "html_url": "https://example.invalid/runs/7",
        "run_attempt": 2,
        "run_number": 7,
    } | changed


def issue(kind="tests", number=5, last=6, **changed):
    body = f"<!-- engsys-failure:{kind} -->\n<!-- engsys-run:{last} -->\nold"
    return {"number": number, "body": body, "user": {"login": report.AUTHOR}} | changed


class GitHub:
    """Answer the report's requests, and record each change that it makes."""

    def __init__(self, run_, jobs_, issues=(), passed=True, total=2):
        self.run, self.jobs, self.issues = run_, jobs_, list(issues)
        self.passed, self.total = passed, total
        self.gets, self.changes = [], []

    def __call__(self, method, path, payload):
        if method != "GET":
            self.changes.append((method, path, payload))
            return {"number": 41}
        self.gets.append(path)
        if path == f"{BASE}/actions/runs/99":
            return self.run
        if path.startswith(f"{BASE}/actions/runs/99/attempts/2/jobs?"):
            return {"jobs": self.jobs}
        if path.startswith(f"{BASE}/issues?"):
            return self.issues
        if path.startswith(f"{BASE}/actions/workflows/ci.yml/runs?"):
            last = {"head_sha": "a" * 40, "html_url": "https://example.invalid/runs/3"}
            return {"workflow_runs": [last] if self.passed else []}
        assert path == f"{BASE}/compare/{'a' * 40}...{'b' * 40}"
        messages = ["Merge pull request #12 from x", "Fix a thing (#9)"]
        commits = [{"commit": {"message": message}} for message in messages]
        return {"commits": commits, "total_commits": self.total}


LINES = [
    f"Commit: {'b' * 40}",
    "Run: https://example.invalid/runs/7",
    "Failed: Unit tests",
    f"Last run that passed: https://example.invalid/runs/3 at {'a' * 40}.",
    "Pull requests merged since then: #12.",
]


def test_a_failure_opens_the_issue():
    github = GitHub(run(), jobs(Unit_tests="failure"))
    assert report.report(github, REPO, "99") == ["opened #41"]
    body = "\n".join(["<!-- engsys-failure:tests -->", "<!-- engsys-run:7 -->", *LINES])
    payload = {"title": "main: build or tests fail", "body": body, "labels": ["priority: critical"]}
    assert github.changes == [("POST", f"{BASE}/issues", payload)]
    assert github.gets == [
        f"{BASE}/actions/runs/99",
        f"{BASE}/actions/runs/99/attempts/2/jobs?per_page=100&page=1",
        f"{BASE}/issues?state=open&creator=github-actions%5Bbot%5D&per_page=100&page=1",
        f"{BASE}/actions/workflows/ci.yml/runs?branch=main&event=push&status=success&per_page=1",
        f"{BASE}/compare/{'a' * 40}...{'b' * 40}",
    ]


@pytest.mark.parametrize(("last", "kept"), [(6, 7), (9, 9)])
def test_a_second_failure_updates_the_issue(last, kept):
    github = GitHub(run(), jobs(Unit_tests="failure"), [issue(last=last)])
    assert report.report(github, REPO, "99") == ["updated #5"]
    body = "\n".join(["<!-- engsys-failure:tests -->", f"<!-- engsys-run:{kept} -->", *LINES])
    comment = "\n".join(["It failed again.", *LINES])
    assert github.changes == [
        ("PATCH", f"{BASE}/issues/5", {"body": body}),
        ("POST", f"{BASE}/issues/5/comments", {"body": comment}),
    ]


def test_a_failed_comment_still_records_the_newer_run():
    class NoComments(GitHub):
        def __call__(self, method, path, payload):
            if path.endswith("/comments"):
                raise OSError("refused")
            return super().__call__(method, path, payload)

    github = NoComments(run(), jobs(Unit_tests="failure"), [issue(last=6)])
    with pytest.raises(OSError, match="refused"):
        report.report(github, REPO, "99")
    body = github.changes[-1][2]["body"]
    older = GitHub(run(run_number=6), jobs(), [issue() | {"body": body}])
    assert report.report(older, REPO, "99") == []
    assert older.changes == []


@pytest.mark.parametrize("last", [6, 7])
def test_a_pass_closes_the_issue(last):
    github = GitHub(run(conclusion="success"), jobs(), [issue(last=last)])
    assert report.report(github, REPO, "99") == ["closed #5"]
    note = f"It passes again at {'b' * 40}: https://example.invalid/runs/7"
    assert github.changes == [
        ("POST", f"{BASE}/issues/5/comments", {"body": note}),
        ("PATCH", f"{BASE}/issues/5", {"state": "closed", "state_reason": "completed"}),
    ]


def test_a_pass_keeps_an_issue_of_a_newer_or_unknown_run():
    unmarked = issue(number=6) | {"body": "<!-- engsys-failure:tests -->"}
    github = GitHub(run(), jobs(), [issue(last=8), unmarked, issue(number=8, last=2)])
    assert report.report(github, REPO, "99") == ["closed #8"]


def test_another_accounts_issue_and_a_pull_request_are_left_alone():
    others = [
        issue(user={"login": "someone"}),
        issue(pull_request={}),
        issue(kind="mutation"),
        issue() | {"body": None},
    ]
    github = GitHub(run(), jobs(), others)
    assert report.report(github, REPO, "99") == []
    assert github.changes == []


@pytest.mark.parametrize("conclusion", ["failure", "timed_out", "cancelled"])
def test_a_weekly_run_reports_each_type_by_its_own_jobs(conclusion):
    failed = jobs(**{"Mutation_tests_(part_0)": conclusion})
    github = GitHub(run(event="schedule"), failed, [issue(last=2)])
    assert report.report(github, REPO, "99") == ["closed #5", "opened #41"]
    payload = github.changes[-1][2]
    assert payload["title"] == "main: the mutation score check fails"
    assert payload["labels"] == ["severity: high"]
    assert "Failed: Mutation tests (part 0)" in payload["body"].splitlines()


def test_a_push_says_nothing_about_mutation():
    github = GitHub(run(), jobs(Mutation_score_threshold="failure"), [issue(kind="mutation")])
    assert report.report(github, REPO, "99") == []
    assert github.changes == []


@pytest.mark.parametrize("conclusion", ["skipped", None])
def test_a_job_that_did_not_run_neither_passes_nor_fails(conclusion):
    github = GitHub(run(), jobs(Coverage_threshold=conclusion), [issue()])
    assert report.report(github, REPO, "99") == []
    assert github.changes == []


def test_a_run_that_did_not_start_is_a_failure():
    github = GitHub(run(conclusion="startup_failure"), [])
    assert report.report(github, REPO, "99") == ["opened #41"]
    assert "Failed: the run did not start" in github.changes[0][2]["body"].splitlines()


def test_the_report_says_when_the_history_is_missing_or_incomplete():
    github = GitHub(run(), jobs(), passed=False)
    assert report.since_last_pass(github, REPO, run()) == ["Last run that passed: none found."]
    github = GitHub(run(), jobs(), total=3)
    assert report.since_last_pass(github, REPO, run())[-1] == (
        "That list is incomplete: there are too many commits to read."
    )

    def refused(method, path, payload):
        raise OSError("refused")

    assert report.since_last_pass(refused, REPO, run()) == [
        "The last run that passed could not be read."
    ]


@pytest.mark.parametrize("first", ["/list", "/list?state=open"])
def test_every_page_of_a_list_is_read(first):
    replies = [{"jobs": [{"n": n} for n in range(100)]}, {"jobs": [{"n": 100}]}]
    asked = []

    def send(method, path, payload):
        asked.append(path)
        return replies[len(asked) - 1]

    assert [item["n"] for item in report.pages(send, first, "jobs")] == list(range(101))
    joint = "&" if "?" in first else "?"
    assert asked == [f"{first}{joint}per_page=100&page={page}" for page in (1, 2)]


@pytest.mark.parametrize(("payload", "data"), [(None, None), ({"a": 1}, b'{"a": 1}')])
def test_requests_go_to_github_with_the_token(monkeypatch, payload, data):
    seen = []

    def urlopen(request, timeout):
        seen.append((request, timeout))
        return io.BytesIO(json.dumps({"ok": True}).encode())

    monkeypatch.setattr(report.urllib.request, "urlopen", urlopen)
    assert report.github("token")("PATCH", "/x", payload) == {"ok": True}
    request, timeout = seen[0]
    assert (request.full_url, request.get_method(), request.data, timeout) == (
        "https://api.github.com/x",
        "PATCH",
        data,
        30,
    )
    assert dict(request.header_items()) == {
        "Accept": "application/vnd.github+json",
        "Authorization": "Bearer token",
        "X-github-api-version": "2022-11-28",
    }


@pytest.mark.parametrize(("done", "said"), [([], "no change"), (["a", "b"], "a, b")])
def test_main_reports_the_run_that_the_workflow_names(monkeypatch, capsys, done, said):
    monkeypatch.setenv("GITHUB_TOKEN", "token")
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    monkeypatch.setenv("ENGSYS_RUN_ID", "99")
    monkeypatch.setattr(report, "github", lambda token: f"send with {token}")
    calls = []
    monkeypatch.setattr(report, "report", lambda *args: calls.append(args) or done)
    assert report.main() == 0
    assert calls == [("send with token", REPO, "99")]
    assert capsys.readouterr().out == f"Issues: {said}\n"


def test_main_fails_when_github_does(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_TOKEN", "token")
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    monkeypatch.setenv("ENGSYS_RUN_ID", "99")

    def fail(*args):
        raise urllib.error.URLError("down")

    monkeypatch.setattr(report, "report", fail)
    assert report.main() == 1
    assert capsys.readouterr().err == "The run could not be reported: URLError.\n"
