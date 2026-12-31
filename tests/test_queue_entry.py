import io
import json

import pytest

from ci import queue_entry

HEAD = "1" * 40
QUEUE_SHA = "2" * 40
BASE = "3" * 40
REF = f"refs/heads/gh-readonly-queue/main/pr-7-{BASE}"
ENVIRON = {
    "GITHUB_REPOSITORY": "example-org/example",
    "ENGSYS_DEFAULT_BRANCH": "main",
    "ENGSYS_QUEUE_SHA": QUEUE_SHA,
    "ENGSYS_QUEUE_REF": REF,
    "GITHUB_TOKEN": "token",
    "GITHUB_EVENT_NAME": "merge_group",
}


def github(pull=None, commit=None):
    if pull is None:
        pull = {"state": "open", "base": {"ref": "main"}, "head": {"sha": HEAD}}
    commit = {"parents": [{"sha": BASE}, {"sha": HEAD}]} if commit is None else commit
    seen = []

    def fetch(path):
        seen.append(path)
        if path == "/repos/example-org/example/pulls/7":
            return pull
        if path == f"/repos/example-org/example/commits/{QUEUE_SHA}":
            return commit
        raise AssertionError(path)

    return fetch, seen


def test_entry_names_the_pull_request_and_the_head_the_queue_merges():
    fetch, seen = github()
    assert queue_entry.entry(ENVIRON, fetch) == (7, HEAD)
    assert seen == [
        "/repos/example-org/example/pulls/7",
        f"/repos/example-org/example/commits/{QUEUE_SHA}",
    ]


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"GITHUB_REPOSITORY": "bad"}, "Missing or invalid"),
        ({"ENGSYS_DEFAULT_BRANCH": ""}, "Missing or invalid"),
        ({"ENGSYS_QUEUE_SHA": "abc"}, "Missing or invalid"),
        ({"ENGSYS_QUEUE_REF": f"refs/heads/gh-readonly-queue/prod/pr-7-{BASE}"}, "default branch"),
        ({"ENGSYS_QUEUE_REF": f"refs/heads/main/pr-7-{BASE}"}, "default branch"),
        ({"ENGSYS_QUEUE_REF": f"refs/heads/gh-readonly-queue/main/pr-0-{BASE}"}, "default"),
        ({"ENGSYS_QUEUE_REF": "refs/heads/gh-readonly-queue/main/pr-7-abc"}, "default branch"),
        ({"ENGSYS_QUEUE_REF": f"{REF}x"}, "default branch"),
    ],
)
def test_entry_refuses_a_bad_event(change, message):
    fetch, seen = github()
    with pytest.raises(queue_entry.QueueError, match=message):
        queue_entry.entry(ENVIRON | change, fetch)
    assert seen == []


@pytest.mark.parametrize(
    ("pull", "commit", "message"),
    [
        ({"state": "closed", "base": {"ref": "main"}, "head": {"sha": HEAD}}, None, "not open"),
        ({"state": "open", "base": {"ref": "prod"}, "head": {"sha": HEAD}}, None, "target"),
        ({"state": "open", "base": {"ref": "main"}, "head": {}}, None, "head.sha"),
        ({"state": "open", "base": "main", "head": {"sha": HEAD}}, None, "base.ref"),
        ([], None, "no state"),
        (None, {"parents": [{"sha": HEAD}]}, "not a merge commit"),
        (None, {"parents": [{"sha": BASE}, {"sha": HEAD}, {"sha": HEAD}]}, "not a merge"),
        (None, {}, "not a merge commit"),
        (None, [], "not a merge commit"),
        (None, {"parents": [{"sha": HEAD}, {"sha": BASE}]}, "current head of #7"),
        (None, {"parents": [{"sha": BASE}, "x"]}, "no sha"),
    ],
)
def test_entry_refuses_a_pull_request_or_commit_that_does_not_match(pull, commit, message):
    fetch, _ = github(pull, commit)
    with pytest.raises(queue_entry.QueueError, match=message):
        queue_entry.entry(ENVIRON, fetch)


def test_main_prints_the_outputs(capsys):
    fetch, _ = github()
    assert queue_entry.main([], ENVIRON, fetch) == 0
    assert capsys.readouterr().out == f"pull=7\nhead={HEAD}\n"


def test_main_reports_a_failure_and_needs_a_token(capsys):
    fetch, _ = github(commit={"parents": []})
    assert queue_entry.main([], ENVIRON, fetch) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Queue check failed: The queue commit is not a merge commit" in captured.err
    assert queue_entry.main([], ENVIRON | {"GITHUB_TOKEN": ""}) == 1
    assert "GITHUB_TOKEN is required" in capsys.readouterr().err


def test_main_reports_a_network_error(capsys):
    def fetch(path):
        raise OSError("unreachable")

    assert queue_entry.main([], ENVIRON, fetch) == 1
    assert "Queue check failed: unreachable" in capsys.readouterr().err


def test_github_fetch_sends_the_token(monkeypatch):
    seen = {}

    class Response(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def urlopen(request, timeout):
        seen["url"] = request.full_url
        seen["auth"] = request.get_header("Authorization")
        seen["accept"] = request.get_header("Accept")
        seen["version"] = request.get_header("X-github-api-version")
        seen["timeout"] = timeout
        return Response(json.dumps({"state": "open"}).encode())

    monkeypatch.setattr(queue_entry.urllib.request, "urlopen", urlopen)
    assert queue_entry.github("secret")("/repos/a/b/pulls/1") == {"state": "open"}
    assert seen == {
        "url": "https://api.github.com/repos/a/b/pulls/1",
        "auth": "Bearer secret",
        "accept": "application/vnd.github+json",
        "version": "2022-11-28",
        "timeout": 30,
    }


MAIN = "4" * 40
AHEAD = "5" * 40
AHEAD_HEAD = "6" * 40
REPO = "/repos/example-org/example"


def pulls(sha, repo="example-org/example", state="open"):
    return [{"state": state, "head": {"sha": sha, "repo": {"full_name": repo}}}]


def queue(heads=None, statuses=None, extra=None):
    """A queue of two commits: ours at QUEUE_SHA on top of AHEAD, which sits on MAIN."""
    statuses = {QUEUE_SHA: "ahead", AHEAD: "ahead", MAIN: "behind"} | (statuses or {})
    heads = {HEAD: pulls(HEAD), AHEAD_HEAD: pulls(AHEAD_HEAD)} | (heads or {})
    answers = {
        f"{REPO}/commits/{QUEUE_SHA}": {"parents": [{"sha": AHEAD}, {"sha": HEAD}]},
        f"{REPO}/commits/{AHEAD}": {"parents": [{"sha": MAIN}, {"sha": AHEAD_HEAD}]},
    }
    answers |= {f"{REPO}/compare/main...{sha}": {"status": s} for sha, s in statuses.items()}
    answers |= {f"{REPO}/commits/{sha}/pulls": value for sha, value in heads.items()}
    answers |= extra or {}

    def fetch(path):
        return answers[path]

    return fetch


def test_group_accepts_a_queue_of_this_repository_s_pull_requests(capsys):
    assert queue_entry.group(ENVIRON, queue()) == 2
    assert queue_entry.main(["--group"], ENVIRON, queue()) == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "holds 2 pull requests, all from this repository" in captured.err
    # The walk stops at the first commit that the default branch already holds.
    assert queue_entry.group(ENVIRON, queue(statuses={AHEAD: "identical"})) == 1


@pytest.mark.parametrize(
    "heads",
    [
        {AHEAD_HEAD: pulls(AHEAD_HEAD, repo="someone/example")},
        {AHEAD_HEAD: pulls(AHEAD_HEAD, state="closed")},
        {AHEAD_HEAD: pulls(HEAD)},
        {AHEAD_HEAD: []},
        {HEAD: pulls(HEAD, repo="someone/example")},
    ],
)
def test_group_refuses_a_fork_s_code_anywhere_in_the_group(heads, capsys):
    with pytest.raises(queue_entry.QueueError, match="not the head of an open pull request"):
        queue_entry.group(ENVIRON, queue(heads))
    assert queue_entry.main(["--group"], ENVIRON, queue(heads)) == 1
    assert "A fork's code cannot run in the queue yet (#250)." in capsys.readouterr().err


def test_group_accepts_our_pull_request_beside_a_fork_s_with_the_same_head():
    both = pulls(AHEAD_HEAD, repo="someone/example") + pulls(AHEAD_HEAD, repo="Example-Org/Example")
    assert queue_entry.group(ENVIRON, queue({AHEAD_HEAD: both})) == 2


@pytest.mark.parametrize(
    ("extra", "statuses", "message"),
    [
        ({}, {QUEUE_SHA: "identical"}, "already on the default branch"),
        ({}, {QUEUE_SHA: "behind"}, "already on the default branch"),
        ({f"{REPO}/commits/{QUEUE_SHA}": {"parents": [{"sha": AHEAD}]}}, {}, "not a merge"),
        ({f"{REPO}/commits/{QUEUE_SHA}": []}, {}, "not a merge commit"),
        (
            {f"{REPO}/commits/{QUEUE_SHA}": {"parents": [{"sha": AHEAD}, {"sha": "x"}]}},
            {},
            "not the head",
        ),
        (
            {f"{REPO}/commits/{QUEUE_SHA}": {"parents": [{"sha": "x"}, {"sha": HEAD}]}},
            {},
            "invalid parent",
        ),
        ({f"{REPO}/commits/{HEAD}/pulls": {}}, {}, "unexpected pull request list"),
        ({f"{REPO}/compare/main...{QUEUE_SHA}": {}}, {}, "no status"),
    ],
)
def test_group_refuses_an_unexpected_answer(extra, statuses, message):
    with pytest.raises(queue_entry.QueueError, match=message):
        queue_entry.group(ENVIRON, queue(statuses=statuses, extra=extra))


def test_group_refuses_a_bad_event_and_a_queue_too_long(monkeypatch):
    for change in (
        {"GITHUB_REPOSITORY": "bad"},
        {"ENGSYS_DEFAULT_BRANCH": ""},
        {"ENGSYS_QUEUE_SHA": ""},
    ):
        with pytest.raises(queue_entry.QueueError, match="Missing or invalid"):
            queue_entry.group(ENVIRON | change, queue())
    monkeypatch.setattr(queue_entry, "MAX_GROUP", 1)
    assert queue_entry.group(ENVIRON, queue(statuses={AHEAD: "behind"})) == 1
    with pytest.raises(queue_entry.QueueError, match="longer than 1 pull requests"):
        queue_entry.group(ENVIRON, queue())


def test_main_takes_only_the_group_option(capsys):
    assert queue_entry.main(["--other"], ENVIRON, queue()) == 1
    assert "The only option is --group." in capsys.readouterr().err
    assert queue_entry.main(["--group", "--group"], ENVIRON, queue()) == 1


def test_group_checks_nothing_off_the_queue(capsys):
    def fetch(path):
        raise AssertionError(path)

    for event in ("push", "pull_request", "pull_request_target", ""):
        environ = {"GITHUB_EVENT_NAME": event}
        assert queue_entry.main(["--group"], environ, fetch) == 0
        assert "Not a merge queue run" in capsys.readouterr().err
