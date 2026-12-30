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
}
# The env the workflow gives the verifier on workflow_run, for main's push run.
RUN_ENV = ENV | {"GITHUB_EVENT_NAME": "workflow_run", "ENGSYS_DEPLOYMENT_BRANCH": "prod"}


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
        "event": "push",
        "head_branch": "main",
        "path": vp.WORKFLOW,
        "status": "completed",
        "conclusion": "success",
        "created_at": "2026-12-25T10:00:00Z",
    }
    base.update(changes)
    return base


def release(**changes):
    pull = {
        "head": {"sha": HEAD, "ref": "main", "repo": {"full_name": "Example-Org/Example"}},
        "base": {"ref": "prod"},
    }
    for key, value in changes.items():
        part, field = key.split("__")
        pull[part][field] = value
    return pull


def manual_run(**changes):
    return run(**{"id": 8, "run_attempt": 1, "event": "workflow_dispatch"} | changes)


def github(
    runs=None, jobs=None, tip=HEAD, calls=None, open_pulls=None, manual=None, manual_jobs=None
):
    """A fake GitHub. jobs is one attempt's list, or a mapping of attempt to list.

    runs answer a query for push runs, and manual a query for workflow_dispatch runs.
    The jobs of a manual run, by its id, are manual_jobs.
    """
    runs = [run()] if runs is None else runs
    manual = [manual_run()] if manual is None else manual
    jobs = all_jobs() if jobs is None else jobs
    manual_jobs = all_jobs() if manual_jobs is None else manual_jobs
    manual_ids = {item.get("id") for item in manual}
    open_pulls = [release()] if open_pulls is None else open_pulls

    def fetch(path, query):
        if calls is not None:
            calls.append((path, dict(query)))
        if path == f"/repos/{REPO}/branches/main":
            return {"commit": {"sha": tip}}
        if path == f"/repos/{REPO}/actions/workflows/ci.yml/runs":
            assert query["event"] in {"push", "workflow_dispatch"} and query["branch"] == "main"
            assert query["head_sha"] == HEAD
            listed = runs if query["event"] == "push" else manual
            return {"workflow_runs": listed if query["page"] == "1" else []}
        if path.startswith(f"/repos/{REPO}/actions/runs/"):
            run_id = int(path.split("/actions/runs/")[1].split("/")[0])
            attempt = int(path.split("/attempts/")[1].split("/")[0])
            chosen = manual_jobs if run_id in manual_ids else jobs
            listed = chosen.get(attempt, []) if isinstance(chosen, dict) else chosen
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
    assert result["title"] == f"main at {HEAD[:12]} passed ci.yml"
    count = len(vp.EXPECTED) + 1
    assert result["summary"] == (
        f"Verified ci.yml push run 7, attempt 2: {count} jobs, "
        f"and full mutation run 8, attempt 1: {count} jobs."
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
        [run(event="workflow_dispatch")],
        [run(head_branch="feature")],
        [run(path=".github/workflows/other.yml")],
        [run(path=".github/workflows/other.yml@main")],
        [run(path=".github/workflows/ci.yml.bak@main")],
        [run(path=None)],
    ],
)
def test_only_a_push_run_of_ci_on_main_for_the_commit_counts(runs):
    with pytest.raises(vp.VerifyError, match="No push run of ci.yml on main"):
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


def test_a_pull_request_event_needs_no_lookup():
    calls = []
    assert vp.verify(github(calls=calls, open_pulls=[]), ENV)["conclusion"] == "success"
    assert not any(path.endswith("/pulls") for path, _ in calls)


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
        all_jobs(**{"Coverage threshold": "failure", "Lint (Ruff)": None, "Extra": "skipped"})
    )
    assert problems == ["Coverage threshold: failure", "Extra: skipped", "Lint (Ruff): missing"]
    assert vp.job_problems(all_jobs(**{"Unit tests": ""})) == ["Unit tests: unfinished"]
    assert vp.job_problems([job("", "failure")] + all_jobs()) == ["(unnamed): failure"]
    with pytest.raises(vp.VerifyError, match="attempt 2: Coverage threshold: failure"):
        vp.verify(github(jobs=all_jobs(**{"Coverage threshold": "failure"})), ENV)


MUTATION_JOBS = (
    "Mutation test plan",
    "Mutation tests (part ${{ matrix.job }})",
    "Mutation score threshold",
    "Mutation regression",
)


def test_a_push_run_may_skip_only_its_mutation_jobs():
    skipped = all_jobs(
        **{"Mutation tests (part 1)": None} | dict.fromkeys(MUTATION_JOBS, "skipped")
    )
    assert vp.job_problems(skipped) == []
    absent = all_jobs(**{"Mutation tests (part 1)": None} | dict.fromkeys(MUTATION_JOBS, None))
    assert vp.job_problems(absent) == []
    assert vp.job_problems(all_jobs(**{"Mutation tests": "skipped"})) == []
    assert vp.job_problems(all_jobs(**{"Unit tests": "skipped"})) == ["Unit tests: skipped"]
    assert vp.job_problems(all_jobs(**{"Mutation tests (part 1)": "failure"})) == [
        "Mutation tests (part 1): failure"
    ]
    assert vp.job_problems(all_jobs(**{"Mutation testsX": "skipped"})) == [
        "Mutation testsX: skipped"
    ]
    assert vp.verify(github(jobs=absent), ENV)["conclusion"] == "success"


@pytest.mark.parametrize(
    "name", ["Mutation test plan", "Mutation score threshold", "Mutation regression"]
)
@pytest.mark.parametrize("conclusion", ["skipped", None, "failure"])
def test_the_full_run_needs_every_mutation_job(name, conclusion):
    jobs = all_jobs(**{name: conclusion})
    expected = f"{name}: missing" if conclusion is None else f"{name}: {conclusion}"
    assert vp.job_problems(jobs, vp.FULL_SKIPS) == [expected]
    with pytest.raises(vp.VerifyError, match=f"run 8 attempt 1: {expected}"):
        vp.verify(github(manual_jobs=jobs), ENV)


def test_a_skipped_mutation_part_fails_the_full_run():
    jobs = all_jobs(**{"Mutation tests (part 1)": "skipped"})
    assert vp.job_problems(jobs, vp.FULL_SKIPS) == ["Mutation tests (part 1): skipped"]


@pytest.mark.parametrize(
    "manual",
    [
        [],
        [manual_run(head_sha=OTHER)],
        [manual_run(event="push")],
        [manual_run(head_branch="feature")],
        [manual_run(path=".github/workflows/other.yml")],
    ],
)
def test_the_release_needs_a_full_run_of_the_commit(manual):
    with pytest.raises(vp.VerifyError, match=f"No full mutation run of ci.yml for {HEAD[:12]}"):
        vp.verify(github(manual=manual), ENV)


@pytest.mark.parametrize(
    ("status", "conclusion"),
    [("in_progress", None), ("completed", "failure"), ("queued", None)],
)
def test_the_full_run_must_have_finished_green(status, conclusion):
    with pytest.raises(vp.VerifyError, match="ci.yml run 8 is"):
        vp.verify(github(manual=[manual_run(status=status, conclusion=conclusion)]), ENV)


def test_the_latest_full_run_decides():
    older = manual_run(created_at="2026-12-25T09:00:00Z")
    newer = manual_run(id=12, created_at="2026-12-25T11:00:00Z", conclusion="failure")
    with pytest.raises(vp.VerifyError, match="ci.yml run 12 is completed, failure"):
        vp.verify(github(manual=[older, newer]), ENV)


def test_the_expected_jobs_are_ci_ymls():
    assert vp.EXPECTED == {
        "Choose runners",
        "Lint (Ruff)",
        "Format (Ruff)",
        "Security lint (Bandit)",
        "Dependency vulnerabilities (pip-audit)",
        "Secret scan (Gitleaks)",
        "Type check (mypy)",
        "Example configuration check",
        "Unit tests",
        "Coverage threshold",
        "Mutation test plan",
        "Mutation score threshold",
        "Mutation regression",
        "Tests and quality gate",
    }


def test_lists_are_read_page_by_page():
    first = [run(id=n, created_at=f"2026-12-25T00:00:{n:02d}Z") for n in range(1, 101)]
    seen = []

    def fetch(path, query):
        seen.append(query.get("page"))
        if path.endswith("/branches/main"):
            return {"commit": {"sha": HEAD}}
        if path.endswith("/runs") and query["event"] == "workflow_dispatch":
            return {"workflow_runs": [manual_run()]}
        if path.endswith("/runs"):
            return {
                "workflow_runs": first
                if query["page"] == "1"
                else [run(id=200, created_at="2026-12-26")]
            }
        return {"jobs": all_jobs()}

    assert vp.verify(fetch, ENV)["summary"].startswith("Verified ci.yml push run 200,")
    assert seen.count("2") == 1


@pytest.mark.parametrize(
    "reply",
    [[], {"workflow_runs": "x"}, {"workflow_runs": ["x"]}],
)
def test_unexpected_replies_fail(reply):
    def fetch(path, query):
        if path.endswith("/branches/main"):
            return {"commit": {"sha": HEAD}}
        return reply

    with pytest.raises(vp.VerifyError, match="unexpected"):
        vp.verify(fetch, ENV)
    with pytest.raises(vp.VerifyError, match="unexpected branch"):
        vp.verify(lambda path, query: {"commit": "x"}, ENV)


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


DISPATCH_ENV = ENV | {"ENGSYS_PROMOTION_TOKEN": "tok"}


def test_dispatch_starts_the_full_run_once(capsys):
    sent = []
    fetch = github(manual=[])
    assert vp.main(["dispatch"], DISPATCH_ENV, fetch, request=lambda *a: sent.append(a)) == 0
    assert sent == [(f"/repos/{REPO}/actions/workflows/ci.yml/dispatches", {"ref": "main"}, "tok")]
    assert f"Started the full run of ci.yml on main for {HEAD[:12]}." in capsys.readouterr().out
    sent.clear()
    assert vp.main(["dispatch"], DISPATCH_ENV, github(), request=lambda *a: sent.append(a)) == 0
    assert sent == []
    assert "exists already. Rerun it to retry." in capsys.readouterr().out


@pytest.mark.parametrize(
    "manual", [[manual_run(conclusion="failure")], [manual_run(status="in_progress")]]
)
def test_dispatch_never_starts_a_second_run_for_a_commit(manual):
    sent = []
    fetch = github(manual=manual)
    assert vp.main(["dispatch"], DISPATCH_ENV, fetch, request=lambda *a: sent.append(a)) == 0
    assert sent == []


def test_dispatch_starts_nothing_for_an_old_head(capsys):
    sent = []
    fetch = github(tip=OTHER, manual=[])
    assert vp.main(["dispatch"], DISPATCH_ENV, fetch, request=lambda *a: sent.append(a)) == 0
    assert sent == [] and "is not the tip of main" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"ENGSYS_PROMOTION_TOKEN": ""}, "ENGSYS_PROMOTION_TOKEN is required"),
        ({"ENGSYS_HEAD_REF": "feature"}, "head branch is not main"),
        ({"ENGSYS_HEAD_REPOSITORY": "someone/example"}, "not a branch of this repository"),
    ],
)
def test_dispatch_fails_without_its_inputs(changes, message, capsys):
    sent = []
    env = DISPATCH_ENV | changes
    fetch = github(manual=[])
    assert vp.main(["dispatch"], env, fetch, request=lambda *a: sent.append(a)) == 1
    assert sent == [] and message in capsys.readouterr().err


def test_dispatch_reports_a_failed_request(capsys):
    def refuse(*args):
        raise OSError("refused")

    assert vp.main(["dispatch"], DISPATCH_ENV, github(manual=[]), request=refuse) == 1
    assert "Starting the full run failed: refused" in capsys.readouterr().err


def test_dispatch_reads_github_with_the_app_token(monkeypatch):
    seen = []
    monkeypatch.setattr(vp, "github", lambda token: seen.append(token) or github(manual=[]))
    assert vp.main(["dispatch"], DISPATCH_ENV, request=lambda *a: None) == 0
    assert seen == ["tok"]


@pytest.mark.parametrize("action", ["verify", "post"])
def test_verify_and_post_need_a_result_file(action):
    with pytest.raises(SystemExit) as raised:
        vp.main([action], ENV, github())
    assert raised.value.code == 2


def test_send_request_posts_json(monkeypatch):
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
    vp.send_request("/x/dispatches", {"ref": "main"}, "tok")
    assert seen == {
        "url": f"{vp.API}/x/dispatches",
        "method": "POST",
        "timeout": 30,
        "auth": "Bearer tok",
        "body": {"ref": "main"},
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
        return Response()

    monkeypatch.setattr(vp.urllib.request, "urlopen", urlopen)
    call()
    return seen


def test_reads_and_requests_send_githubs_headers(monkeypatch):
    common = {
        "Accept": "application/vnd.github+json",
        "Authorization": "Bearer t",
        "X-github-api-version": "2022-11-28",
    }
    assert headers_of(monkeypatch, lambda: vp.github("t")("/x", {})) == common
    sent = headers_of(monkeypatch, lambda: vp.send_request("/x", {}, "t"))
    assert sent == common | {"Content-type": "application/json"}


def test_the_newest_run_wins_whatever_its_id():
    newer = run(id=3, created_at="2026-12-25T11:00:00Z", conclusion="failure")
    with pytest.raises(vp.VerifyError, match="ci.yml run 3 is completed, failure"):
        vp.verify(github(runs=[run(id=9), newer]), ENV)
    undated = run(id=9)
    del undated["created_at"]
    with pytest.raises(vp.VerifyError, match="ci.yml run 3 is"):
        vp.verify(github(runs=[undated, newer]), ENV)


def test_the_verifiers_messages_are_whole():
    def message(fetch, env=ENV):
        with pytest.raises(vp.VerifyError) as raised:
            vp.verify(fetch, env)
        return str(raised.value)

    assert (
        message(github(tip=OTHER))
        == f"{HEAD[:12]} is not the tip of main. Promote the current tip."
    )
    assert message(github(runs=[])) == f"No push run of ci.yml on main for {HEAD[:12]}."
    assert message(github(manual=[])) == (
        f"No full mutation run of ci.yml for {HEAD[:12]} yet. The release pull request "
        "starts one when it opens or its head changes."
    )
    two = all_jobs(**{"Unit tests": "failure", "Lint (Ruff)": None})
    assert message(github(manual_jobs=two)) == (
        "ci.yml run 8 attempt 1: Unit tests: failure; Lint (Ruff): missing"
    )
    no_target = {key: value for key, value in RUN_ENV.items() if key != "ENGSYS_DEPLOYMENT_BRANCH"}
    assert message(github(), no_target) == "Missing or invalid ENGSYS_DEPLOYMENT_BRANCH."
    assert message(lambda path, query: {"commit": "x"}) == "GitHub returned an unexpected branch."


def test_dispatch_messages_are_whole(capsys):
    def output(fetch, env=DISPATCH_ENV):
        code = vp.main(["dispatch"], env, fetch, request=lambda *a: None)
        captured = capsys.readouterr()
        return code, (captured.out + captured.err).strip()

    assert output(github(tip=OTHER, manual=[])) == (
        0,
        f"{HEAD[:12]} is not the tip of main, so no full run is started.",
    )
    assert output(github()) == (
        0,
        f"A full run of ci.yml for {HEAD[:12]} exists already. Rerun it to retry.",
    )
    no_token = {
        key: value for key, value in DISPATCH_ENV.items() if key != "ENGSYS_PROMOTION_TOKEN"
    }
    assert output(github(manual=[]), no_token) == (
        1,
        "Starting the full run failed: ENGSYS_PROMOTION_TOKEN is required to start the full run.",
    )
    assert output(lambda path, query: {"commit": "x"}) == (
        1,
        "Starting the full run failed: GitHub returned an unexpected branch.",
    )


@pytest.mark.parametrize("action", ["bogus", "Verify"])
def test_only_the_three_actions_exist(action, tmp_path):
    with pytest.raises(SystemExit) as raised:
        vp.main([action, "--result", str(tmp_path / "r")], ENV, github())
    assert raised.value.code == 2
