import json

import pytest

from ci import verify_promotion as vp

HEAD = "a" * 40
OTHER = "b" * 40
REPO = "example-org/example"
ENV = {
    "GITHUB_REPOSITORY": REPO,
    "ENGSYS_HEAD_SHA": HEAD,
    "ENGSYS_HEAD_REF": "main",
    "ENGSYS_HEAD_REPOSITORY": "Example-Org/Example",
    "ENGSYS_DEFAULT_BRANCH": "main",
    "GITHUB_EVENT_NAME": "pull_request_target",
    "ENGSYS_DEPLOYMENT_BRANCH": "prod",
}
# The env the workflow gives the verifier on workflow_run, for the release's run.
RUN_ENV = ENV | {"GITHUB_EVENT_NAME": "workflow_run"}
# When prod's tip was committed: before the release's run started.


def job(name, conclusion="success"):
    return {"name": name, "conclusion": conclusion}


def all_jobs(**changes):
    jobs = {name: "success" for name in vp.EXPECTED}
    jobs["Mutation tests (part 1)"] = "success"
    jobs.update(changes)
    return [job(name, conclusion) for name, conclusion in jobs.items() if conclusion is not None]


def run(**changes):
    base = {
        "id": 7,
        "run_attempt": 2,
        "head_sha": HEAD,
        "event": "pull_request",
        "head_branch": "main",
        "head_repository": {"full_name": "Example-Org/Example"},
        "path": vp.WORKFLOW,
        "status": "completed",
        "conclusion": "success",
        "created_at": "2026-12-25T10:00:00Z",
        "display_title": f"Release test of #12 against prod {OTHER}",
    }
    base.update(changes)
    return base


def file_run(**changes):
    """A release's run of data-checks.yml, the file checks."""
    return run(id=70, run_attempt=1, event="pull_request_target", path=vp.FILE_CHECKS) | changes


def file_jobs(**changes):
    jobs = {name: "success" for name in vp.FILE_CHECK_JOBS}
    jobs.update(changes)
    return [job(name, conclusion) for name, conclusion in jobs.items() if conclusion is not None]


def release(**changes):
    pull = {
        "number": 12,
        "head": {"sha": HEAD, "ref": "main", "repo": {"full_name": "Example-Org/Example"}},
        "base": {"ref": "prod"},
    }
    for key, value in changes.items():
        part, field = key.split("__")
        pull[part][field] = value
    return pull


def github(
    runs=None,
    jobs=None,
    tip=HEAD,
    calls=None,
    open_pulls=None,
    deployed=OTHER,
    files=None,
    checked=None,
):
    """A fake GitHub. jobs is one attempt's list, or a mapping of attempt to list. files
    and checked are the file checks' runs and their jobs."""
    runs = [run()] if runs is None else runs
    jobs = all_jobs() if jobs is None else jobs
    files = [file_run()] if files is None else files
    checked = file_jobs() if checked is None else checked
    open_pulls = [release()] if open_pulls is None else open_pulls

    def fetch(path, query):
        if calls is not None:
            calls.append((path, dict(query)))
        if path == f"/repos/{REPO}/branches/main":
            return {"commit": {"sha": tip}}
        if path == f"/repos/{REPO}/branches/prod":
            return {"commit": {"sha": deployed}}
        if path == f"/repos/{REPO}/actions/workflows/ci.yml/runs":
            assert query["event"] == "pull_request" and query["branch"] == "main"
            assert query["head_sha"] == HEAD
            return {"workflow_runs": runs if query["page"] == "1" else []}
        if path == f"/repos/{REPO}/actions/workflows/data-checks.yml/runs":
            assert query["event"] == "pull_request_target" and query["branch"] == "main"
            assert query["head_sha"] == HEAD
            return {"workflow_runs": files if query["page"] == "1" else []}
        if path.startswith(f"/repos/{REPO}/actions/runs/70/"):
            return {"jobs": checked if query["page"] == "1" else []}
        if path.startswith(f"/repos/{REPO}/actions/runs/"):
            attempt = int(path.split("/attempts/")[1].split("/")[0])
            listed = jobs.get(attempt, []) if isinstance(jobs, dict) else jobs
            return {"jobs": listed if query["page"] == "1" else []}
        if path == f"/repos/{REPO}/pulls":
            assert query["state"] == "open" and query["base"] == "prod"
            assert query["head"] == "example-org:main"
            assert query["per_page"] == "100"
            page = int(query["page"])
            return open_pulls[(page - 1) * 100 : page * 100]
        raise AssertionError(path)

    return fetch


def test_a_green_push_run_on_the_tip_verifies():
    calls = []
    result = vp.verify(github(calls=calls), ENV)
    assert result["conclusion"] == "success" and result["head_sha"] == HEAD
    assert result["title"] == f"main at {HEAD[:12]} passed both lanes"
    assert result["summary"] == (
        f"Verified the release's ci.yml run 7, attempt 2: {len(vp.EXPECTED) + 1} jobs; "
        f"data-checks.yml run 70, attempt 1: {len(vp.FILE_CHECK_JOBS)} jobs."
    )
    assert (
        f"/repos/{REPO}/actions/runs/7/attempts/2/jobs",
        {"per_page": "100", "page": "1"},
    ) in calls


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"ENGSYS_HEAD_REPOSITORY": "someone/example"}, "not a branch of this repository"),
        ({"ENGSYS_HEAD_REPOSITORY": ""}, "not a branch of this repository"),
        ({"ENGSYS_HEAD_REF": "feature"}, "head branch is not main"),
        ({"ENGSYS_HEAD_SHA": "main"}, "Missing or invalid ENGSYS_HEAD_SHA"),
        ({"GITHUB_REPOSITORY": "x"}, "Missing or invalid GITHUB_REPOSITORY"),
        ({"ENGSYS_DEFAULT_BRANCH": ""}, "Missing or invalid ENGSYS_DEFAULT_BRANCH"),
    ],
)
def test_the_head_must_be_this_repositorys_default_branch(changes, message):
    with pytest.raises(vp.VerifyError, match=message):
        vp.verify(github(), ENV | changes)


def test_the_head_must_be_the_current_tip():
    with pytest.raises(vp.VerifyError, match="is not the tip of main"):
        vp.verify(github(tip=OTHER), ENV)


@pytest.mark.parametrize(
    "runs",
    [
        [],
        [run(head_sha=OTHER)],
        [run(event="push")],
        [run(event="workflow_dispatch")],
        [run(head_repository={"full_name": "someone/example"})],
        [run(head_repository=None)],
        [run(head_branch="feature")],
        [run(path=".github/workflows/other.yml")],
        [run(path=".github/workflows/other.yml@main")],
        [run(path=".github/workflows/ci.yml.bak@main")],
        [run(path=None)],
    ],
)
def test_only_the_release_pull_requests_run_of_ci_counts(runs):
    with pytest.raises(vp.VerifyError, match="No pull request run of ci.yml from main"):
        vp.verify(github(runs=runs), ENV)


@pytest.mark.parametrize(
    "path", [".github/workflows/ci.yml@main", ".github/workflows/ci.yml@refs/heads/main"]
)
def test_a_path_with_a_ref_suffix_counts(path):
    assert vp.verify(github(runs=[run(path=path)]), ENV)["conclusion"] == "success"


@pytest.mark.parametrize(
    ("status", "conclusion"),
    [("in_progress", None), ("completed", "failure"), ("completed", "cancelled")],
)
def test_the_run_must_have_finished_green(status, conclusion):
    with pytest.raises(vp.VerifyError, match="ci.yml run 7 is"):
        vp.verify(github(runs=[run(status=status, conclusion=conclusion)]), ENV)


def test_the_latest_run_decides():
    older = run(id=5, created_at="2026-12-25T09:00:00Z")
    newer = run(id=9, created_at="2026-12-25T11:00:00Z", conclusion="failure")
    with pytest.raises(vp.VerifyError, match="ci.yml run 9 is completed, failure"):
        vp.verify(github(runs=[older, newer]), ENV)
    same_time = run(id=11, created_at="2026-12-25T10:00:00Z", conclusion="failure")
    with pytest.raises(vp.VerifyError, match="run 11"):
        vp.verify(github(runs=[run(), same_time]), ENV)


@pytest.mark.parametrize("env", [ENV, RUN_ENV])
def test_a_rerun_turns_a_passed_check_red(env):
    attempts = {1: all_jobs(), 2: all_jobs(**{"Unit tests": "failure"})}

    def body(runs):
        return vp.check_run(vp.result_for(github(runs=runs, jobs=attempts), env), HEAD)

    assert body([run(run_attempt=1)])["conclusion"] == "success"
    rerunning = body([run(status="in_progress", conclusion=None)])
    assert rerunning["conclusion"] == "failure"
    assert rerunning["output"]["summary"] == "ci.yml run 7 is in_progress, no result."
    assert body([run(conclusion="failure")])["conclusion"] == "failure"
    failed_job = body([run()])
    assert failed_job["conclusion"] == "failure"
    assert failed_job["output"]["summary"] == "ci.yml run 7 attempt 2: Unit tests: failure"


def test_each_attempt_is_judged_by_its_own_jobs():
    attempts = {1: all_jobs(**{"Unit tests": "failure"}), 2: all_jobs()}
    assert vp.verify(github(runs=[run()], jobs=attempts), ENV)["conclusion"] == "success"
    with pytest.raises(vp.VerifyError, match="attempt 1: Unit tests: failure"):
        vp.verify(github(runs=[run(run_attempt=1)], jobs=attempts), ENV)


def test_every_event_needs_the_open_release():
    # A closed release's pull request event still runs the verifier, which posts nothing.
    result = vp.verify(github(open_pulls=[]), ENV)
    assert result["conclusion"] == "skipped"
    for bad in (0, None, "12", True):
        with pytest.raises(vp.VerifyError, match="unexpected number"):
            vp.verify(github(open_pulls=[release() | {"number": bad}]), ENV)


@pytest.mark.parametrize("event", ["workflow_run", "", "push"])
def test_any_other_event_passes_only_a_commit_that_a_release_names(event):
    env = RUN_ENV | {"GITHUB_EVENT_NAME": event}
    assert vp.verify(github(), env)["conclusion"] == "success"
    calls = []
    later = [release(head__sha=OTHER)] * 100 + [release()]
    assert vp.verify(github(open_pulls=later, calls=calls), env)["conclusion"] == "success"
    assert [q["page"] for path, q in calls if path.endswith("/pulls")] == ["1", "2"]
    for pulls in (
        [],
        [release(head__sha=OTHER)],
        [release(head__ref="feature")],
        [release(head__repo={"full_name": "someone/example"})],
        [release(base__ref="main")],
    ):
        result = vp.verify(github(open_pulls=pulls), env)
        assert result == {
            "conclusion": "skipped",
            "head_sha": HEAD,
            "title": "No release names this commit",
            "summary": f"No open pull request from main into prod has {HEAD[:12]} as its head, "
            "so no success is posted.",
        }


def test_a_failure_needs_no_release(tmp_path):
    result = vp.result_for(github(tip=OTHER, open_pulls=[]), RUN_ENV)
    assert result["conclusion"] == "failure"


@pytest.mark.parametrize("target", ["", "bad branch"])
def test_the_deployment_branch_is_required_off_a_pull_request(target):
    with pytest.raises(vp.VerifyError, match="ENGSYS_DEPLOYMENT_BRANCH"):
        vp.verify(github(), RUN_ENV | {"ENGSYS_DEPLOYMENT_BRANCH": target})


@pytest.mark.parametrize("reply", [{"pulls": []}, [None], [{"head": None, "base": {}}]])
def test_an_unexpected_pull_request_list_fails(reply):
    def fetch(path, query):
        return reply if path.endswith("/pulls") else github()(path, query)

    with pytest.raises(vp.VerifyError, match="unexpected pull request"):
        vp.verify(fetch, RUN_ENV)


def test_a_skipped_result_posts_nothing(tmp_path, capsys):
    result = tmp_path / "r.json"
    assert vp.main(["verify", "--result", str(result)], RUN_ENV, github(open_pulls=[])) == 0
    sent = []
    env = RUN_ENV | {"ENGSYS_PROMOTION_TOKEN": "tok"}
    assert vp.main(["post", "--result", str(result)], env, send=lambda *a: sent.append(a)) == 0
    assert sent == []
    assert "Not posting engsys / main CI verified: No open pull request" in capsys.readouterr().out
    other = env | {"ENGSYS_HEAD_SHA": OTHER}
    assert vp.main(["post", "--result", str(result)], other, send=lambda *a: sent.append(a)) == 1
    assert [body["conclusion"] for body, *_ in sent] == ["failure"]


@pytest.mark.parametrize("field", ["id", "run_attempt"])
@pytest.mark.parametrize("value", [0, None, "7", True])
def test_run_numbers_must_be_positive_integers(field, value):
    with pytest.raises(vp.VerifyError, match=f"unexpected {field}"):
        vp.verify(github(runs=[run(**{field: value})]), ENV)


def test_every_job_must_succeed_and_every_expected_job_exist():
    problems = vp.job_problems(
        all_jobs(**{"Coverage threshold": "failure", "Type check (mypy)": None, "Extra": "skipped"})
    )
    assert problems == [
        "Coverage threshold: failure",
        "Extra: skipped",
        "Type check (mypy): missing",
    ]
    assert vp.job_problems(all_jobs(**{"Unit tests": ""})) == ["Unit tests: unfinished"]
    assert vp.job_problems([job("", "failure")] + all_jobs()) == ["(unnamed): failure"]
    with pytest.raises(vp.VerifyError, match="attempt 2: Coverage threshold: failure"):
        vp.verify(github(jobs=all_jobs(**{"Coverage threshold": "failure"})), ENV)


def test_only_a_mutation_job_may_be_skipped():
    skipped = all_jobs(
        **{"Mutation tests (part 1)": None, "Mutation tests (part ${{ matrix.job }})": "skipped"}
    )
    assert vp.job_problems(skipped) == []
    assert vp.job_problems(all_jobs(**{"Mutation tests": "skipped"})) == []
    assert vp.job_problems(all_jobs(**{"Mutation score threshold": "skipped"})) == [
        "Mutation score threshold: skipped"
    ]
    assert vp.job_problems(all_jobs(**{"Mutation tests (part 1)": "failure"})) == [
        "Mutation tests (part 1): failure"
    ]
    assert vp.job_problems(all_jobs(**{"Mutation testsX": "skipped"})) == [
        "Mutation testsX: skipped"
    ]


def test_the_expected_jobs_are_ci_ymls():
    assert vp.EXPECTED == {
        "Choose runners",
        "Type check (mypy)",
        "Example configuration check",
        "Unit tests",
        "Coverage threshold",
        "Full mutation test plan",
        "Mutation score threshold",
        "Release tests gate",
    }


def test_lists_are_read_page_by_page():
    first = [run(id=n, created_at=f"2026-12-25T00:00:{n:02d}Z") for n in range(1, 101)]
    seen = []

    def fetch(path, query):
        seen.append(query.get("page"))
        if path.endswith("/branches/main"):
            return {"commit": {"sha": HEAD}}
        if path.endswith("/branches/prod"):
            return {"commit": {"sha": OTHER}}
        if path.endswith("/pulls"):
            return [release()] if query["page"] == "1" else []
        if path.endswith("/data-checks.yml/runs"):
            return {"workflow_runs": [file_run()] if query["page"] == "1" else []}
        if "/runs/70/" in path:
            return {"jobs": file_jobs()}
        if path.endswith("/runs"):
            return {
                "workflow_runs": first
                if query["page"] == "1"
                else [run(id=200, created_at="2026-12-26T00:00:00Z")]
            }
        return {"jobs": all_jobs()}

    assert vp.verify(fetch, ENV)["summary"].startswith("Verified the release's ci.yml run 200,")
    assert seen.count("2") == 1


@pytest.mark.parametrize(
    "reply",
    [[], {"workflow_runs": "x"}, {"workflow_runs": ["x"]}],
)
def test_unexpected_replies_fail(reply):
    def fetch(path, query):
        if path.endswith("/branches/main"):
            return {"commit": {"sha": HEAD}}
        if path.endswith("/pulls"):
            return [release()] if query["page"] == "1" else []
        return reply

    with pytest.raises(vp.VerifyError, match="unexpected"):
        vp.verify(fetch, ENV)
    with pytest.raises(vp.VerifyError, match="unexpected branch"):
        vp.verify(lambda path, query: {"commit": "x"}, ENV)


def test_a_run_that_merged_with_an_older_deployment_branch_fails():
    # prod moved after the run started, or a rerun repeats an older event: either way the
    # run tested another merge.
    for env in (ENV, RUN_ENV):
        with pytest.raises(vp.VerifyError) as raised:
            vp.verify(github(deployed="c" * 40), env)
        assert str(raised.value) == (
            "ci.yml run 7 is not pull request #12's test of a merge with prod's current "
            "commit. Push to main, or close and reopen the release pull request, to start a "
            "new run."
        )
    for bad in (None, "", "short"):
        with pytest.raises(vp.VerifyError, match="unexpected commit for prod"):
            vp.verify(github(deployed=bad), ENV)
    # A run with no release name, such as one into main, never counts.
    # A run of an earlier, closed release of the same commits never counts either.
    for title in (
        " ",
        "",
        None,
        f"Release test of #12 against prod {OTHER} ",
        f"Release test of #11 against prod {OTHER}",
        f"Release test against prod {OTHER}",
    ):
        with pytest.raises(vp.VerifyError, match="current "):
            vp.verify(github(runs=[run(display_title=title)]), ENV)


def test_the_deployment_branch_is_required_on_every_event():
    for env in (ENV, RUN_ENV):
        for value in ("", "bad branch"):
            with pytest.raises(vp.VerifyError, match="invalid ENGSYS_DEPLOYMENT_BRANCH"):
                vp.verify(github(), env | {"ENGSYS_DEPLOYMENT_BRANCH": value})


def test_any_error_becomes_a_failing_result():
    result = vp.result_for(github(tip=OTHER), ENV)
    assert result["conclusion"] == "failure" and result["head_sha"] == HEAD
    assert "is not the tip of main" in result["summary"]

    def broken(path, query):
        raise OSError("network down")

    assert vp.result_for(broken, ENV)["summary"] == "network down"
    assert vp.result_for(None, ENV)["summary"] == "GITHUB_TOKEN is required to read the runs."


def test_the_token_reads_github(monkeypatch):
    seen = {}

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, *args):
            return b'{"ok": true}'

    def urlopen(request, timeout):
        seen["url"], seen["auth"], seen["timeout"] = (
            request.full_url,
            request.get_header("Authorization"),
            timeout,
        )
        return Response()

    monkeypatch.setattr(vp.urllib.request, "urlopen", urlopen)
    assert vp.github("t")("/x", {"a": "b c"}) == {"ok": True}
    assert seen == {"url": f"{vp.API}/x?a=b+c", "auth": "Bearer t", "timeout": 30}
    vp.github("t")("/y", {})
    assert seen["url"] == f"{vp.API}/y"
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    assert vp.result_for(None, dict(ENV, GITHUB_TOKEN="t"))["conclusion"] == "failure"


def test_check_run_posts_only_a_well_formed_success_for_this_head():
    good = {"conclusion": "success", "head_sha": HEAD, "title": "T", "summary": "S"}
    body = vp.check_run(good, HEAD)
    assert body == {
        "name": "engsys / main CI verified",
        "head_sha": HEAD,
        "status": "completed",
        "conclusion": "success",
        "output": {"title": "T", "summary": "S"},
    }
    assert vp.check_run(good, OTHER)["conclusion"] == "failure"
    assert vp.check_run(good | {"title": 1}, HEAD)["conclusion"] == "failure"
    failed = vp.check_run({"conclusion": "failure", "summary": "why"}, HEAD)
    assert failed["conclusion"] == "failure" and failed["output"]["summary"] == "why"
    for broken in (None, [], {"conclusion": "success"}):
        body = vp.check_run(broken, HEAD)
        assert body["conclusion"] == "failure"
        assert body["output"] == {
            "title": "The candidate is not verified",
            "summary": "Verification did not finish.",
        }
    long = vp.check_run(good | {"title": "t" * 300, "summary": "s" * 70000}, HEAD)["output"]
    assert len(long["title"]) == 200 and len(long["summary"]) == 60000


def test_main_verifies_then_posts(tmp_path, capsys):
    result = tmp_path / "r.json"
    assert vp.main(["verify", "--result", str(result)], ENV, github()) == 0
    assert json.loads(result.read_text())["conclusion"] == "success"
    assert "engsys / main CI verified: success." in capsys.readouterr().out
    sent = []
    env = ENV | {"ENGSYS_PROMOTION_TOKEN": "tok"}
    assert vp.main(["post", "--result", str(result)], env, send=lambda *a: sent.append(a)) == 0
    assert sent[0][0]["conclusion"] == "success" and sent[0][1:] == (REPO, "tok")
    assert "Posted engsys / main CI verified: success." in capsys.readouterr().out


def test_main_posts_a_failure_when_verification_failed_or_never_ran(tmp_path):
    result = tmp_path / "r.json"
    assert vp.main(["verify", "--result", str(result)], ENV, github(tip=OTHER)) == 0
    sent = []
    env = ENV | {"ENGSYS_PROMOTION_TOKEN": "tok"}
    assert vp.main(["post", "--result", str(result)], env, send=lambda *a: sent.append(a)) == 1
    assert (
        vp.main(["post", "--result", str(tmp_path / "none")], env, send=lambda *a: sent.append(a))
        == 1
    )
    (tmp_path / "bad").write_text("{")
    assert (
        vp.main(["post", "--result", str(tmp_path / "bad")], env, send=lambda *a: sent.append(a))
        == 1
    )
    assert [body["conclusion"] for body, *_ in sent] == ["failure"] * 3


@pytest.mark.parametrize(
    "changes",
    [{"ENGSYS_PROMOTION_TOKEN": ""}, {"ENGSYS_HEAD_SHA": "x"}, {"GITHUB_REPOSITORY": "x"}],
)
def test_post_needs_its_inputs(tmp_path, changes, capsys):
    env = ENV | {"ENGSYS_PROMOTION_TOKEN": "tok"} | changes
    sent = []
    assert (
        vp.main(["post", "--result", str(tmp_path / "r")], env, send=lambda *a: sent.append(a)) == 1
    )
    assert sent == [] and "Cannot post" in capsys.readouterr().err


def test_post_reports_a_failed_send(tmp_path, capsys):
    def fail(*args):
        raise OSError("refused")

    env = ENV | {"ENGSYS_PROMOTION_TOKEN": "tok"}
    assert vp.main(["post", "--result", str(tmp_path / "r")], env, send=fail) == 1
    assert "Posting engsys / main CI verified failed: refused" in capsys.readouterr().err


def test_post_sends_the_check_run(monkeypatch):
    seen = {}

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def urlopen(request, timeout):
        seen.update(
            url=request.full_url,
            method=request.get_method(),
            timeout=timeout,
            auth=request.get_header("Authorization"),
            body=json.loads(request.data),
            type=request.get_header("Content-type"),
        )
        return Response()

    monkeypatch.setattr(vp.urllib.request, "urlopen", urlopen)
    vp.post({"name": "n"}, REPO, "tok")
    assert seen == {
        "url": f"{vp.API}/repos/{REPO}/check-runs",
        "method": "POST",
        "timeout": 30,
        "auth": "Bearer tok",
        "body": {"name": "n"},
        "type": "application/json",
    }


def headers_of(monkeypatch, call):
    seen = {}

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, *args):
            return b"{}"

    def urlopen(request, timeout):
        seen.update(request.header_items())
        seen["url"] = request.full_url
        return Response()

    monkeypatch.setattr(vp.urllib.request, "urlopen", urlopen)
    call()
    return seen


def test_reads_send_githubs_headers(monkeypatch):
    seen = headers_of(monkeypatch, lambda: vp.github("t")("/x", {"a": "b c"}))
    assert seen == {
        "Accept": "application/vnd.github+json",
        "Authorization": "Bearer t",
        "X-github-api-version": "2022-11-28",
        "url": f"{vp.API}/x?a=b+c",
    }
    assert headers_of(monkeypatch, lambda: vp.github("t")("/x", {}))["url"] == f"{vp.API}/x"


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"GITHUB_REPOSITORY": "x"}, "Missing or invalid GITHUB_REPOSITORY."),
        ({"ENGSYS_HEAD_SHA": "x"}, "Missing or invalid ENGSYS_HEAD_SHA."),
        ({"ENGSYS_DEFAULT_BRANCH": ""}, "Missing or invalid ENGSYS_DEFAULT_BRANCH."),
        (
            {"ENGSYS_HEAD_REPOSITORY": "someone/example"},
            "The pull request's head is not a branch of this repository.",
        ),
        ({"ENGSYS_HEAD_REF": "topic"}, "The pull request's head branch is not main."),
    ],
)
def test_candidate_messages_are_whole(change, message):
    with pytest.raises(vp.VerifyError) as raised:
        vp.candidate(ENV | change)
    assert str(raised.value) == message


@pytest.mark.parametrize("missing", ["GITHUB_REPOSITORY", "ENGSYS_HEAD_SHA", "ENGSYS_HEAD_REF"])
def test_a_missing_candidate_value_is_refused(missing):
    env = {key: value for key, value in ENV.items() if key != missing}
    with pytest.raises(vp.VerifyError):
        vp.candidate(env)


def test_the_newest_run_wins_whatever_its_id():
    newer = run(id=3, created_at="2026-12-25T11:00:00Z", conclusion="failure")
    with pytest.raises(vp.VerifyError) as raised:
        vp.verify(github(runs=[run(id=9), newer]), ENV)
    assert str(raised.value) == "ci.yml run 3 is completed, failure."
    undated = run(id=9)
    del undated["created_at"]
    with pytest.raises(vp.VerifyError, match="ci.yml run 3 is"):
        vp.verify(github(runs=[undated, newer]), ENV)
    pathless = run(id=9, created_at="2026-12-25T12:00:00Z")
    del pathless["path"]
    with pytest.raises(vp.VerifyError, match="ci.yml run 3 is"):
        vp.verify(github(runs=[pathless, newer]), ENV)


def test_the_verifiers_messages_are_whole():
    def message(fetch, env=ENV):
        with pytest.raises(vp.VerifyError) as raised:
            vp.verify(fetch, env)
        return str(raised.value)

    assert message(github(tip=OTHER)) == (
        f"{HEAD[:12]} is not the tip of main. Promote the current tip."
    )
    assert message(github(runs=[])) == (
        f"No pull request run of ci.yml from main for {HEAD[:12]}. The release pull request "
        "starts one when it opens or its head changes."
    )
    assert message(github(runs=[run(status="in_progress", conclusion=None)])) == (
        "ci.yml run 7 is in_progress, no result."
    )
    two = all_jobs(**{"Unit tests": "failure", "Type check (mypy)": None})
    assert message(github(jobs=two)) == (
        "ci.yml run 7 attempt 2: Unit tests: failure; Type check (mypy): missing"
    )
    no_target = {key: value for key, value in RUN_ENV.items() if key != "ENGSYS_DEPLOYMENT_BRANCH"}
    assert message(github(), no_target) == "Missing or invalid ENGSYS_DEPLOYMENT_BRANCH."
    assert message(github(), RUN_ENV | {"ENGSYS_DEPLOYMENT_BRANCH": "a b"}) == (
        "Missing or invalid ENGSYS_DEPLOYMENT_BRANCH."
    )
    no_event = {key: value for key, value in RUN_ENV.items() if key != "GITHUB_EVENT_NAME"}
    assert vp.verify(github(open_pulls=[]), no_event)["conclusion"] == "skipped"


def test_a_posted_check_sends_its_body_and_githubs_headers(monkeypatch):
    sent = {}

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def urlopen(request, timeout):
        sent.update(request.header_items())
        sent["method"], sent["url"], sent["body"] = request.method, request.full_url, request.data
        sent["timeout"] = timeout
        return Response()

    monkeypatch.setattr(vp.urllib.request, "urlopen", urlopen)
    vp.post({"name": "x"}, REPO, "t")
    assert sent == {
        "Accept": "application/vnd.github+json",
        "Authorization": "Bearer t",
        "Content-type": "application/json",
        "X-github-api-version": "2022-11-28",
        "method": "POST",
        "url": f"{vp.API}/repos/{REPO}/check-runs",
        "body": b'{"name": "x"}',
        "timeout": 30,
    }


def test_a_release_needs_its_own_passing_file_checks_run():
    # The code lane alone is not enough: the release's own run of data-checks.yml must
    # pass every job too.
    bad = [
        ([], {}, "No pull request run of data-checks.yml from main"),
        ([file_run(event="push")], {}, "No pull request run of data-checks.yml from main"),
        ([file_run(path=vp.WORKFLOW)], {}, "No pull request run of data-checks.yml"),
        ([file_run(conclusion="failure")], {}, "data-checks.yml run 70 is completed, failure"),
        (
            [file_run(display_title=f"Release test of #11 against prod {OTHER}")],
            {},
            "data-checks.yml run 70 is not pull request #12's test",
        ),
        (
            [file_run()],
            {"Secret scan (Gitleaks)": "failure"},
            "Secret scan \\(Gitleaks\\): failure",
        ),
        ([file_run()], {"Lint (Ruff)": None}, "Lint \\(Ruff\\): missing"),
        (
            [file_run()],
            {"Secret scan (Gitleaks)": "skipped"},
            "Secret scan \\(Gitleaks\\): skipped",
        ),
        ([file_run()], {"Protected changes": "failure"}, "Protected changes: failure"),
    ]
    for files, changes, message in bad:
        with pytest.raises(vp.VerifyError, match=message):
            vp.verify(github(files=files, checked=file_jobs(**changes)), ENV)
    # The code lane is checked first, so its failure is the one reported.
    with pytest.raises(vp.VerifyError, match="ci.yml run 7"):
        vp.verify(github(runs=[run(conclusion="failure")], files=[]), ENV)


def test_a_release_may_skip_only_the_threshold_check_of_its_file_checks():
    # A release whose file checks lack Protected changes fails.
    assert "Protected changes" in vp.FILE_CHECK_JOBS
    with pytest.raises(vp.VerifyError, match="Protected changes"):
        vp.verify(github(checked=file_jobs(**{"Protected changes": None})), ENV)
    # Protected changes runs only on a pull request into main, and its gate allows the skip.
    checked = file_jobs(**{"Protected changes": "skipped"})
    assert vp.verify(github(checked=checked), ENV)["conclusion"] == "success"
    # The code lane may not skip it, nor the file lane a mutation job.
    with pytest.raises(vp.VerifyError, match="Mutation tests: skipped"):
        vp.verify(github(checked=file_jobs(**{"Mutation tests": "skipped"})), ENV)


@pytest.mark.parametrize(
    ("jobs", "release_name", "other_name"),
    [
        (all_jobs, "Release tests gate", "Tests and quality gate"),
        (file_jobs, "Release file checks gate", "File checks gate"),
    ],
)
def test_a_release_needs_its_own_gate_names(jobs, release_name, other_name):
    expected, may_skip = (
        (vp.EXPECTED, vp.MAY_SKIP)
        if jobs is all_jobs
        else (vp.FILE_CHECK_JOBS, vp.FILE_CHECKS_MAY_SKIP)
    )
    found = jobs()
    assert vp.job_problems(found, expected, may_skip) == []
    renamed = [
        item | {"name": other_name} if item["name"] == release_name else item for item in found
    ]
    assert vp.job_problems(renamed, expected, may_skip) == [f"{release_name}: missing"]
